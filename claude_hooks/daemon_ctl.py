"""Cross-platform control surface for the long-lived claude-hooks-daemon.

The daemon is launched by an autostart entry installed by ``install.py``
(systemd / launchd / Windows Task Scheduler). Once running, this CLI
gives users a single command to inspect and manage it without
remembering each platform's tooling::

    claude-hooks-daemon-ctl status     # alive? autostart entry?
    claude-hooks-daemon-ctl start      # /Run / start / kickstart
    claude-hooks-daemon-ctl stop       # graceful _shutdown, fall back to platform End
    claude-hooks-daemon-ctl restart    # stop + bounded ping wait + start
    claude-hooks-daemon-ctl tail [-n]  # print log path or last N lines

Design choices:

- **Graceful first, force second.** ``stop`` issues an HMAC-signed
  ``_shutdown`` over the daemon's own socket; only on failure does it
  fall through to ``schtasks /End`` / ``systemctl --user stop`` /
  ``launchctl kill SIGTERM``. The daemon's reply arrives before its
  request_shutdown thread tears down the socket.
- **Exit codes are scriptable.** ``status`` returns 0 when the daemon
  is responding, 1 when down but registered, 2 when not registered at
  all. Other verbs return 0 on apparent success, non-zero on any
  inability to do the thing.
- **No new dependencies.** Re-uses ``install._start_daemon_via_platform``
  / ``_detect_existing_daemon_entry`` and adds tiny stop/log helpers
  alongside them rather than duplicating dispatch logic. Keeps the
  Windows / systemd / launchd quirks in one place.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

# Late imports to avoid pulling install.py at module-level — install.py
# triggers conda detection which is slow and irrelevant for status.
from claude_hooks import daemon_client
from claude_hooks.daemon import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_SECRET_PATH,
    resolve_port,
)


_GRACEFUL_STOP_TIMEOUT = 5.0   # seconds to wait for ping to drop after stop
_RESTART_PING_TIMEOUT = 15.0   # seconds to wait for ping to come up after start


# ===================================================================== #
# Platform-specific stop / log helpers
# ===================================================================== #
def _platform_stop() -> bool:
    """Force-stop via the platform manager. Returns True if the manager
    accepted the command (which doesn't strictly guarantee the process
    is gone, but is the best signal we have without sniffing again)."""
    if os.name == "nt":
        # schtasks /End is non-elevated-friendly for the current user's
        # tasks — no UAC prompt unlike /Create.
        rc = subprocess.run(
            ["schtasks", "/End", "/TN", "claude-hooks-daemon"],
            capture_output=True, text=True,
        )
        return rc.returncode == 0

    if Path("/etc/systemd/system/claude-hooks-daemon.service").exists():
        rc = subprocess.run(
            ["systemctl", "stop", "claude-hooks-daemon.service"],
            capture_output=True, text=True,
        )
        return rc.returncode == 0

    plist = (
        Path.home() / "Library" / "LaunchAgents"
        / "com.claude-hooks.daemon.plist"
    )
    if plist.exists():
        try:
            uid = os.getuid()  # type: ignore[attr-defined]
        except AttributeError:
            uid = 0
        rc = subprocess.run(
            ["launchctl", "kill", "SIGTERM",
             f"gui/{uid}/com.claude-hooks.daemon"],
            capture_output=True, text=True,
        )
        return rc.returncode == 0

    return False


def _platform_log_path() -> Optional[Path]:
    """Best-effort path to the daemon's stderr/stdout log, or None.

    On Linux/macOS the platform manager owns the log (journalctl /
    Apple's unified log), so we return None and ``tail`` prints the
    canonical command instead. On Windows we ship a fixed path because
    Task Scheduler doesn't expose its own log surface.
    """
    if os.name == "nt":
        # The Task Scheduler entry redirects stderr here. install.py
        # writes this path into the XML's Action.WorkingDirectory neighbour.
        return Path(os.environ.get("USERPROFILE") or Path.home()) / ".claude" / "claude-hooks-daemon.log"
    return None


def _platform_log_command() -> Optional[list[str]]:
    """The shell command users should run to tail logs on platforms
    where we don't own the file. Returns None if a file path is
    available via ``_platform_log_path`` instead."""
    if os.name == "nt":
        return None
    if Path("/etc/systemd/system/claude-hooks-daemon.service").exists():
        return ["journalctl", "-u", "claude-hooks-daemon.service", "-f"]
    if (Path.home() / "Library" / "LaunchAgents" / "com.claude-hooks.daemon.plist").exists():
        return ["log", "stream", "--predicate",
                "process == 'python' OR subsystem == 'com.claude-hooks.daemon'"]
    return None


# ===================================================================== #
# Verbs
# ===================================================================== #
def cmd_status(*, host: str, port: Optional[int] = None,
               secret_path: Path) -> int:
    """Report whether the daemon is alive and the autostart entry exists.

    Exit codes::

      0   responding on host:port
      1   not responding but autostart is installed
      2   not responding and no autostart entry — daemon was never installed
    """
    port = port if port is not None else resolve_port()
    alive = daemon_client.ping(
        host=host, port=port, secret_path=Path(secret_path),
    )
    entry = _detect_entry()

    if alive:
        print(f"daemon: responding on {host}:{port}")
        if entry:
            print(f"autostart: {entry}")
        else:
            print("autostart: NOT INSTALLED — daemon is running ad-hoc")
        return 0

    if entry:
        print(f"daemon: NOT RESPONDING on {host}:{port}")
        print(f"autostart: {entry}")
        print("hint: claude-hooks-daemon-ctl start")
        return 1

    print("daemon: NOT RESPONDING")
    print("autostart: NOT INSTALLED")
    print("hint: python install.py  (then opt in to the daemon)")
    return 2


def cmd_start(*, host: str, port: Optional[int] = None, secret_path: Path,
              wait: float = _RESTART_PING_TIMEOUT) -> int:
    """Idempotent start. If already responding, do nothing and return 0.

    ``port=None`` follows the port file; an explicit port is honoured
    as-is, including while waiting.
    """
    at = port if port is not None else resolve_port()
    if daemon_client.ping(
        host=host, port=at, secret_path=Path(secret_path), timeout=1.5,
    ):
        print(f"daemon: already responding on {host}:{at}")
        return 0

    if not _detect_entry():
        print("daemon: no autostart entry — run `python install.py` first",
              file=sys.stderr)
        return 2

    print("daemon: starting via platform manager...")
    _platform_start()
    live = _wait_for_ping(host=host, port=port, secret_path=Path(secret_path),
                          timeout=wait)
    if live:
        print(f"daemon: responding on {host}:{live}")
        return 0
    print(f"daemon: did not come up within {wait:.0f}s", file=sys.stderr)
    return 1


def cmd_stop(*, host: str, port: Optional[int] = None, secret_path: Path,
             wait: float = _GRACEFUL_STOP_TIMEOUT) -> int:
    """Graceful first (HMAC ``_shutdown``), force second (platform End).

    Resolved once: we are talking to a daemon that already exists, and
    it is not going to move while we shut it down.
    """
    port = port if port is not None else resolve_port()
    spath = Path(secret_path)
    alive = daemon_client.ping(
        host=host, port=port, secret_path=spath, timeout=1.5,
    )
    if not alive:
        print("daemon: not running")
        # Don't bother with platform End if it isn't even up.
        return 0

    print("daemon: requesting graceful shutdown...")
    if daemon_client.shutdown(
        host=host, port=port, secret_path=spath, timeout=2.0,
    ) and _wait_for_ping_gone(
        host=host, port=port, secret_path=spath, timeout=wait,
    ):
        print("daemon: stopped")
        return 0

    print("daemon: graceful shutdown didn't take — falling back to platform manager")
    if _platform_stop() and _wait_for_ping_gone(
        host=host, port=port, secret_path=spath, timeout=wait,
    ):
        print("daemon: stopped (via platform manager)")
        return 0

    print(f"daemon: still responding {wait:.0f}s after stop attempts",
          file=sys.stderr)
    return 1


def cmd_restart(*, host: str, port: Optional[int] = None,
                secret_path: Path) -> int:
    """Stop (idempotent) then start. Skips the stop when daemon isn't up."""
    rc_stop = cmd_stop(host=host, port=port, secret_path=secret_path)
    if rc_stop != 0:
        return rc_stop
    # A minor delay lets the platform manager fully release the port —
    # particularly relevant on Windows where the previous Task Scheduler
    # process may still be tearing down when we reissue /Run.
    time.sleep(0.5)
    return cmd_start(host=host, port=port, secret_path=secret_path)


def cmd_tail(*, n: int) -> int:
    """Show the platform-specific log path or invocation command."""
    path = _platform_log_path()
    if path is not None:
        if not path.exists():
            print(f"log file does not exist yet: {path}")
            print("hint: start the daemon first")
            return 1
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError as e:
            print(f"could not read {path}: {e}", file=sys.stderr)
            return 1
        for line in lines[-n:]:
            sys.stdout.write(line)
        return 0

    cmd = _platform_log_command()
    if cmd is not None:
        print("daemon logs are owned by the platform — run:")
        print(f"  {' '.join(cmd)}")
        return 0

    print("no autostart entry installed — daemon writes to the calling shell's stderr",
          file=sys.stderr)
    return 2


# ===================================================================== #
# Helpers — small wrappers around install.py's existing dispatch
# ===================================================================== #
def _detect_entry() -> Optional[str]:
    """Lazy import of install._detect_existing_daemon_entry. Returns the
    short description string ('Windows scheduled task ...' / etc.) or None.
    Lazy because install.py runs conda detection at import."""
    try:
        import install  # noqa: WPS433
    except ImportError:
        return None
    fn = getattr(install, "_detect_existing_daemon_entry", None)
    if fn is None:
        return None
    try:
        return fn()
    except Exception:
        return None


def _platform_start() -> None:
    """Lazy import of install._start_daemon_via_platform."""
    try:
        import install  # noqa: WPS433
    except ImportError:
        return
    fn = getattr(install, "_start_daemon_via_platform", None)
    if fn is None:
        return
    try:
        fn()
    except Exception as e:
        print(f"  [!!] platform start failed: {e}", file=sys.stderr)


def _wait_for_ping(*, host: str, port: Optional[int], secret_path: Path,
                   timeout: float, interval: float = 0.25) -> Optional[int]:
    """Poll ping until it answers or the timeout expires.

    Returns the port it answered on, or ``None``.

    ``port=None`` means "wherever the daemon ends up", and the port is
    re-resolved on every attempt. That matters because this is the loop
    that waits for a *starting* daemon, and the port file it reads is
    written by the very process it is waiting for: resolving once up
    front reads the value from before the start. On a host where the
    daemon cannot have the default port — Windows reserves ranges, and
    they move at every boot — that means polling a port nothing will
    ever listen on, then reporting a failure for a daemon that came up
    fine somewhere else.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        at = port if port is not None else resolve_port()
        if daemon_client.ping(
            host=host, port=at, secret_path=secret_path, timeout=0.5,
        ):
            return at
        time.sleep(interval)
    return None


def _wait_for_ping_gone(*, host: str, port: int, secret_path: Path,
                        timeout: float, interval: float = 0.1) -> bool:
    """Poll ping until False or timeout. Returns True if daemon stopped."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not daemon_client.ping(
            host=host, port=port, secret_path=secret_path, timeout=0.5,
        ):
            return True
        time.sleep(interval)
    return False


