"""
claude-hooks-daemon — long-lived hook executor (Tier 3.8 latency reduction).

When Claude Code fires a hook, the bin/claude-hook shim spawns a fresh Python
interpreter, imports the package, builds providers from config, and runs the
handler. Every step pays its own cost:

- ~50-200 ms Python interpreter startup (varies by host + venv shape)
- ~20-50 ms ``import claude_hooks.*``
- ~20 ms re-loading the JSON config + setting up logging
- ~50 ms instantiating providers
- per-MCP-call: a fresh socket / TCP handshake — no connection reuse

A long-running daemon owns all of this state once and answers requests in
milliseconds. Cross-platform IPC is TCP localhost (127.0.0.1) authenticated
with HMAC-signed requests — works identically on Linux, macOS, and Windows
without depending on Unix domain sockets or named pipes. Each request is one
line of JSON, each response is one line of JSON.

Wire protocol::

    REQUEST line:  {"id":N, "ts":<epoch>, "event":"Stop", "payload":{...}, "sig":"<hex>"}
    RESPONSE line: {"id":N, "ok":true, "result":{...}}            on success
                   {"id":N, "ok":false, "error":"...", "code":N}  on error

The HMAC signature covers ``id|ts|event|sha256(payload_json)`` so payloads
can be large without inflating the signature input. ``ts`` is checked
against a configurable replay window (default 60 s) to bound forgery cost
on a leaked secret. The shared secret lives in
``~/.claude/claude-hooks-daemon-secret`` (mode 0600), and the daemon
refuses to start if that file is missing or world-readable.

The daemon binds to 127.0.0.1 only — never to an external interface. Any
attempt to bind to 0.0.0.0 or another address is ignored at config load.

Design notes
------------

- **Stateless dispatch surface**. The daemon delegates each request to the
  same ``claude_hooks.dispatcher.dispatch`` that the inline run path uses,
  so behavioural changes land in both modes for free.

- **Connection model**: one connection per request (no keep-alive). Hooks
  fire infrequently enough (~one every few seconds at most) that the
  per-connection cost is negligible compared with the interpreter-startup
  it replaces. Keep-alive would complicate auth / bounded resources without
  meaningful win.

- **Threaded server**: each request is handled in its own short-lived
  thread so concurrent UserPromptSubmit + Stop hooks don't queue. Provider
  instances themselves are not thread-safe in general; we instantiate
  fresh providers per request the same way ``dispatch`` does today, which
  keeps thread-safety concerns inside the providers' own scope.

- **Failure mode**: daemon-side errors return ``{"ok": false, ...}``. The
  daemon never crashes its server loop on a bad request — bad framing,
  invalid HMAC, replay-too-old, missing handler are all individual
  rejections. ``Ctrl-C`` / SIGTERM trigger a clean shutdown.

This module is the server. ``claude_hooks.daemon_client`` is the
counterpart consumed by the ``bin/claude-hook`` shim.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("claude_hooks.daemon")


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47018
DEFAULT_SECRET_PATH = Path.home() / ".claude" / "claude-hooks-daemon-secret"

# Where the daemon publishes the port it actually bound.
#
# ``DEFAULT_PORT`` is a wish, not a guarantee. On Windows, Hyper-V /
# WinNAT reserve large TCP ranges at boot and binding inside one fails
# with WinError 10013 ("forbidden by its access permissions") — on
# pandorum 47018 sat inside a reserved 47013-47112, and the ranges move
# between reboots, so no fixed port is reliably safe. The daemon
# therefore falls back to an OS-assigned port and records the result
# here; clients read this file before falling back to DEFAULT_PORT.
#
# The file is written after a successful bind and removed on clean
# shutdown, so its presence means "a daemon bound this port", not "a
# daemon is alive" — a crash leaves it behind. That is fine: a client
# that tries a stale port fails to connect and falls back, which is the
# same outcome as no file at all.
DEFAULT_PORT_FILE = Path.home() / ".claude" / "claude-hooks-daemon.port"


def write_port_file(port: int, path: Optional[Path] = None) -> None:
    """Publish the bound port. Best-effort: never fatal to serving.

    ``path`` resolves at call time rather than binding DEFAULT_PORT_FILE
    as a default argument — a default is captured at import, so the
    constant could never be redirected afterwards and every caller
    would silently keep writing the original location.
    """
    path = path or DEFAULT_PORT_FILE
    try:
        from claude_hooks._atomic import write_text_atomic
        write_text_atomic(path, f"{int(port)}\n")
    except Exception as e:  # pragma: no cover - defensive
        log.warning("could not write daemon port file %s: %s", path, e)


def read_port_file(path: Optional[Path] = None) -> Optional[int]:
    """The port a daemon last bound, or None if unreadable/absent."""
    path = path or DEFAULT_PORT_FILE
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 0 < port < 65536 else None


def clear_port_file(path: Optional[Path] = None) -> None:
    """Remove the port file on clean shutdown."""
    path = path or DEFAULT_PORT_FILE
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:  # pragma: no cover - defensive
        log.debug("could not remove daemon port file: %s", e)


def resolve_port(path: Optional[Path] = None) -> int:
    """Port a client should try first: the published one, else the default."""
    return read_port_file(path or DEFAULT_PORT_FILE) or DEFAULT_PORT


DEFAULT_REPLAY_WINDOW_SECONDS = 60
PROTOCOL_VERSION = 1


# ===================================================================== #
# Secret management
# ===================================================================== #
def ensure_secret(path: Path = DEFAULT_SECRET_PATH) -> str:
    """Read or create the daemon's shared HMAC secret.

    On first call, generates a 32-byte random secret and writes it with
    mode 0600. On subsequent calls, reads it back and validates the
    permission bits — refuses to return a world-readable secret on
    POSIX hosts (Windows ACLs don't map cleanly so we skip the check
    there). Returns the secret as a hex string.
    """
    path = Path(path)
    if path.exists():
        if os.name == "posix":
            mode = path.stat().st_mode & 0o777
            if mode & 0o077:
                raise RuntimeError(
                    f"daemon secret {path} is world/group-readable (mode "
                    f"{oct(mode)}); chmod 600 it before continuing"
                )
        return path.read_text(encoding="utf-8").strip()

    path.parent.mkdir(parents=True, exist_ok=True)
    secret = secrets.token_hex(32)
    # Write atomically with restrictive perms.
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(secret)
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    log.info("generated new daemon secret at %s", path)
    return secret


# ===================================================================== #
# HMAC helpers — used by both server and client
# ===================================================================== #
def sign_request(
    *, request_id: int, ts: float, event: str, payload_json: str, secret: str,
) -> str:
    """Return the hex HMAC signature for a request.

    Signed input is ``id|ts|event|sha256(payload_json)``. The payload
    body itself isn't signed directly so that callers can stream large
    payloads without buffering the whole thing into the HMAC.
    """
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    msg = f"{request_id}|{int(ts)}|{event}|{payload_hash}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_request(
    *, request_id: int, ts: float, event: str, payload_json: str,
    signature: str, secret: str,
    replay_window: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    now: Optional[float] = None,
) -> Optional[str]:
    """Validate a request signature + freshness. Returns None on success
    or a short error string on failure (suitable for logging / error
    response). Uses ``hmac.compare_digest`` to avoid timing leaks."""
    expected = sign_request(
        request_id=request_id, ts=ts, event=event,
        payload_json=payload_json, secret=secret,
    )
    if not hmac.compare_digest(expected, signature):
        return "invalid signature"
    now_ts = now if now is not None else time.time()
    if abs(now_ts - ts) > replay_window:
        return f"replay window exceeded ({abs(now_ts - ts):.0f}s)"
    return None


# ===================================================================== #
# Server
# ===================================================================== #
class _RequestHandler(socketserver.StreamRequestHandler):
    """One connection = one request line. Reply with one response line."""

    # The DaemonServer instance sets these on itself; access via self.server.
    def handle(self) -> None:
        try:
            line = self.rfile.readline()
            if not line:
                return
            self._dispatch_line(line)
        except (ConnectionError, OSError) as e:
            log.debug("connection error from %s: %s", self.client_address, e)
        except Exception as e:  # pragma: no cover — defensive
            log.exception("unexpected handler error: %s", e)

    def _dispatch_line(self, line: bytes) -> None:
        try:
            req = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            self._reply_error(0, f"bad JSON: {e}", code=400)
            return

        if not isinstance(req, dict):
            self._reply_error(0, "request must be a JSON object", code=400)
            return

        rid = req.get("id")
        if not isinstance(rid, int):
            self._reply_error(0, "missing/invalid id", code=400)
            return

        ts = req.get("ts")
        if not isinstance(ts, (int, float)):
            self._reply_error(rid, "missing/invalid ts", code=400)
            return

        event = req.get("event")
        if not isinstance(event, str) or not event:
            self._reply_error(rid, "missing/invalid event", code=400)
            return

        sig = req.get("sig")
        if not isinstance(sig, str):
            self._reply_error(rid, "missing/invalid sig", code=400)
            return

        payload = req.get("payload")
        if payload is None:
            payload = {}
        try:
            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            self._reply_error(rid, f"non-serialisable payload: {e}", code=400)
            return

        # Auth first — every other check is informational.
        secret = self.server.secret  # type: ignore[attr-defined]
        replay = self.server.replay_window  # type: ignore[attr-defined]
        err = verify_request(
            request_id=rid, ts=ts, event=event,
            payload_json=payload_json, signature=sig, secret=secret,
            replay_window=replay,
        )
        if err is not None:
            self._reply_error(rid, err, code=401)
            return

        # Dispatch.
        try:
            result = self._run_handler(event, payload)
        except Exception as e:  # pragma: no cover — runtime safety net
            log.exception("handler %s crashed: %s", event, e)
            self._reply_error(rid, f"handler crashed: {e}", code=500)
            return

        self._reply_ok(rid, result)

    def _run_handler(self, event: str, payload: dict) -> Optional[dict]:
        """Invoke the dispatcher and return the handler output dict.

        Uses :func:`dispatcher.dispatch_capture` rather than redirecting
        ``sys.stdout`` because the daemon is multi-threaded
        (``ThreadingTCPServer``); the previous implementation mutated
        process-global ``sys.stdout`` and let two concurrent requests
        cross-write into each other's buffers (the symptom was a Stop
        hook receiving a UserPromptSubmit recall payload — see #199).
        """
        # Special protocol-only ops first.
        if event == "_ping":
            return {"protocol": PROTOCOL_VERSION, "pid": os.getpid()}
        if event == "_shutdown":
            self.server.request_shutdown()  # type: ignore[attr-defined]
            return {"shutdown": True}

        # Embedding-server lifecycle ops (v1.4). The EmbeddingManager
        # is only attached to the server when cfg["embedding"]["enabled"]
        # is true; absent → return a clean ``available=False`` answer so
        # the client can fall through to its primary embedder or surface
        # a config-error.
        if event in ("_embedding_ensure", "_embedding_status",
                     "_embedding_shutdown", "_embedding_backends",
                     "_embedding_switch", "_embedding_reset"):
            mgr = getattr(self.server, "embedding_manager", None)
            if mgr is None:
                return {"available": False,
                        "reason": "embedding manager not configured"}
            try:
                if event == "_embedding_ensure":
                    return mgr.ensure_running()
                if event == "_embedding_status":
                    return mgr.status()
                if event == "_embedding_shutdown":
                    mgr.shutdown()
                    return {"shutdown": True}
                p = payload or {}
                if event == "_embedding_backends":
                    return mgr.backends(refresh=bool(p.get("refresh")))
                if event == "_embedding_switch":
                    return self.server.refollow_reranker(mgr.switch(  # type: ignore[attr-defined]
                        str(p.get("mode") or ""), device=str(p.get("device") or ""),
                        pci=str(p.get("pci") or ""), reason=str(p.get("reason") or ""),
                        persist=bool(p.get("persist", True)),
                        idle_timeout=float(p.get("idle_timeout", 120.0)),
                        force=bool(p.get("force", False))), p)
                if event == "_embedding_reset":
                    return self.server.refollow_reranker(mgr.reset(  # type: ignore[attr-defined]
                        idle_timeout=float(p.get("idle_timeout", 120.0)),
                        force=bool(p.get("force", False))), p)
            except RuntimeError as e:
                # Spawn / port-busy / health-fail surface here. Return
                # the structured error rather than crashing the daemon
                # thread — the CompositeEmbedder uses this to fail over.
                return {"available": False, "reason": str(e)}

        # Reranker lifecycle ops (ch-37): the reranker runs from the
        # embedder's composite on the embedder's backend.
        if event in ("_reranker_ensure", "_reranker_status",
                     "_reranker_shutdown"):
            rmgr = getattr(self.server, "reranker_manager", None)
            if rmgr is None:
                return {"available": False,
                        "reason": "reranker manager not configured"}
            try:
                if event == "_reranker_ensure":
                    return rmgr.ensure_running()
                if event == "_reranker_status":
                    return {**rmgr.status(), "model": rmgr.cfg.alias,
                            "keep_alive": rmgr.cfg.keep_alive}
                rmgr.shutdown()
                return {"shutdown": True}
            except RuntimeError as e:
                return {"available": False, "reason": str(e)}

        # Chat-model lifecycle ops (v1.5). Mirror the embedding ops
        # but with per-label routing — the payload's ``label`` field
        # selects which entry in the chat-model registry the manager
        # should ensure/inspect/reap. Same fail-open semantics: missing
        # manager → ``available=False``; UnknownLabel → structured
        # error the client can surface to the user.
        if event in ("_chat_model_ensure", "_chat_model_status",
                     "_chat_model_shutdown", "_chat_model_gc"):
            mgr = getattr(self.server, "chat_model_manager", None)
            if mgr is None:
                return {"available": False,
                        "reason": "chat model manager not configured"}
            try:
                if event == "_chat_model_ensure":
                    label = payload.get("label") if payload else None
                    if not label:
                        return {"available": False,
                                "reason": "label is required"}
                    return mgr.ensure_running(label)
                if event == "_chat_model_status":
                    label = payload.get("label") if payload else None
                    return mgr.status(label)
                if event == "_chat_model_shutdown":
                    label = payload.get("label") if payload else None
                    return mgr.shutdown(label)
                if event == "_chat_model_gc":
                    return mgr.gc()
            except RuntimeError as e:
                # Spawn / port-busy / health-fail surface here.
                return {"available": False, "reason": str(e)}
            except Exception as e:
                # UnknownLabel and other registry errors land here.
                # Surface the message verbatim so the CLI can show it.
                return {"available": False, "reason": str(e)}

        # LSP-engine supervision ops. The manager reports on daemons
        # it did not spawn, so "not configured" and "none running" are
        # different answers and both are said plainly — a supervisor
        # that returned an empty list for a disabled subsystem would
        # read as "nothing is running", which is the opposite of what
        # anyone debugging needs to hear.
        if event in ("_lsp_list", "_lsp_reload", "_lsp_stop", "_lsp_reap"):
            mgr = getattr(self.server, "lsp_engine_manager", None)
            if mgr is None:
                return {"available": False,
                        "reason": "lsp engine manager not configured"}
            payload = payload or {}
            try:
                if event == "_lsp_list":
                    return mgr.list()
                if event == "_lsp_reload":
                    return mgr.reload(payload.get("project"),
                                      config=payload.get("config", True))
                if event == "_lsp_stop":
                    return mgr.stop(payload.get("project"))
                if event == "_lsp_reap":
                    return mgr.reap()
            except Exception as e:
                return {"available": False, "reason": str(e)}

        from claude_hooks.dispatcher import dispatch_capture
        return dispatch_capture(event, payload)

    def _reply_ok(self, rid: int, result) -> None:
        self._send({"id": rid, "ok": True, "result": result})

    def _reply_error(self, rid: int, msg: str, *, code: int) -> None:
        self._send({"id": rid, "ok": False, "error": msg, "code": code})

    def _send(self, obj: dict) -> None:
        body = (json.dumps(obj) + "\n").encode("utf-8")
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionError, OSError):
            pass


class DaemonServer(socketserver.ThreadingTCPServer):
    """Threaded TCP server bound to localhost. Refuses external addresses."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        secret: str,
        replay_window: int = DEFAULT_REPLAY_WINDOW_SECONDS,
        embedding_manager=None,
        chat_model_manager=None,
        lsp_engine_manager=None,
        reranker_manager=None,
    ):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(
                f"daemon refuses to bind to non-loopback address {host!r}"
            )
        self.secret = secret
        self.replay_window = replay_window
        # v1.4: optional llamafile lifecycle owner. ``None`` when the
        # ``embedding`` block is absent / disabled; the
        # ``_embedding_ensure`` handler returns ``available: false``
        # in that case rather than crashing the request thread.
        self.embedding_manager = embedding_manager
        # v1.5: optional multi-llamafile chat-model lifecycle owner.
        # Same fail-open shape — ``None`` means the chat ops report
        # ``available: false`` to the client.
        self.chat_model_manager = chat_model_manager
        self.lsp_engine_manager = lsp_engine_manager
        # ch-37: the reranker beside the embedder (``None`` = off).
        self.reranker_manager = reranker_manager
        self._stop_event = threading.Event()
        super().__init__((host, port), _RequestHandler)

    def refollow_reranker(self, result: dict, payload: dict) -> dict:
        """After an embedder switch or reset, move the reranker to the
        same backend; its answer rides on the embedder's as ``reranker``."""
        rmgr = self.reranker_manager
        if rmgr is None or not (isinstance(result, dict) and result.get("changed")):
            return result
        try:
            result["reranker"] = rmgr.refollow(
                idle_timeout=float(payload.get("idle_timeout", 120.0)),
                force=bool(payload.get("force", False)))
        except Exception as e:  # pragma: no cover - defensive
            result["reranker"] = {"ok": False, "error": str(e)}
        return result

    def request_shutdown(self) -> None:
        """Trigger a clean shutdown from inside a request handler.

        If an embedding manager is attached, reap the llamafile child
        before signalling the server-loop shutdown — otherwise the
        long-running subprocess can outlive the daemon (it was spawned
        with ``start_new_session=True``) and orphan a 1.5 GB process
        the next daemon start would have to kill. v1.5 extends the
        same logic to the chat-model manager, which may own multiple
        long-lived llamafile children.
        """
        if self.embedding_manager is not None:
            try:
                self.embedding_manager.shutdown()
            except Exception as e:  # pragma: no cover - defensive
                log.warning("embedding manager shutdown failed: %s", e)
        if self.reranker_manager is not None:
            try:
                self.reranker_manager.shutdown()
            except Exception as e:  # pragma: no cover - defensive
                log.warning("reranker manager shutdown failed: %s", e)
        if self.lsp_engine_manager is not None:
            try:
                # Stops supervising; deliberately does NOT stop the LSP
                # daemons. They outlive us — a claude-hooks restart
                # during a deploy must not cost every open session its
                # warm language servers.
                self.lsp_engine_manager.shutdown()
            except Exception:  # pragma: no cover — defensive
                log.exception("error shutting down lsp engine manager")
        if self.chat_model_manager is not None:
            try:
                self.chat_model_manager.shutdown()
            except Exception as e:  # pragma: no cover - defensive
                log.warning("chat model manager shutdown failed: %s", e)
        self._stop_event.set()
        threading.Thread(target=self.shutdown, daemon=True).start()

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event


