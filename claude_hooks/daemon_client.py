"""
claude-hooks-daemon client (Tier 3.8 latency reduction).

Thin counterpart to ``claude_hooks.daemon``. Used by the bin/claude-hook
shim (and by the run.py fallback path) to send a hook event to a running
daemon instead of spinning up a fresh interpreter.

Failure mode is the whole point. Any of these conditions cause
:func:`call` to return ``None``:

- daemon not running on the configured port
- secret file missing (daemon not initialised yet)
- TCP connect refused, timeout, or any read error
- protocol error or HMAC rejection from the daemon

The caller is expected to check for ``None`` and fall back to in-process
dispatch — that's the "daemon-or-fallback" semantic that lets users
install claude-hooks without a daemon at all and still keep things
working. It also means a crashed daemon is self-healing: the next hook
invocation just runs in-process and the user can `systemctl --user
restart claude-hooks-daemon` (or equivalent) at leisure.
"""
from __future__ import annotations

import json
import logging
import socket
import time
from pathlib import Path
from typing import Optional

from claude_hooks.daemon import (
    DEFAULT_HOST,
    DEFAULT_SECRET_PATH,
    PROTOCOL_VERSION,
    resolve_port,
    sign_request,
)

log = logging.getLogger("claude_hooks.daemon_client")


_REQUEST_ID_COUNTER = 0


def _next_id() -> int:
    global _REQUEST_ID_COUNTER
    _REQUEST_ID_COUNTER += 1
    return _REQUEST_ID_COUNTER


def _read_secret(secret_path: Path) -> Optional[str]:
    """Read the daemon's HMAC secret. Returns None on missing/unreadable."""
    try:
        return secret_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def call(
    event: str,
    payload: dict,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 10.0,
) -> Optional[dict]:
    """Send one request to the daemon and return the parsed response, or
    None if the daemon was unreachable / returned an error.

    The returned dict shape is::

        {"ok": True,  "result": <handler-output-or-None>}
        {"ok": False, "error": "...", "code": 401}

    Callers can distinguish "daemon unavailable, run inline" (None)
    from "daemon answered but rejected the request" (dict with ok=False).
    """
    # ``None`` means "wherever the daemon actually is". Resolved per
    # call, not at import: the daemon may bind a different port after a
    # restart (Windows reserved ranges move between reboots), and a
    # module-level default would pin whatever was true when the first
    # hook in this process imported us.
    if port is None:
        port = resolve_port()

    secret = _read_secret(Path(secret_path))
    if secret is None:
        log.debug("daemon secret not present at %s — fallback", secret_path)
        return None

    rid = _next_id()
    ts = time.time()
    try:
        payload_json = json.dumps(payload or {}, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError) as e:
        log.debug("payload not serialisable: %s", e)
        return None

    sig = sign_request(
        request_id=rid, ts=ts, event=event,
        payload_json=payload_json, secret=secret,
    )
    request = {
        "id": rid, "ts": int(ts), "event": event,
        "payload": payload or {}, "sig": sig,
    }
    body = (json.dumps(request) + "\n").encode("utf-8")

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(body)
            # Tell the daemon we won't write any more — it expects exactly
            # one line per connection.
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            chunks: list[bytes] = []
            while True:
                try:
                    buf = sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    break
                if not buf:
                    break
                chunks.append(buf)
            raw = b"".join(chunks)
    except (ConnectionRefusedError, socket.timeout, TimeoutError, OSError) as e:
        log.debug("daemon unreachable on %s:%d: %s", host, port, e)
        return None

    if not raw:
        return None

    try:
        # Server returns a single line; accept extra trailing whitespace.
        line = raw.split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        log.debug("invalid response from daemon: %s", e)
        return None


