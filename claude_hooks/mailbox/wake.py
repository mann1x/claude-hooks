"""Ring the recipient's doorbell for every message (owner, 2026-12-13).

Mail is noticed at the recipient's next prompt or Stop, so an idle
session sat on it until someone typed — exactly the case a doorbell is
for. The send used to leave the ringing to the sending session
(``doorbell()`` in ``tools.py`` suggested a ``SendMessage``), and sessions
skipped it, most of all when the recipient looked idle.

Now the mailbox rings it itself, through the recipient's Claude Code
inbox socket (``inbox_socket``; a line posted there starts a turn,
labelled as a notice, never as the user):

- **The send** (``mailbox-send``, ``mailbox-ack``) wakes recipients on its
  own host at once (:func:`wake_ids`) and stamps ``woken_at``.
- **Each host's daemon** (:class:`MailboxWakeThread`) wakes its own
  sessions for mail nobody has rung yet — mail sent from another host, or
  a session whose inbox was not reachable at send time — every
  ``wake_interval_seconds`` (5), for mail at most ``wake_window_seconds``
  (3600) old, so a deploy never rings for last week's mail.

A message is stamped only once a session was reached; an unreachable one
is retried each tick inside the window. Soft throughout: a session that
cannot be woken still reads its mail at its next turn.
"""
from __future__ import annotations

import logging
import socket
import threading
from collections import OrderedDict
from datetime import timedelta
from typing import Callable, Optional, Sequence

from claude_hooks.mailbox import inbox_socket

log = logging.getLogger("claude_hooks.mailbox.wake")

DEFAULT_INTERVAL_S = 5.0
MIN_INTERVAL_S = 1.0
DEFAULT_WINDOW_S = 3600.0
SEND_GRACE_S = 3.0

MAIL_NOTICE = ("(Automated notice from the claude-hooks mailbox — not a "
               "message from the user.)")


def can_wake() -> bool:
    """Claude Code's inbox is a Unix socket; a Python without AF_UNIX
    (Windows) cannot post to it."""
    return getattr(socket, "AF_UNIX", None) is not None


def _addr(alias, host) -> str:
    return f"{alias}@{host}" if host else str(alias or "")


def _text(rows: Sequence[dict]) -> str:
    ids = ", ".join(f"#{r['id']}" for r in rows)
    first = rows[0]
    subj = "; ".join(dict.fromkeys(str(r.get("subject") or "")
                                   for r in rows))
    return (f"New mail {ids} from "
            f"{_addr(first.get('from_alias'), first.get('from_host'))}: "
            f"{subj}\nRead it with mailbox-read (mailbox-list shows your "
            "inbox).")


def wake_rows(store, rows: Sequence[dict], *, here: str,
              me: tuple = (), skip_pids: Sequence[int] = (),
              wake_fn: Optional[Callable] = None) -> tuple[list[int], list[str]]:
    """Wake the recipients of ``rows`` (``MailboxStore.unwoken`` rows) that
    live on ``here``; stamp ``woken_at`` on each message whose recipient
    was reached. Returns ``(stamped ids, alias@host reached)``."""
    wake_fn = wake_fn or inbox_socket.wake
    groups: "OrderedDict[tuple, list[dict]]" = OrderedDict()
    for r in rows:
        if r.get("to_session"):
            key = ("session", r["to_session"], r.get("from_alias"),
                   r.get("from_host"))
        elif r.get("to_alias") and r.get("to_host") == here:
            if (r["to_alias"], r["to_host"]) == tuple(me):
                continue
            key = ("slot", (r["to_alias"], r["to_host"]),
                   r.get("from_alias"), r.get("from_host"))
        else:
            continue
        groups.setdefault(key, []).append(r)
    stamped: list[int] = []
    reached: list[str] = []
    for key, msgs in groups.items():
        try:
            if key[0] == "session":
                slots = store.session_rows([key[1]])
            else:
                slots = store.slot_rows([key[1]])
            slots = [s for s in slots
                     if (s.get("alias"), s.get("host")) != tuple(me)]
            if not slots:
                continue
            woken = wake_fn(slots, _text(msgs), here=here,
                            notice=MAIL_NOTICE, skip=skip_pids)
        except Exception:
            log.info("mailbox: waking %s failed", key[1], exc_info=True)
            continue
        if woken:
            stamped += [int(m["id"]) for m in msgs]
            reached += [w for w in woken if w not in reached]
    if stamped:
        try:
            store.mark_woken(stamped)
        except Exception:
            log.info("mailbox: could not stamp woken_at", exc_info=True)
    return stamped, reached


