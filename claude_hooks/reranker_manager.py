"""The reranker beside the embedder (ch-37, ollama #2588).

One composite carries both models (``vendor/llamafile/dist/Makefile``
``opencoti-rerank``): its ``.args`` start the embedder, and this manager
starts the reranker from the same file as a second process, with
``-m <reranker gguf> --reranking --pooling rank`` on its own port. Later
arguments win over the ``.args`` ones, so nothing in the embedder's start
changes.

The reranker follows the embedder's backend: the same llamafile, mode,
device, PCI address and Vulkan driver, and a switch or reset of the
embedder (``claude-hooks-daemon-ctl embedder switch cpu`` before an iGPU
test) restarts it on the new backend too. A GPU start is checked against
a CPU reference (``reranker_probe_reference.json``) like the embedder's
vectors; a mismatch falls back to CPU for the daemon session.

It serves the LAN as well (pandorum's Cerebriline calls ``/v1/rerank``
directly), so by default it is kept alive: started with the daemon,
restarted by the reaper when it exits, never reaped for idleness
(``keep_alive``).
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from claude_hooks import llamafile_backend
from claude_hooks.embedding_manager import EmbeddingConfig, EmbeddingManager

log = logging.getLogger("claude_hooks.reranker_manager")

#: The model shipped in the composite and the name it answers to.
DEFAULT_MODEL = "jina-reranker-v2-base-multilingual-Q8_0.gguf"
DEFAULT_ALIAS = "jina-reranker-v2"
DEFAULT_PORT = 38093

PROBE_REFERENCE = Path(__file__).with_name("reranker_probe_reference.json")
#: Largest score difference from the CPU reference a GPU start may show.
#: Measured on solidpc's RENOIR iGPU (RADV 25.2.8): 0.028 over 30 passages.
MAX_PROBE_DELTA = 0.25


@dataclass
class RerankerConfig(EmbeddingConfig):
    """``EmbeddingConfig`` plus the reranker's own knobs. The backend
    fields (llamafile, mode, device, pci, driver) come from the
    ``embedding`` block; see :func:`config_from_dict`."""

    #: A GGUF name at the composite's zip root, or a path to a GGUF.
    model: str = DEFAULT_MODEL
    #: The model name ``/v1/models`` and replies carry.
    alias: str = DEFAULT_ALIAS
    #: Tokens per batch; 0 = the per-slot ``ctx_size``. A reranker scores
    #: each (query, document) pair in one batch, so a pair longer than the
    #: batch is refused ("input (1253 tokens) is too large to process").
    batch_size: int = 0
    #: Started with the daemon and restarted when it exits; never reaped.
    keep_alive: bool = True


def logistic(score: float) -> float:
    """jina / bge answer raw logits; this is the probability."""
    try:
        return 1.0 / (1.0 + math.exp(-float(score)))
    except OverflowError:
        return 0.0 if score < 0 else 1.0


class RerankerManager(EmbeddingManager):
    """Owns the reranker process; the backend is the embedder's."""

    def __init__(self, cfg: RerankerConfig,
                 follow: Optional[EmbeddingManager] = None):
        self.follow = follow
        super().__init__(cfg)
        self.cfg: RerankerConfig = cfg
        self._started_once = False

    # ----- backend: always the embedder's --------------------------- #

    def _load_override(self) -> Optional[dict]:
        return None

    def _store_override(self, data: Optional[dict]) -> None:
        return None

    def backend(self) -> dict:
        if self.follow is not None:
            return self.follow.backend()
        return super().backend()

    def switch(self, *a, **kw) -> dict:  # noqa: D102 — switch the embedder
        return {"ok": False, "changed": False,
                "error": "the reranker follows the embedder; switch the embedder"}

    def refollow(self, *, idle_timeout: float = 120.0,
                 force: bool = False) -> dict:
        """The embedder's backend changed: restart on it (when running)."""
        return self._restart_into(None, persist=False,
                                  idle_timeout=idle_timeout, force=force)

    # ----- start ----------------------------------------------------- #

    def _model_arg(self) -> str:
        m = self.cfg.model or DEFAULT_MODEL
        return os.path.expanduser(m) if (os.sep in m or "/" in m) else m

    def _build_cmd(self) -> list[str]:
        if not self.cfg.llamafile_path:
            raise RuntimeError("embedding.llamafile_path is not set; the "
                               "reranker runs from the embedder's composite")
        if not os.path.isfile(self.cfg.llamafile_path):
            raise RuntimeError(
                f"llamafile not found at {self.cfg.llamafile_path!r}")
        slots = max(1, int(self.cfg.n_parallel))
        batch = str(max(64, int(self.cfg.batch_size or self.cfg.ctx_size)))
        cmd = [
            self.cfg.llamafile_path,
            "--server",
            "--host", self.cfg.host,
            "--port", str(self.cfg.port),
            "-m", self._model_arg(),
            "--alias", self.cfg.alias or DEFAULT_ALIAS,
            "--reranking",
            "--pooling", "rank",
            "--ctx-size", str(self.cfg.ctx_size * slots),
            "--parallel", str(slots),
            "-b", batch, "-ub", batch,
        ]
        cmd.extend(self._gpu_flags())
        cmd.extend(self.cfg.extra_args)
        return cmd

    def _gpu_flags(self) -> list[str]:
        mode = self._effective_mode()
        if mode == "auto":
            return ["-ngl", "99"]
        return super()._gpu_flags()

    def _backend_verified(self) -> bool:
        """GPU start: the probe scores match the CPU reference. Skipped
        for another model, with ``verify_backend`` off, or with no
        reference. Caller holds the lock."""
        if (self._effective_mode() not in llamafile_backend.GPU_BACKENDS
                or not self.cfg.verify_backend
                or self._model_arg() != DEFAULT_MODEL):
            return True
        ref = load_reference()
        if ref is None:
            log.warning("no reranker probe reference; GPU scores unchecked")
            return True
        ok, detail = check_scores(self._url("/v1/rerank"), ref)
        log.info("reranker backend check on %s: %s",
                 self.active_device.id if self.active_device else "?", detail)
        if not ok:
            self._fall_back(detail)
        return ok

    def ensure_running(self) -> dict:
        out = super().ensure_running()
        self._started_once = True
        return out

    # ----- keep alive ------------------------------------------------ #

    def maybe_reap(self) -> bool:
        """Reap when idle, unless kept alive; a kept-alive reranker that
        exited after its first start is started again."""
        if not self.cfg.keep_alive:
            return super().maybe_reap()
        if self._started_once and not self.alive():
            try:
                self.ensure_running()
                log.info("reranker restarted (keep_alive)")
            except RuntimeError as e:
                log.warning("reranker restart failed: %s", e)
        return False

    def start_background(self) -> threading.Thread:
        """Start it off the daemon's start path (a model load takes
        seconds); errors are logged, the reaper retries."""
        def run():
            try:
                self.ensure_running()
            except Exception as e:  # pragma: no cover - logged, retried
                self._started_once = True
                log.warning("reranker start failed: %s", e)
        t = threading.Thread(target=run, name="reranker-start", daemon=True)
        t.start()
        return t