def _build_embedding_manager(cfg: dict):
    """Build an EmbeddingManager from the loaded config or return
    ``None`` if the ``embedding`` block is missing / disabled.

    Lives outside ``serve()`` for testability — the unit tests patch
    this to inject a stub manager without needing a real llamafile.
    """
    block = cfg.get("embedding") if isinstance(cfg, dict) else None
    if not isinstance(block, dict) or not block.get("enabled"):
        return None
    try:
        from claude_hooks.embedding_manager import (
            EmbeddingManager, config_from_dict,
        )
    except Exception as e:
        log.warning("embedding_manager import failed: %s", e)
        return None
    try:
        return EmbeddingManager(config_from_dict(cfg))
    except Exception as e:
        log.warning("EmbeddingManager construction failed: %s", e)
        return None


def _build_reranker_manager(cfg: dict, embedding_mgr):
    """The reranker manager when ``reranker.enabled``, else ``None``. It
    follows the embedder's backend when the embedder is managed here, and
    uses its own (``reranker.mode`` / ``device`` / ``llamafile_path``)
    when it runs alone. Fail-open like :func:`_build_embedding_manager`."""
    try:
        from claude_hooks import reranker_manager as rm
        if not rm.enabled(cfg):
            return None
        return rm.RerankerManager(rm.config_from_dict(cfg), follow=embedding_mgr)
    except Exception as e:
        log.warning("RerankerManager construction failed: %s", e)
        return None