# ===================================================================== #
# CLI
# ===================================================================== #
def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="claude-hooks-daemon-ctl",
        description="Status / start / stop / restart / tail the claude-hooks-daemon.",
    )
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help=f"daemon host (default {DEFAULT_HOST})")
    # No literal default: the daemon may have bound elsewhere (Windows
    # reserved ranges), and pinning DEFAULT_PORT here would make `status`
    # report NOT RESPONDING against a perfectly healthy daemon.
    ap.add_argument("--port", type=int, default=None,
                    help=(f"daemon port (default: the port file, "
                          f"else {DEFAULT_PORT})"))
    ap.add_argument("--secret", type=Path, default=DEFAULT_SECRET_PATH,
                    help="path to the daemon's HMAC secret file")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="report responding / autostart / hints")
    sub.add_parser("start", help="start via platform manager (idempotent)")
    sub.add_parser("stop", help="graceful shutdown, fall back to platform End")
    sub.add_parser("restart", help="stop + start, with bounded ping waits")
    p_tail = sub.add_parser("tail", help="show last N lines or log command")
    p_tail.add_argument("-n", type=int, default=80,
                        help="number of trailing lines (default 80)")

    p_lsp = sub.add_parser(
        "lsp", help="supervise the per-repository lsp_engine daemons")
    lsp_sub = p_lsp.add_subparsers(dest="lsp_cmd", required=True)
    lsp_sub.add_parser("list", help="every lsp_engine daemon on this host")
    p_rl = lsp_sub.add_parser(
        "reload",
        help="stop the language servers and re-read the config, keeping "
             "the daemon and its sessions")
    p_rl.add_argument("--project", default=None,
                      help="one project (any path inside it); "
                           "default: every daemon on the host")
    p_rl.add_argument("--keep-config", action="store_true",
                      help="stop the servers but keep the loaded config")
    p_ls = lsp_sub.add_parser("stop", help="stop lsp_engine daemons")
    p_ls.add_argument("--project", default=None,
                      help="one project; default: every daemon on the host")
    lsp_sub.add_parser(
        "reap", help="stop orphaned and idle daemons, clear dead state")

    p_emb = sub.add_parser(
        "embedder", help="the daemon-managed embedder: backends, GPUs, switch")
    emb_sub = p_emb.add_subparsers(dest="emb_cmd", required=True)
    p_es = emb_sub.add_parser("status", help="backend in force, device, PCI, fallback")
    p_eb = emb_sub.add_parser(
        "backends", help="cpu / vulkan / cuda and every GPU with its PCI address")
    p_eb.add_argument("--refresh", action="store_true",
                      help="list the devices again instead of the 5-minute cache")
    p_sw = emb_sub.add_parser(
        "switch", help="move the embedder to another backend once it is idle")
    p_sw.add_argument("mode", choices=("cpu", "vulkan", "cuda"))
    p_sw.add_argument("--device", default="",
                      help="device id (Vulkan0, CUDA1) or part of its name")
    p_sw.add_argument("--pci", default="", help="device by PCI address (dddd:bb:dd.f)")
    p_sw.add_argument("--reason", default="", help="why (shown in status)")
    p_sw.add_argument("--timeout", type=float, default=120.0,
                      help="seconds to wait for the embedder to go idle (default 120)")
    p_sw.add_argument("--force", action="store_true",
                      help="restart after --timeout even if still busy")
    p_sw.add_argument("--no-persist", action="store_true",
                      help="forget the switch when the daemon restarts")
    p_rs = emb_sub.add_parser("reset", help="back to the configured backend")
    p_rs.add_argument("--timeout", type=float, default=120.0)
    p_rs.add_argument("--force", action="store_true")
    for sp in (p_es, p_eb, p_sw, p_rs):
        sp.add_argument("--json", action="store_true", help="print the raw answer")
    p_rr = sub.add_parser(
        "reranker", help="the daemon-managed reranker (ch-37): status, start")
    rr_sub = p_rr.add_subparsers(dest="rr_cmd", required=True)
    for name, hlp in (("status", "running, port, backend (the embedder's)"),
                      ("start", "start it now (it is kept alive by default)")):
        rr_sub.add_parser(name, help=hlp).add_argument(
            "--json", action="store_true", help="print the raw answer")
    return ap


