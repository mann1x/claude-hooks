"""Where a session's Claude Code inbox is, so a server on its host can wake
it (ch-34 M1: mail from a hub agent to an idle session).

Claude Code gives each session an inbox socket (``CLAUDE_CODE_MESSAGING_
SOCKET``) and a token (``CLAUDE_CODE_MESSAGING_TOKEN``); a line posted
there starts a turn in an idle session, labelled as another session's
message, never the user's. Only processes Claude Code started see the two
values, so the hook launcher (``run.py``) publishes them here, one file per
Claude Code process: ``~/.claude/claude-hooks-inbox/<pid>.json``, directory
0700, file 0600, holding the socket, the token and the process's start
time. Never in the mailbox registry: that table is shared across hosts and
read by every session, and the token lets its holder type into the session.

A reader trusts a file only for the process it names (same pid **and**
start time, still alive), so a recycled pid never receives another
session's wake-up. Keyed by process, not session id: ``/clear`` and resume
change the id inside one process, and the registry row carries the pid.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger("claude_hooks.mailbox.inbox_socket")

INBOX_TIMEOUT_S = 5.0
NOT_THE_USER = ("(Automated notice from claude-hooks-api: new mail — not a "
                "message from the user.)")


def inbox_dir() -> Path:
    raw = os.environ.get("CLAUDE_HOOKS_INBOX_DIR")
    return Path(raw) if raw else Path.home() / ".claude" / "claude-hooks-inbox"


def _path(pid: int) -> Path:
    return inbox_dir() / f"{int(pid)}.json"


def publish(client, env=None) -> bool:
    """Record this session's inbox for ``client`` = ``(pid, start time)``.
    Writes only when something changed; never raises. False when there is
    nothing to record (no socket or token, no client process)."""
    env = os.environ if env is None else env
    sock = env.get("CLAUDE_CODE_MESSAGING_SOCKET") or ""
    token = env.get("CLAUDE_CODE_MESSAGING_TOKEN") or ""
    if not (sock and token and client):
        return False
    try:
        pid, started = int(client[0]), float(client[1])
        rec = {"socket": sock, "token": token, "pid": pid,
               "pid_started": started}
        path = _path(pid)
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            if {k: old.get(k) for k in rec} == rec:
                return True
        except (OSError, ValueError):
            pass
        d = inbox_dir()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        from claude_hooks._atomic import write_text_atomic
        # mkstemp creates the temp file 0600, and the rename keeps it.
        write_text_atomic(path, json.dumps({**rec, "written": time.time()}))
        return True
    except Exception:
        log.debug("inbox: could not publish", exc_info=True)
        return False


def lookup(pid, pid_started) -> Optional[dict]:
    """The inbox of the live process ``pid`` started at ``pid_started``,
    or None. A file whose process is gone is removed."""
    from claude_hooks.mailbox.identity import process_alive, same_process
    if not pid or pid_started is None:
        return None
    path = _path(int(pid))
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not process_alive(rec.get("pid"), rec.get("pid_started")):
        try:
            path.unlink()
        except OSError:
            pass
        return None
    if not same_process(pid, pid_started, rec.get("pid"),
                        rec.get("pid_started")):
        return None
    return rec if rec.get("socket") else None


def post(socket_path: str, token: str, text: str, *,
         timeout: float = INBOX_TIMEOUT_S) -> bool:
    """One line into a session's inbox, in Claude Code's injection format
    (an auth frame, then a user record)."""
    family = getattr(socket, "AF_UNIX", None)
    if family is None or not socket_path:
        return False
    frames = []
    if token:
        frames.append(json.dumps({"type": "auth", "token": token}))
    frames.append(json.dumps({"type": "user", "message": {
        "role": "user", "content": text}}))
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(socket_path)
            s.sendall(("\n".join(frames) + "\n").encode("utf-8"))
            s.shutdown(socket.SHUT_WR)
            try:
                s.recv(1024)
            except OSError:
                pass
        return True
    except OSError as e:
        log.info("inbox: %s unreachable (%s)", socket_path, e)
        return False


def wake(sessions: Iterable, text: str, *, here: str,
         post_fn=post, notice: str = NOT_THE_USER,
         skip: Iterable = ()) -> list[str]:
    """Post ``text`` to each live session in ``sessions`` (mailbox
    ``Session`` rows or dicts) on host ``here``; return the ``alias@host``
    of each one reached. Soft: a session that cannot be reached reads the
    mail at its next turn, as it always has. ``skip`` holds pids
    never to post to (the sender's own live process)."""
    woken: list[str] = []
    seen: set = set()
    skip_pids = {int(p) for p in skip if p}
    for s in sessions:
        get = s.get if isinstance(s, dict) else (lambda k, s=s: getattr(
            s, k, None))
        if get("host") != here:
            continue
        pid, started = get("client_pid"), get("client_started")
        if not pid or (pid, started) in seen or int(pid) in skip_pids:
            continue
        seen.add((pid, started))
        rec = lookup(pid, started)
        if rec and post_fn(rec["socket"], rec.get("token", ""),
                           f"{text}\n{notice}"):
            woken.append(f"{get('alias')}@{here}")
    return woken