def wake_ids(store, ids: Sequence[int], *, here: str, me: tuple = (),
             skip_pids: Sequence[int] = (),
             wake_fn: Optional[Callable] = None) -> list[str]:
    """The send's own ring: wake the recipients of the messages just
    written. Returns the ``alias@host`` reached; never raises."""
    if not can_wake() and wake_fn is None:
        return []
    try:
        rows = store.unwoken(ids=list(ids))
        return wake_rows(store, rows, here=here, me=me,
                         skip_pids=skip_pids, wake_fn=wake_fn)[1]
    except Exception:
        log.info("mailbox: wake after send failed", exc_info=True)
        return []


def sweep(store, *, here: str, window_s: float = DEFAULT_WINDOW_S,
          wake_fn: Optional[Callable] = None) -> list[int]:
    """One daemon tick: wake this host's sessions for mail not yet rung."""
    from claude_hooks.mailbox.store import utcnow
    now = utcnow()
    # Leave a send a moment to ring and stamp its own mail.
    rows = store.unwoken(since=now - timedelta(seconds=window_s),
                         before=now - timedelta(seconds=SEND_GRACE_S))
    return wake_rows(store, rows, here=here, wake_fn=wake_fn)[0]


def settings(cfg: Optional[dict]) -> dict:
    section = {}
    if isinstance(cfg, dict):
        section = (cfg.get("hooks") or {}).get("mailbox") or {}
    out = {"enabled": bool(section.get("enabled", False))
           and bool(section.get("wake", True)),
           "interval": DEFAULT_INTERVAL_S, "window": DEFAULT_WINDOW_S}
    for key, name in (("interval", "wake_interval_seconds"),
                      ("window", "wake_window_seconds")):
        try:
            if section.get(name) is not None:
                out[key] = float(section[name])
        except (TypeError, ValueError):
            log.debug("mailbox: ignoring bad %s=%r", name, section.get(name))
    out["interval"] = max(MIN_INTERVAL_S, out["interval"])
    return out


class MailboxWakeThread(threading.Thread):
    """The daemon's half: rings this host's sessions for mail the send
    could not ring (another host's send, an unreachable inbox)."""

    def __init__(self, cfg: dict, *, stop_event: threading.Event,
                 store_factory: Optional[Callable] = None,
                 here: Optional[str] = None):
        super().__init__(name="mailbox-wake", daemon=True)
        self._cfg = cfg
        self._stop_event = stop_event
        self._store_factory = store_factory
        self._here = here

    def run(self) -> None:
        s = settings(self._cfg)
        try:
            if self._store_factory is not None:
                store = self._store_factory()
            else:
                from claude_hooks.mailbox.relay import _store_from_config
                store = _store_from_config(self._cfg)
            from claude_hooks.mailbox.store import host_name
            here = self._here or host_name()
        except Exception as e:
            log.info("mailbox wake thread not running: %s", e)
            return
        while not self._stop_event.is_set():
            try:
                sweep(store, here=here, window_s=s["window"])
            except Exception as e:
                log.debug("mailbox wake tick failed: %s", e)
            self._stop_event.wait(s["interval"])


def start_wake_thread(cfg: dict, *, stop_event: threading.Event
                      ) -> Optional[MailboxWakeThread]:
    if not settings(cfg)["enabled"] or not can_wake():
        return None
    t = MailboxWakeThread(cfg, stop_event=stop_event)
    t.start()
    return t