# ----- probe check ------------------------------------------------------ #


def load_reference(path: Path = PROBE_REFERENCE) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def rerank_call(url: str, query: str, documents: list[str], *,
                timeout: float = 60.0, model: str = "") -> tuple[list[float], int]:
    """Scores in document order, as the server gives them (logits), and
    the request's ``usage.prompt_tokens`` (0 when not reported)."""
    body = {"query": query, "documents": documents, "top_n": len(documents)}
    if model:
        body["model"] = model
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    scores = [math.nan] * len(documents)
    for item in d.get("results") or []:
        i = int(item["index"])
        if 0 <= i < len(scores):
            scores[i] = float(item["relevance_score"])
    try:
        used = int((d.get("usage") or {}).get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        used = 0
    return scores, used


def rerank_raw(url: str, query: str, documents: list[str], *,
               timeout: float = 60.0, model: str = "") -> list[float]:
    """Scores in document order, as the server gives them (logits)."""
    return rerank_call(url, query, documents, timeout=timeout, model=model)[0]


def check_scores(url: str, reference: dict, *,
                 max_delta: float = MAX_PROBE_DELTA, timeout: float = 60.0,
                 rerank=rerank_raw) -> tuple[bool, str]:
    """Rerank the reference set at ``url`` and compare with the CPU
    scores. ``(ok, detail)``; never raises; a failed request is not ok."""
    try:
        got = rerank(url, reference["query"], reference["documents"],
                     timeout=timeout)
    except Exception as e:
        return False, f"probe rerank failed: {e}"
    want = reference["scores"]
    if len(got) != len(want) or not all(math.isfinite(x) for x in got):
        return False, "probe scores missing or not finite"
    worst = max(abs(a - b) for a, b in zip(got, want))
    if worst > max_delta:
        return False, (f"probe scores differ from the CPU reference by "
                       f"{worst:.3f} (limit {max_delta})")
    return True, f"max score difference {worst:.4f}"


# ----- config ------------------------------------------------------------ #


def config_from_dict(cfg: dict) -> RerankerConfig:
    """The ``reranker`` block, with the backend from ``embedding``."""
    from claude_hooks.embedding_manager import config_from_dict as embed_cfg
    e = embed_cfg(cfg)
    r = cfg.get("reranker") or {}
    return RerankerConfig(
        llamafile_path=str(r.get("llamafile_path") or e.llamafile_path),
        host=str(r.get("host") or e.host),
        port=int(r.get("port") or DEFAULT_PORT),
        # jina-reranker-v2 was trained at 1024 tokens and the engine caps
        # each slot there whatever --ctx-size says; the client keeps a
        # (query, document) pair inside it (reranker.MAX_QUERY_CHARS /
        # DEFAULT_MAX_CHARS).
        ctx_size=int(r.get("ctx_size") or 1024),
        n_parallel=int(r.get("n_parallel") or 1),
        pooling="rank",
        # A reranker without the embedder (``embedding.enabled`` false)
        # carries its own backend; otherwise the embedder's applies.
        mode=str(r.get("mode") or e.mode), device=str(r.get("device") or e.device),
        pci=str(r.get("pci") or e.pci),
        vulkan_icd=os.path.expanduser(str(r.get("vulkan_icd") or e.vulkan_icd)),
        allow_old_driver=e.allow_old_driver,
        verify_backend=bool(r.get("verify_backend", True)),
        control_port=0,
        nice=e.nice,
        spawn_timeout_seconds=float(r.get("spawn_timeout_seconds")
                                    or e.spawn_timeout_seconds),
        idle_timeout_seconds=float(r.get("idle_timeout_seconds") or 3600.0),
        reaper_interval_seconds=float(r.get("reaper_interval_seconds") or 60.0),
        extra_args=list(r.get("extra_args") or []),
        model=str(r.get("model") or DEFAULT_MODEL),
        alias=str(r.get("alias") or DEFAULT_ALIAS),
        batch_size=int(r.get("batch_size") or 0),
        keep_alive=bool(r.get("keep_alive", True)),
    )


def enabled(cfg: dict) -> bool:
    """A reranker the daemon runs here: on, and not another host's
    (``reranker.url`` set means use that one, e.g. pandorum -> solidpc)."""
    r = (cfg or {}).get("reranker") or {}
    return bool(r.get("enabled")) and not r.get("url")