def _build_chat_model_manager(cfg: dict):
    """Build a ChatModelManager from the loaded config + the host's
    registry file. Returns ``None`` when the ``chat_models`` block
    is missing / disabled, or when the registry file doesn't exist
    yet (a fresh install with no chat models registered).

    Same fail-open shape as :func:`_build_embedding_manager`: any
    import/construction error is logged and downgraded to ``None``
    so the daemon still serves hooks.
    """
    block = cfg.get("chat_models") if isinstance(cfg, dict) else None
    if not isinstance(block, dict) or not block.get("enabled"):
        return None
    try:
        from claude_hooks.chat_model_manager import (
            ChatModelManager, config_from_dict,
        )
        from claude_hooks.chat_model_registry import Registry
    except Exception as e:
        log.warning("chat_model_manager import failed: %s", e)
        return None
    try:
        mcfg = config_from_dict(cfg)
        return ChatModelManager(mcfg, registry=Registry(mcfg.registry_path))
    except Exception as e:
        log.warning("ChatModelManager construction failed: %s", e)
        return None


def _build_lsp_engine_manager(cfg: dict):
    """Build an LspEngineManager from ``hooks.lsp_engine.supervision``.

    Unlike its two siblings this one supervises processes it does not
    spawn: the lsp_engine daemons are lazy-spawned by whoever has a
    project in hand. Before this, nothing owned them afterwards — there
    was no way to list what was running on the host, and a daemon whose
    project directory had been deleted kept its language servers alive
    indefinitely (ten such daemons observed here).

    Same fail-open shape as the others: any import or construction error
    is logged and downgraded to ``None`` so the daemon still serves
    hooks.
    """
    block = cfg.get("hooks", {}).get("lsp_engine") if isinstance(cfg, dict) else None
    sup = (block or {}).get("supervision") if isinstance(block, dict) else None
    if isinstance(sup, dict) and not sup.get("enabled", True):
        return None
    try:
        from claude_hooks.lsp_engine_manager import (
            DEFAULT_IDLE_SECONDS,
            LspEngineManager,
        )
    except Exception as e:
        log.warning("lsp_engine_manager import failed: %s", e)
        return None
    sup = sup if isinstance(sup, dict) else {}
    try:
        return LspEngineManager(
            idle_seconds=float(sup.get("idle_seconds", DEFAULT_IDLE_SECONDS)),
            reap_orphans=bool(sup.get("reap_orphans", True)),
        )
    except Exception as e:
        log.warning("LspEngineManager construction failed: %s", e)
        return None


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    secret_path: Path = DEFAULT_SECRET_PATH,
    replay_window: int = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> int:
    """Start the daemon. Blocks until ``serve_forever`` returns. Returns 0."""
    secret = ensure_secret(secret_path)

    # Try to wire up the embedding manager from current config. Loading
    # the config is best-effort — if it fails for any reason we still
    # serve hooks without the llamafile lifecycle attached, matching the
    # daemon's "fail open" stance on optional subsystems.
    embedding_mgr = None
    reranker_mgr = None
    chat_mgr = None
    lsp_mgr = None
    try:
        from claude_hooks.config import load_config

        cfg = load_config()
        embedding_mgr = _build_embedding_manager(cfg or {})
        reranker_mgr = _build_reranker_manager(cfg or {}, embedding_mgr)
        chat_mgr = _build_chat_model_manager(cfg or {})
        lsp_mgr = _build_lsp_engine_manager(cfg or {})
    except Exception as e:
        log.debug("could not load config for manager(s): %s", e)

    def _build(p: int) -> DaemonServer:
        return DaemonServer(
            host, p,
            secret=secret, replay_window=replay_window,
            embedding_manager=embedding_mgr,
            chat_model_manager=chat_mgr,
            lsp_engine_manager=lsp_mgr,
            reranker_manager=reranker_mgr,
        )

    try:
        server = _build(port)
    except OSError as e:
        # Port 0 asks the OS for any free port. This is the only
        # reliable answer on Windows, where reserved ranges move
        # between reboots (WinError 10013) — picking another fixed
        # port just relocates the same failure. Clients find us via
        # the port file, so a non-default port costs nothing.
        log.warning(
            "cannot bind %s:%d (%s) — falling back to an OS-assigned port",
            host, port, e,
        )
        try:
            server = _build(0)
        except OSError:
            log.error("daemon could not bind any port on %s", host)
            raise

    port = int(server.server_address[1])
    write_port_file(port)
    log.info("claude-hooks-daemon listening on %s:%d", host, port)
    if embedding_mgr is not None:
        embedding_mgr.start_reaper()
        from claude_hooks import embedder_http
        embedder_http.start(embedding_mgr, embedding_mgr.cfg.control_host,
                            embedding_mgr.cfg.control_port)
        log.info(
            "embedding manager attached (idle_timeout=%.0fs, port=%d, mode=%s)",
            embedding_mgr.cfg.idle_timeout_seconds,
            embedding_mgr.cfg.port,
            embedding_mgr.cfg.mode,
        )
    if reranker_mgr is not None:
        reranker_mgr.start_reaper()
        if reranker_mgr.cfg.keep_alive:
            reranker_mgr.start_background()
        log.info("reranker manager attached (port=%d, model=%s, keep_alive=%s)",
                 reranker_mgr.cfg.port, reranker_mgr.cfg.alias,
                 reranker_mgr.cfg.keep_alive)
    if chat_mgr is not None:
        chat_mgr.start_reaper()
        log.info(
            "chat model manager attached (cap=%d, registry=%s)",
            chat_mgr._effective_max_loaded(),
            chat_mgr.cfg.registry_path,
        )
    if lsp_mgr is not None:
        lsp_mgr.start_reaper()
        log.info("lsp engine manager attached (idle_timeout=%.0fs)",
                 lsp_mgr._idle_seconds)

    # Background update-check thread: re-reads config on every tick so
    # the user can flip ``update_check.enabled`` at runtime without
    # restarting the daemon. The thread is a daemon-thread and shares
    # ``server.stop_event`` so it dies cleanly on shutdown.
    update_thread = None
    try:
        from claude_hooks.update_check import UpdateCheckThread
        from claude_hooks.config import load_config

        update_thread = UpdateCheckThread(
            config_loader=load_config,
            stop_event=server.stop_event,
        )
        update_thread.start()
    except Exception as e:
        log.debug("update_check thread not started: %s", e)

    # Mailbox housekeeping: expired mail archived then deleted, the
    # archive trimmed to its cap, dead registry entries forgotten. Here
    # rather than in a hook because the deadlines are measured in days,
    # and a hook that has to run for maintenance to happen makes
    # maintenance a function of how often someone types.
    mailbox_thread = None
    try:
        from claude_hooks.config import load_config
        from claude_hooks.mailbox.maintenance import MailboxMaintenanceThread

        mailbox_thread = MailboxMaintenanceThread(
            config_loader=load_config,
            stop_event=server.stop_event,
        )
        mailbox_thread.start()
    except Exception as e:
        log.debug("mailbox maintenance thread not started: %s", e)

    # Resource claims: renew this host's leases and drop claims whose
    # holder exited, whether or not anyone is typing.
    try:
        from claude_hooks.config import load_config
        from claude_hooks.resources.hook import ResourceMaintenanceThread

        ResourceMaintenanceThread(
            load_config, stop_event=server.stop_event).start()
    except Exception as e:
        log.debug("resource maintenance thread not started: %s", e)

    # Cloud-session relay: a folder a cloud session can write to, turned
    # into a mailbox client. Only on the host whose folder it is
    # (hooks.mailbox.cloud_relay); blocked on file events, so it costs
    # nothing while nobody uses it.
    relay_thread = None
    try:
        from claude_hooks.config import load_config
        from claude_hooks.mailbox.relay import start_relay_thread

        relay_thread = start_relay_thread(load_config(), server.stop_event)
    except Exception as e:
        log.warning("mailbox relay not started: %s", e)

    # Mailbox doorbell: wake this host's idle sessions for mail the send
    # could not ring itself (sent from another host, inbox unreachable).
    try:
        from claude_hooks.config import load_config
        from claude_hooks.mailbox.wake import start_wake_thread

        start_wake_thread(load_config(), stop_event=server.stop_event)
    except Exception as e:
        log.warning("mailbox wake thread not started: %s", e)

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        log.info("shutting down on Ctrl-C")
    finally:
        server.server_close()
        # Retract the advertisement before anything slow: a client that
        # reads a stale port only wastes a connect attempt, but it does
        # so on the hook critical path.
        clear_port_file()
        if embedding_mgr is not None:
            try:
                embedding_mgr.shutdown()
            except Exception as e:  # pragma: no cover - defensive
                log.warning(
                    "embedding manager shutdown failed at exit: %s", e
                )
        if update_thread is not None:
            # The thread reads stop_event already; just give it a
            # moment to wake from sleep before we return.
            update_thread.join(timeout=2.0)
        if mailbox_thread is not None:
            mailbox_thread.join(timeout=2.0)
        if relay_thread is not None:
            # Blocked in the kernel on file events: wake it explicitly.
            relay_thread.stop()
            relay_thread.join(timeout=2.0)
    return 0


def _addr_in_use(host: str, port: int) -> bool:
    """Return True if ``host:port`` already accepts TCP connections."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except (ConnectionRefusedError, socket.timeout, OSError):
        return False


if __name__ == "__main__":
    # Tiny CLI: `python -m claude_hooks.daemon` starts the server with defaults.
    # `--port N` overrides the bind port; everything else stays at default.
    import argparse
    parser = argparse.ArgumentParser(prog="claude-hooks-daemon")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--secret-path", type=Path, default=DEFAULT_SECRET_PATH)
    parser.add_argument(
        "--replay-window", type=int, default=DEFAULT_REPLAY_WINDOW_SECONDS,
    )
    args = parser.parse_args()
    if _addr_in_use(args.host, args.port):
        print(
            f"claude-hooks-daemon: {args.host}:{args.port} already in use",
            file=sys.stderr,
        )
        sys.exit(1)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    sys.exit(serve(
        args.host, args.port,
        secret_path=args.secret_path,
        replay_window=args.replay_window,
    ))