def _fmt_device(d: Optional[dict]) -> str:
    if not d:
        return "-"
    mem = f", {d['memory_mib']} MiB" if d.get("memory_mib") else ""
    return f"{d['id']} {d['name']}{mem}, pci {d.get('pci') or 'unknown'}"


def _print_status(st: dict) -> None:
    b = st.get("backend") or {}
    print(f"backend  : {b.get('mode')} ({b.get('source')}"
          + (f", reason: {b['reason']}" if b.get("reason") else "") + ")")
    print(f"running  : {'yes' if st.get('alive') else 'no'}"
          + (f", pid {st.get('pid')}, port {st.get('port')}" if st.get("alive") else "")
          + f", effective mode {st.get('mode')}")
    print(f"device   : {_fmt_device(st.get('device'))}")
    if st.get("fallback_reason"):
        print(f"fallback : {st['fallback_reason']}")


def cmd_embedder(args, **common) -> int:
    """List the embedder's backends and GPUs, and switch between them.

    The switch is graceful: the daemon waits until no embed is in
    flight, then restarts the llamafile on the new backend (and checks
    its vectors). A gate that needs the GPU switches the embedder to
    cpu first and resets it after.
    """
    from claude_hooks import daemon_client as dc

    if args.emb_cmd == "status":
        res = dc.embedding_status(**common)
    elif args.emb_cmd == "backends":
        res = dc.embedding_backends(refresh=args.refresh, **common)
    elif args.emb_cmd == "switch":
        res = dc.embedding_switch(args.mode, device=args.device, pci=args.pci,
                                  reason=args.reason, persist=not args.no_persist,
                                  idle_timeout=args.timeout, force=args.force, **common)
    else:
        res = dc.embedding_reset(idle_timeout=args.timeout, force=args.force, **common)
    if res is None:
        print("daemon NOT RESPONDING — start it with `claude-hooks-daemon-ctl start`")
        return 2
    if res.get("available") is False:
        print(f"unavailable: {res.get('reason')}")
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 1
    if args.emb_cmd == "status":
        _print_status(res)
        return 0
    if args.emb_cmd == "backends":
        for name, info in res.get("backends", {}).items():
            mark = "available" if info.get("available") else "unavailable"
            print(f"{name:7s} {mark}" + (f" — {info['reason']}" if info.get("reason") else ""))
            for d in info.get("devices", []):
                print(f"        {_fmt_device(d)}")
        print()
        _print_status(res.get("current") or {})
        return 0
    if not res.get("ok"):
        print(f"not switched: {res.get('error')}")
        return 1
    how = ("restarted" + (" (forced while busy)" if res.get("forced") else "")
           + f" after {res.get('waited_s')} s") if res.get("restarted") else \
        "not running; the next embed starts on it"
    print(f"switched, {how}")
    _print_status(res.get("status") or {})
    return 0