def ping(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 2.0,
) -> bool:
    """Return True iff the daemon is alive and authenticates this client."""
    resp = call(
        "_ping", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return False
    result = resp.get("result") or {}
    return result.get("protocol") == PROTOCOL_VERSION


def shutdown(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 2.0,
) -> bool:
    """Ask the daemon to shut down cleanly. Return True on a confirmed
    ``{shutdown: true}`` reply, False on any other outcome (daemon down,
    auth failure, timeout, malformed response).

    The graceful path. The daemon receives the request, replies first,
    then triggers ``request_shutdown`` from a side thread so the
    response makes it back. If this returns False, callers that need
    the daemon stopped should fall through to the platform manager
    (``schtasks /End`` / ``systemctl --user stop`` / ``launchctl kill``)
    to force the issue.
    """
    resp = call(
        "_shutdown", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return False
    result = resp.get("result") or {}
    return bool(result.get("shutdown"))


# --------------------------------------------------------------------- #
# v1.4: embedding-server lifecycle wrappers
# --------------------------------------------------------------------- #
#
# Used by :class:`claude_hooks.embedders.LlamafileEmbedder`. The
# embedder's ``daemon_ensure`` hook calls ``embedding_ensure()`` before
# each HTTP request; the call is best-effort by design (the
# LlamafileEmbedder catches all exceptions and falls through to the
# raw HTTP path), so these wrappers raise only on programming errors,
# never on daemon-down / auth-fail / handler-error.

def embedding_ensure(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 60.0,
) -> Optional[dict]:
    """Ask the daemon's embedding manager to spawn (or adopt) the
    llamafile process. Returns the manager's status dict on success::

        {"ready": True, "port": 38092, "mode": "cpu"|"auto",
         "spawned": bool, "gpu_fallback": bool?}

    Returns ``None`` when the daemon is unreachable; returns a dict
    with ``available: False`` when the daemon is up but no
    embedding manager is configured or the spawn failed. The 60 s
    default timeout is generous because cold spawn can include
    model load + GPU init.
    """
    resp = call(
        "_embedding_ensure", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def embedding_status(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 5.0,
) -> Optional[dict]:
    """Snapshot of the embedding manager's runtime state. Returns the
    inner ``EmbeddingManager.status()`` dict on success, ``None`` if the
    daemon is unreachable, or ``{"available": False, ...}`` if the
    daemon is up but the manager isn't configured.
    """
    resp = call(
        "_embedding_status", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def reranker_ensure(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 60.0,
) -> Optional[dict]:
    """Ask the daemon to start (or adopt) the reranker (ch-37). Same
    answers as :func:`embedding_ensure`."""
    resp = call(
        "_reranker_ensure", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def reranker_status(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 5.0,
) -> Optional[dict]:
    """The reranker manager's state; ``None`` when the daemon is down."""
    resp = call(
        "_reranker_status", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def embedding_shutdown(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 15.0,
) -> bool:
    """Tell the daemon to reap the llamafile child (without stopping
    the daemon itself). Used by ``install.py --uninstall`` and by ops
    tooling. Returns True on confirmed reap, False on any other
    outcome.
    """
    resp = call(
        "_embedding_shutdown", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if not resp or not resp.get("ok"):
        return False
    result = resp.get("result") or {}
    return bool(result.get("shutdown"))


# --------------------------------------------------------------------- #
# v1.5 chat-model RPC wrappers
# --------------------------------------------------------------------- #
#
# Mirror the v1.4 ``embedding_*`` shape but with per-label routing.
# All three follow the same error contract:
#   - None              -> daemon unreachable (caller falls back to
#                          inline / surfaces a connect error)
#   - {"available":False, "reason":"..."} -> daemon up but the chat
#                          model manager isn't attached (no
#                          ``chat_models`` block, or registry empty),
#                          or the operation failed (unknown label,
#                          spawn timeout, port collision).
#   - <result dict>     -> success; shape matches ChatModelManager
#                          method's return.


def chat_model_ensure(
    label: str,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 120.0,
) -> Optional[dict]:
    """Ask the daemon's chat-model manager to spawn (or adopt) the
    llamafile process for ``label``. Returns the manager's
    ``ensure_running`` dict on success::

        {"label": "...", "ready": True, "port": 38093,
         "mode": "cpu"|"auto", "spawned": bool,
         "gpu_fallback": bool?, "evicted": [...]}

    Default timeout is 120 s because chat-model cold spawn includes
    model load (potentially 30+ GB of weights, then GPU init).
    Set lower if the caller has its own deadline.
    """
    resp = call(
        "_chat_model_ensure", {"label": label},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def chat_model_status(
    label: Optional[str] = None,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 5.0,
) -> Optional[dict]:
    """Snapshot of one or all chat-model handles.

    With ``label=None`` returns ``{"models": [<row>...], "loaded": N,
    "max_concurrent_loaded": M}``. With ``label="foo"`` the
    ``models`` list contains exactly one row for ``foo``.

    Daemon down → ``None``. Manager not configured →
    ``{"available": False, "reason": ...}``.
    """
    payload: dict = {}
    if label is not None:
        payload["label"] = label
    resp = call(
        "_chat_model_status", payload,
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def chat_model_shutdown(
    label: Optional[str] = None,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 15.0,
) -> Optional[dict]:
    """Tell the daemon to reap one chat-model handle (or all when
    ``label`` is ``None``). Used by the CLI's ``remove`` subcommand
    (to free the port before deleting the registry entry) and by
    ``install.py --uninstall``.

    Returns the manager's reply dict on success. Note that this is
    distinct from ``embedding_shutdown`` (whose terser ``bool``
    contract is preserved for backwards compat).
    """
    payload: dict = {}
    if label is not None:
        payload["label"] = label
    resp = call(
        "_chat_model_shutdown", payload,
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def chat_model_gc(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 30.0,
) -> Optional[dict]:
    """Ask the daemon to reap any chat-model handle whose label is
    no longer in the registry. Useful after ``claude-hooks-models
    remove`` runs without the daemon up — re-running ``gc`` once the
    daemon is back catches the orphan.
    """
    resp = call(
        "_chat_model_gc", {},
        host=host, port=port, secret_path=secret_path, timeout=timeout,
    )
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False,
                "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


# ─── lsp_engine supervision (v1.17) ──────────────────────────────────
#
# The lsp_engine daemons are not spawned by the claude-hooks daemon —
# they are lazy-spawned by whoever has a project in hand — so these are
# a supervisor's verbs, not a launcher's: report, reload, stop, reap.


def _lsp_call(event: str, payload: dict, *, host: str, port: Optional[int],
              secret_path: Path, timeout: float) -> Optional[dict]:
    resp = call(event, payload, host=host, port=port,
                secret_path=secret_path, timeout=timeout)
    if resp is None:
        return None
    if not resp.get("ok"):
        return {"available": False, "reason": resp.get("error", "unknown")}
    return resp.get("result") or {}


def lsp_list(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 15.0,
) -> Optional[dict]:
    """Every lsp_engine daemon on this host, with its engines.

    The question that had no answer before: ``lsp_engine status`` reports
    on one project, if you already know which one to ask about.
    """
    return _lsp_call("_lsp_list", {}, host=host, port=port,
                     secret_path=secret_path, timeout=timeout)


def lsp_reload(
    project: Optional[str] = None,
    *,
    config: bool = True,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 60.0,
) -> Optional[dict]:
    """Reload one daemon, or every daemon when ``project`` is None.

    Fleet-wide matters after an upgrade or an edit to a shared
    ``cclsp.json``: both change what every daemon should be running, and
    a daemon holds the config it parsed at startup.
    """
    return _lsp_call("_lsp_reload", {"project": project, "config": config},
                     host=host, port=port, secret_path=secret_path,
                     timeout=timeout)


def lsp_stop(
    project: Optional[str] = None,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 60.0,
) -> Optional[dict]:
    """Stop one lsp_engine daemon, or all of them."""
    return _lsp_call("_lsp_stop", {"project": project}, host=host, port=port,
                     secret_path=secret_path, timeout=timeout)


def lsp_reap(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    secret_path: Path = DEFAULT_SECRET_PATH,
    timeout: float = 60.0,
) -> Optional[dict]:
    """Run the reaper pass now: orphaned daemons, idle daemons, dead state."""
    return _lsp_call("_lsp_reap", {}, host=host, port=port,
                     secret_path=secret_path, timeout=timeout)


# ----- embedder backend control (ch-33) ------------------------------ #

def embedding_backends(*, refresh: bool = False, host: str = DEFAULT_HOST,
                       port: Optional[int] = None,
                       secret_path: Path = DEFAULT_SECRET_PATH,
                       timeout: float = 300.0) -> Optional[dict]:
    """Backends and devices the embedder can run on. ``None`` = daemon down."""
    return _lsp_call("_embedding_backends", {"refresh": refresh}, host=host,
                     port=port, secret_path=secret_path, timeout=timeout)


def embedding_switch(mode: str, *, device: str = "", pci: str = "",
                     reason: str = "", persist: bool = True,
                     idle_timeout: float = 120.0, force: bool = False,
                     host: str = DEFAULT_HOST, port: Optional[int] = None,
                     secret_path: Path = DEFAULT_SECRET_PATH) -> Optional[dict]:
    """Switch the embedder's backend once it is idle (EmbeddingManager.switch)."""
    return _lsp_call("_embedding_switch", {
        "mode": mode, "device": device, "pci": pci, "reason": reason,
        "persist": persist, "idle_timeout": idle_timeout, "force": force},
        host=host, port=port, secret_path=secret_path,
        timeout=idle_timeout + 240.0)


def embedding_reset(*, idle_timeout: float = 120.0, force: bool = False,
                    host: str = DEFAULT_HOST, port: Optional[int] = None,
                    secret_path: Path = DEFAULT_SECRET_PATH) -> Optional[dict]:
    """Back to the configured backend."""
    return _lsp_call("_embedding_reset", {"idle_timeout": idle_timeout, "force": force},
                     host=host, port=port, secret_path=secret_path,
                     timeout=idle_timeout + 240.0)
