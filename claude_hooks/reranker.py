"""Client for the reranker (ch-37): order candidates by relevance to a query.

``rerank(query, documents, config)`` returns one probability per document,
in document order, or ``None`` when the reranker is off or does not answer
in time. Every caller keeps its own order on ``None``, so a reranker that
is down costs nothing but the timeout.

Scores: jina-reranker-v2 (and bge) answer raw logits, so they go through
the logistic (:func:`reranker_manager.logistic`). jina's probabilities top
out near 0.78, so a cutoff above that passes nothing; it orders well (the
bench in mail #2588: nDCG@3 0.816 against 0.683 for plain fusion) but is a
weak yes/no gate (precision 0.49 at 0.5). Use it to order and keep the top
k, and drop only what scores clearly low.

The server: ``reranker.url`` when set (another host, e.g. pandorum using
solidpc's), else this host's ``reranker.host``/``port``, started through
the daemon when ``reranker.daemon_ensure`` (default on).
"""
from __future__ import annotations

import logging
import math
import time
from typing import Optional, Sequence

from claude_hooks import rerank_limits
from claude_hooks.reranker_manager import (
    DEFAULT_ALIAS, DEFAULT_PORT, logistic, rerank_call,
)

log = logging.getLogger("claude_hooks.reranker")

# How much text goes into each (query, document) pair is learned from the
# server, per model: claude_hooks/rerank_limits.py (never a fixed count).
#: How long a failed reranker is left alone before it is asked again.
COOLDOWN_S = 60.0

_down_until = 0.0


def settings(config: Optional[dict]) -> dict:
    r = dict(((config or {}).get("reranker") or {}))
    r.setdefault("enabled", False)
    r.setdefault("timeout", 3.0)
    # An optional hard cap on characters per document, under what the
    # server's window allows; 0 = none (the window decides).
    r.setdefault("max_chars", 0)
    r.setdefault("daemon_ensure", True)
    return r


def url_of(r: dict) -> str:
    if r.get("url"):
        return str(r["url"]).rstrip("/")
    host = str(r.get("host") or "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{int(r.get('port') or DEFAULT_PORT)}"


def available(config: Optional[dict]) -> bool:
    return bool(settings(config)["enabled"]) and time.monotonic() >= _down_until


def rerank(query: str, documents: Sequence[str], config: Optional[dict], *,
           timeout: Optional[float] = None) -> Optional[list[float]]:
    """Probabilities in document order, or ``None`` (off / failed)."""
    global _down_until
    r = settings(config)
    if not r["enabled"] or not query or not documents:
        return None
    if time.monotonic() < _down_until:
        return None
    if not r.get("url") and r["daemon_ensure"]:
        try:
            from claude_hooks import daemon_client
            daemon_client.reranker_ensure(timeout=float(r["timeout"]) + 30.0)
        except Exception as e:  # the request below decides
            log.debug("reranker ensure failed: %s", e)
    base = url_of(r)
    model = str(r.get("alias") or DEFAULT_ALIAS)
    lim = rerank_limits.limits_for(base, model)
    hard = int(r.get("max_chars") or 0)
    docs_in = [str(d or "") for d in documents]
    if hard:
        docs_in = [d[:hard] for d in docs_in]
    logits = None
    for attempt in range(rerank_limits.MAX_RESENDS + 1):
        q, docs = rerank_limits.fit(lim, query, docs_in)
        try:
            logits, used = rerank_call(f"{base}/v1/rerank", q, docs,
                                       timeout=float(timeout or r["timeout"]),
                                       model=model)
            lim.note_usage(sum(len(q) + len(d) for d in docs), used)
            break
        except Exception as e:
            body = _body(e)
            if (attempt < rerank_limits.MAX_RESENDS
                    and rerank_limits.is_size_refusal(getattr(e, "code", None), body)):
                rerank_limits.learn_refusal(
                    lim, body, max(len(q) + len(d) for d in docs))
                continue
            _down_until = time.monotonic() + COOLDOWN_S
            log.info("reranker unavailable (%s); not asked for %.0f s",
                     e, COOLDOWN_S)
            return None
    if not all(math.isfinite(x) for x in logits):
        return None
    return [logistic(x) for x in logits]


def _body(e: Exception) -> str:
    try:
        return e.read().decode("utf-8", "replace")  # type: ignore[attr-defined]
    except Exception:
        return ""


def order(query: str, items: Sequence, text_of, config: Optional[dict], *,
          k: Optional[int] = None, floor: float = 0.0,
          timeout: Optional[float] = None) -> Optional[list[tuple[object, float]]]:
    """``items`` reranked as ``(item, probability)``, best first, those
    under ``floor`` dropped, at most ``k``; ``None`` when not reranked
    (the caller keeps its order)."""
    if not items:
        return None
    probs = rerank(query, [text_of(it) for it in items], config, timeout=timeout)
    if probs is None:
        return None
    ranked = sorted(zip(items, probs), key=lambda t: t[1], reverse=True)
    ranked = [t for t in ranked if t[1] >= floor]
    return ranked[:k] if k is not None else ranked


def _reset_for_tests() -> None:
    global _down_until
    _down_until = 0.0
    rerank_limits.reset_for_tests()