def cmd_reranker(args, **common) -> int:
    """The reranker runs on the embedder's backend: switch or reset the
    embedder (``embedder switch`` / ``reset``) and it follows."""
    from claude_hooks import daemon_client as dc

    res = (dc.reranker_status(**common) if args.rr_cmd == "status"
           else dc.reranker_ensure(**common))
    if res is None:
        print("daemon NOT RESPONDING — start it with `claude-hooks-daemon-ctl start`")
        return 2
    if res.get("available") is False:
        print(f"unavailable: {res.get('reason')}")
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
        return 0
    if args.rr_cmd == "start":
        print(f"ready on port {res.get('port')} ({res.get('mode')})"
              + (", started" if res.get("spawned") else ", already running"))
        return 0
    print(f"model    : {res.get('model')} (keep_alive {res.get('keep_alive')})")
    _print_status(res)
    return 0


def cmd_lsp(args, **common) -> int:
    """Supervisor verbs for the lsp_engine daemons.

    These daemons are lazy-spawned by whoever needs one and outlive that
    process on purpose — a warm language server is the whole point. What
    was missing is everything after: nothing could list them, nothing
    reaped one whose project had been deleted, and nothing could apply a
    config change without killing it, which on Windows had no supported
    route.
    """
    from claude_hooks import daemon_client as dc

    if args.lsp_cmd == "list":
        res = dc.lsp_list(**common)
    elif args.lsp_cmd == "reload":
        res = dc.lsp_reload(args.project, config=not args.keep_config,
                            **common)
    elif args.lsp_cmd == "stop":
        res = dc.lsp_stop(args.project, **common)
    else:
        res = dc.lsp_reap(**common)

    if res is None:
        print("daemon NOT RESPONDING — start it with "
              "`claude-hooks-daemon-ctl start`")
        return 2
    if not res.get("available", True):
        print(f"unavailable: {res.get('reason')}")
        return 1
    print(json.dumps(res, indent=2))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    # Deliberately left unresolved: each command resolves at the point
    # it needs a port, because `start` has to re-resolve while waiting.
    common = {
        "host": args.host, "port": args.port, "secret_path": args.secret,
    }
    if args.cmd == "status":
        return cmd_status(**common)
    if args.cmd == "start":
        return cmd_start(**common)
    if args.cmd == "stop":
        return cmd_stop(**common)
    if args.cmd == "restart":
        return cmd_restart(**common)
    if args.cmd == "tail":
        return cmd_tail(n=args.n)
    if args.cmd == "lsp":
        return cmd_lsp(args, **common)
    if args.cmd == "embedder":
        return cmd_embedder(args, **common)
    if args.cmd == "reranker":
        return cmd_reranker(args, **common)
    return 2  # unreachable — argparse rejects unknown subcommand


if __name__ == "__main__":
    raise SystemExit(main())
