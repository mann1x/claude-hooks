"""How much text a reranker takes per (query, document) pair, from its
server (ch-37; owner's ruling via ollama #2598: never a fixed number).

A cross-encoder scores each pair in one pass, and one pair past the model's
window fails the whole request. The window and the text density differ per
model (jina-reranker-v2: 1024 tokens; Qwen3 rerankers far more; some 512),
so both are learned per ``(server, model)`` and cached:

1. **Window** — the smallest the server states: llama.cpp / opencoti
   ``GET /props`` ``default_generation_settings.n_ctx`` (the per-slot
   window; also ``n_batch`` / ``n_ubatch`` when below it, since a pair is
   scored in one batch) and ``GET /v1/models`` ``meta.n_ctx_train`` /
   ``meta.n_ctx`` of the served model; text-embeddings-inference
   ``GET /info`` ``max_input_length``. Hosted APIs state none: nothing is
   cut until a refusal teaches the window.
2. **Characters per token** — ``POST /tokenize`` on a prose + code
   sample, then every answer's ``usage.prompt_tokens`` against the
   characters sent, keeping the lowest (the densest text sets the pace).
   2.5 until measured.
3. **Budget per pair** — ``(window − 16) × chars/token × 0.9`` characters;
   the query gets at most a quarter, the document the rest; cut at a word
   boundary.
4. **A refusal teaches** (HTTP 400 ``exceed_context_size`` or 500 "input
   (N tokens) is too large … batch size M"): the size it names becomes
   the window, else half the longest pair; ``N`` against the longest
   pair's characters gives the ratio; refused again at the same size, the
   ratio is cut by a quarter. The caller resends up to 3 times.

Mirrors Cerebriline's ``rerank-limits.ts`` (main f779a6b39b).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger("claude_hooks.rerank_limits")

DEFAULT_CHARS_PER_TOKEN = 2.5
OVERHEAD_TOKENS = 16
SAFETY = 0.9
QUERY_SHARE = 0.25
MAX_RESENDS = 3
PROBE_TIMEOUT_S = 3.0

#: Prose and code, so the measured density sits between the two.
SAMPLE = (
    "The embedder runs on the Radeon iGPU through Vulkan; switch it to CPU "
    "before a benchmark and reset it afterwards.\n"
    "def rerank(query: str, docs: list[str]) -> list[float]:\n"
    "    return [score(query, d) for d in docs]  # /srv/dev/x.py:42 0x7f3a\n")


@dataclass
class Limits:
    window: Optional[int] = None          # tokens per pair; None = unknown
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN
    measured: bool = False
    refused_at: set = field(default_factory=set)

    def pair_chars(self) -> Optional[int]:
        if not self.window:
            return None
        return max(64, int((self.window - OVERHEAD_TOKENS)
                           * self.chars_per_token * SAFETY))

    def note_usage(self, chars: int, tokens: int) -> None:
        if chars > 0 and tokens > 0:
            ratio = chars / tokens
            if not self.measured or ratio < self.chars_per_token:
                self.chars_per_token = ratio
            self.measured = True


_cache: dict[tuple[str, str], Limits] = {}
_lock = threading.Lock()


def _get(url: str, timeout: float) -> Optional[dict]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            d = json.loads(r.read())
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _post(url: str, body: dict, timeout: float) -> Optional[dict]:
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read())
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _ints(*vals) -> list[int]:
    out = []
    for v in vals:
        try:
            if v is not None and int(v) > 0:
                out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


def stated_window(base: str, model: str, *, timeout: float = PROBE_TIMEOUT_S,
                  get=_get) -> Optional[int]:
    """The smallest window the server states for ``model``, or None."""
    found: list[int] = []
    props = get(f"{base}/props", timeout)
    if props:
        g = props.get("default_generation_settings") or {}
        found += _ints(g.get("n_ctx"), props.get("n_ctx"))
        found += _ints(g.get("n_batch"), g.get("n_ubatch"),
                       props.get("n_batch"), props.get("n_ubatch"))
    models = get(f"{base}/v1/models", timeout)
    if models:
        data = [m for m in models.get("data") or [] if isinstance(m, dict)]
        pick = [m for m in data if model and (
            m.get("id") == model or model in (m.get("aliases") or []))]
        if not pick and len(data) == 1:
            pick = data
        for m in pick[:1]:
            meta = m.get("meta") or {}
            found += _ints(meta.get("n_ctx_train"), meta.get("n_ctx"))
    info = get(f"{base}/info", timeout)
    if info:
        found += _ints(info.get("max_input_length"))
    return min(found) if found else None


def measured_ratio(base: str, *, timeout: float = PROBE_TIMEOUT_S,
                   post=_post) -> Optional[float]:
    d = post(f"{base}/tokenize", {"content": SAMPLE}, timeout)
    toks = (d or {}).get("tokens")
    if isinstance(toks, list) and toks:
        return len(SAMPLE) / len(toks)
    return None


def limits_for(base: str, model: str, *, get=_get, post=_post) -> Limits:
    """The cached limits for ``(base, model)``, asking the server once."""
    key = (base.rstrip("/"), model or "")
    with _lock:
        lim = _cache.get(key)
        if lim is not None:
            return lim
    lim = Limits(window=stated_window(key[0], model, get=get))
    ratio = measured_ratio(key[0], post=post)
    if ratio:
        lim.chars_per_token, lim.measured = ratio, True
    log.info("reranker limits for %s %s: window %s, %.2f chars/token",
             key[0], model, lim.window, lim.chars_per_token)
    with _lock:
        return _cache.setdefault(key, lim)


def _cut(text: str, n: int) -> str:
    """At most ``n`` characters, at a word boundary when one is near."""
    if len(text) <= n:
        return text
    head = text[:n]
    sp = head.rfind(" ")
    return head[:sp] if sp >= n * 0.8 else head


def fit(lim: Limits, query: str, docs: list[str]) -> tuple[str, list[str]]:
    """``query`` and ``docs`` cut so each pair fits ``lim``."""
    budget = lim.pair_chars()
    if budget is None:
        return query, list(docs)
    q = _cut(query, max(16, int(budget * QUERY_SHARE)))
    room = max(32, budget - len(q))
    return q, [_cut(d, room) for d in docs]


_NUM = r"(\d+)"
_PATTERNS = {
    "tokens": [re.compile(r"input \(" + _NUM + r" tokens\)"),
               re.compile(r'"n_prompt_tokens"\s*:\s*' + _NUM)],
    "window": [re.compile(r'"n_ctx"\s*:\s*' + _NUM),
               re.compile(r"batch size:\s*" + _NUM),
               re.compile(r"context size \(?" + _NUM)],
}


def is_size_refusal(code: Optional[int], body: str) -> bool:
    return code in (400, 413, 500) and bool(re.search(
        r"exceed_context|too large|context size|max context", body or "", re.I))


def learn_refusal(lim: Limits, body: str, longest_pair_chars: int) -> None:
    """Narrow ``lim`` from a size refusal's text."""
    def first(kind):
        for rx in _PATTERNS[kind]:
            m = rx.search(body or "")
            if m:
                return int(m.group(1))
        return None
    window, tokens = first("window"), first("tokens")
    if window:
        if window in lim.refused_at:
            lim.chars_per_token *= 0.75     # the ratio ran ahead of the text
        lim.refused_at.add(window)
        lim.window = min(lim.window or window, window)
    elif tokens:
        lim.window = min(lim.window or tokens, max(32, tokens // 2))
    else:
        guess = int(longest_pair_chars / lim.chars_per_token / 2)
        lim.window = max(32, min(lim.window or guess, guess))
    if tokens and longest_pair_chars:
        lim.chars_per_token = min(lim.chars_per_token,
                                  longest_pair_chars / tokens)
    log.info("reranker refused a pair: window now %s, %.2f chars/token",
             lim.window, lim.chars_per_token)


def reset_for_tests() -> None:
    with _lock:
        _cache.clear()
