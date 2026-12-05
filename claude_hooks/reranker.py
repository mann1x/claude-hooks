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

from claude_hooks.reranker_manager import (
    DEFAULT_ALIAS, DEFAULT_PORT, logistic, rerank_raw,
)

log = logging.getLogger("claude_hooks.reranker")

#: Characters of the query and of each document sent. jina-reranker-v2's
#: window is 1024 tokens for the query and the document together, and one
#: pair past it fails the whole request (HTTP 400 ``exceed_context_size``;
#: a 247-character prompt with a 2,000-character memory came to 1051
#: tokens). Paths and hashes run near 2 characters a token, so the pair is
#: kept near 2,000 characters, and a refused request is resent once at
#: half the length.
MAX_QUERY_CHARS = 500
DEFAULT_MAX_CHARS = 1500
#: How long a failed reranker is left alone before it is asked again.
COOLDOWN_S = 60.0

_down_until = 0.0


def settings(config: Optional[dict]) -> dict:
    r = dict(((config or {}).get("reranker") or {}))
    r.setdefault("enabled", False)
    r.setdefault("timeout", 3.0)
    r.setdefault("max_chars", DEFAULT_MAX_CHARS)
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
    cut, qcut = int(r["max_chars"]), MAX_QUERY_CHARS
    logits = None
    for attempt in range(2):
        docs = [str(d or "")[:cut] for d in documents]
        try:
            logits = rerank_raw(f"{url_of(r)}/v1/rerank", query[:qcut], docs,
                                timeout=float(timeout or r["timeout"]),
                                model=str(r.get("alias") or DEFAULT_ALIAS))
            break
        except Exception as e:
            if attempt == 0 and _too_long(e):
                cut, qcut = cut // 2, qcut // 2
                continue
            _down_until = time.monotonic() + COOLDOWN_S
            log.info("reranker unavailable (%s); not asked for %.0f s",
                     e, COOLDOWN_S)
            return None
    if not all(math.isfinite(x) for x in logits):
        return None
    return [logistic(x) for x in logits]


def _too_long(e: Exception) -> bool:
    """The server refused a pair past the model's window."""
    if getattr(e, "code", None) not in (400, 500):
        return False
    try:
        body = e.read().decode("utf-8", "replace")  # type: ignore[attr-defined]
    except Exception:
        return False
    return "exceed_context" in body or "too large" in body or "context size" in body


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
