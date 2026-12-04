"""The mail routes of ``claude-hooks-api`` (docs/PLAN-resource-api.md §4,
ch-34 M1).

Everything goes through the existing :class:`MailboxStore` — addressing,
dedupe, durable aliases, paging — so a hub agent is one more mailbox user,
not a second implementation. An agent's address is a **durable alias owned
by its hub** (``owner = hub:<hub_id>``, from the token, never the request),
and a token acts only as aliases its hub owns.

Two things exist only here:

* ``delivered_at`` — ``GET /v1/mail/wait`` hands a hub its agents' new mail
  (never the body) and keeps handing it until ``POST /v1/mail/delivered``
  says the hub committed it: at-least-once, made once by the hub's own
  dedupe. It is not the mailbox ack, which needs a read and is a note to
  the sender.
* waking a session — mail to a session on this server's host is pushed into
  that session's Claude Code inbox (``claude_hooks/mailbox/inbox_socket``);
  elsewhere the session's next turn is the delivery, as for any mail.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from claude_hooks.mailbox.addressing import AddressError
from claude_hooks.mailbox.filters import (
    FilterError, page_number, page_size, parse_when)
from claude_hooks.mailbox.store import MailboxError, MailboxStore

log = logging.getLogger("claude_hooks.netapi.mail")

WAIT_POLL_S = 1.0
MAX_SUBJECT = 300
MAX_BODY_CHARS = 200_000
MAX_TTL_DAYS = 3650


def _ts(v) -> Optional[str]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    return str(v)


def _addr(alias, host) -> Optional[str]:
    if not alias:
        return None
    return f"{alias}@{host}" if host else str(alias)


def _list(raw) -> list:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    return [raw]


class MailRoutes:
    """Bound to one :class:`~claude_hooks.netapi.server.Api`; its methods
    raise the Api's ``ApiError``."""

    def __init__(self, store: Optional[MailboxStore], *, here: str,
                 error: type, clock: Callable[[], float] = time.time,
                 wait_poll_s: float = WAIT_POLL_S,
                 wake_fn: Optional[Callable] = None):
        self.store, self.here, self.Err = store, here, error
        self.clock, self.wait_poll_s = clock, wait_poll_s
        if wake_fn is None:
            from claude_hooks.mailbox.inbox_socket import wake
            wake_fn = wake
        self.wake_fn = wake_fn

    # ─── dispatch ────────────────────────────────────────────────────

    def route(self, method, p, query, body, hub, max_wait_s: float):
        if self.store is None:
            raise self.Err(503, "mail_unavailable", "this server has no "
                           "SQL-backed mailbox (pgvector / sqlite_vec)")
        try:
            return self._route(method, p, query, body, hub, max_wait_s)
        except (MailboxError, AddressError) as e:
            raise self.Err(409 if isinstance(e, MailboxError) else 400,
                           "refused" if isinstance(e, MailboxError)
                           else "bad_address", str(e))

    def _route(self, method, p, query, body, hub, max_wait_s):
        if p == ["aliases"]:
            if method == "GET":
                return 200, self.aliases(hub)
            if method == "POST":
                return self.register(body, hub)
        if len(p) == 2 and p[0] == "aliases" and method == "DELETE":
            return 200, self.remove(p[1], hub)
        if p == ["sessions"] and method == "GET":
            return 200, self.sessions(query)
        if p == ["messages"] and method == "POST":
            return self.send(body, hub)
        if p == ["inbox"] and method == "GET":
            return 200, self.inbox(query, hub)
        if p == ["read"] and method == "POST":
            return 200, self.read(body, hub)
        if p == ["ack"] and method == "POST":
            return 200, self.ack(body, hub)
        if p == ["wait"] and method == "GET":
            return 200, self.wait(query, hub, max_wait_s)
        if p == ["delivered"] and method == "POST":
            return 200, self.delivered(body, hub)
        raise self.Err(404, "not_found",
                       f"no route {method} /v1/mail/{'/'.join(p)}")

    # ─── identity ────────────────────────────────────────────────────

    @staticmethod
    def owner(hub) -> str:
        return f"hub:{hub.hub_id}"

    def _owned_rows(self, hub) -> list[dict]:
        rows = self.store.durable_rows(owner=self.owner(hub))
        return [r for r in rows
                if self.store.owned(r["alias"], r["host"], self.owner(hub))]

    def _as(self, raw, hub) -> dict:
        """The hub-owned durable alias ``raw`` names (``alias@host``, or a
        bare alias this hub owns on one host)."""
        raw = str(raw or "").strip()
        if not raw:
            raise self.Err(400, "bad_request",
                           "`as` (or `from`): an alias this hub registered "
                           "with POST /v1/mail/aliases")
        alias, _, host = raw.partition("@")
        if host:
            row = self.store.owned(alias, host, self.owner(hub))
        else:
            mine = [r for r in self._owned_rows(hub) if r["alias"] == alias]
            row = mine[0] if len(mine) == 1 else None
        if row is None:
            raise self.Err(403, "not_your_alias",
                           f"{raw} is not a durable alias of this hub "
                           "(register it with POST /v1/mail/aliases)")
        return row

    @staticmethod
    def _box(row: dict) -> tuple:
        return (row["alias"], row["host"], row["session_id"])

    # ─── aliases ─────────────────────────────────────────────────────

    def _alias_json(self, row: dict) -> dict:
        return {"alias": _addr(row["alias"], row["host"]),
                "until": _ts(row.get("durable_until") or row.get("until")),
                "os": row.get("os") or "", "owner": row.get("owner")}

    def aliases(self, hub) -> dict:
        return {"aliases": [self._alias_json(r)
                            for r in self._owned_rows(hub)]}

    def register(self, body: dict, hub):
        raw = str(body.get("alias") or "").strip()
        alias, _, host = raw.partition("@")
        host = host or hub.host
        if not alias or not host:
            raise self.Err(400, "bad_request", "alias: `name` or "
                           "`name@host` (the hub has no host to default to)")
        until = None
        if body.get("ttl_days") not in (None, "", 0):
            try:
                days = float(body["ttl_days"])
            except (TypeError, ValueError):
                raise self.Err(400, "bad_request", "ttl_days must be a number")
            if not 0 < days <= MAX_TTL_DAYS:
                raise self.Err(400, "bad_request",
                               f"ttl_days: more than 0, at most {MAX_TTL_DAYS}")
            until = datetime.now(timezone.utc) + timedelta(days=days)
        os_label = body.get("os")
        out = self.store.register_durable(
            alias, host, owner=self.owner(hub), until=until,
            os_label=str(os_label) if os_label else None)
        log.info("netapi: hub %s registered %s@%s", hub.hub_id, alias, host)
        return (200 if out["renewed"] else 201), {
            "alias": f"{alias}@{host}", "until": _ts(out["until"]),
            "renewed": out["renewed"]}

    def remove(self, raw: str, hub) -> dict:
        row = self._as(raw, hub)
        done = self.store.release_durable(row["alias"], row["host"],
                                          owner=self.owner(hub))
        return {"removed": done, "alias": _addr(row["alias"], row["host"])}

    # ─── sessions ────────────────────────────────────────────────────

    def sessions(self, query: dict) -> dict:
        from claude_hooks.netapi.server import _q
        rows = self.store.sessions(alias=_q(query, "alias") or None,
                                   os_filter=_q(query, "os") or None)
        return {"sessions": [{
            "address": s.label(), "alias": s.alias, "host": s.host,
            "os": s.os, "last_seen": _ts(s.last_seen) or None,
            "durable": s.durable,
            "agent": s.owner.startswith("hub:")} for s in rows]}

    # ─── send ────────────────────────────────────────────────────────

    def send(self, body: dict, hub):
        row = self._as(body.get("from"), hub)
        to = str(body.get("to") or "").strip()
        subject = str(body.get("subject") or "")
        text = str(body.get("body") or "")
        if not to:
            raise self.Err(400, "bad_request", "to: an alias, alias@host "
                           "or alias* (GET /v1/mail/sessions lists them)")
        if len(subject) > MAX_SUBJECT or len(text) > MAX_BODY_CHARS:
            raise self.Err(413, "too_large", f"subject ≤ {MAX_SUBJECT}, "
                           f"body ≤ {MAX_BODY_CHARS} characters")
        cid = str(body.get("client_msg_id") or "").strip()[:200] or None
        try:
            priority = int(body.get("priority") or 0)
            expires = (None if body.get("expires_days") in (None, "")
                       else int(body["expires_days"]))
        except (TypeError, ValueError):
            raise self.Err(400, "bad_request",
                           "priority and expires_days are integers")
        res = self.store.send(
            to, subject, text, from_alias=row["alias"],
            from_session=row["session_id"], from_host=row["host"],
            priority=priority, expires_days=expires, client_msg_id=cid)
        dests = [_addr(a, h) for a, h in res["destinations"]]
        out = {"ids": res["ids"], "destinations": dests,
               "duplicate": bool(res.get("duplicate")),
               "skipped": [{"to": _addr(t[0], t[2]) or t[1], "id": mid}
                           for t, mid in res.get("skipped") or []],
               "woken": []}
        if not out["duplicate"]:
            out["woken"] = self._wake(res, row, subject)
        return (200 if out["duplicate"] else 201), out

    def _wake(self, res: dict, row: dict, subject: str) -> list[str]:
        local = [(a, h) for a, h in res["destinations"] if h == self.here]
        if not local:
            return []
        try:
            slots = self.store.slot_rows(local)
            ids = ", ".join(f"#{i}" for i in res["ids"])
            text = (f"Mail {ids} from {row['alias']}@{row['host']} "
                    f"(an agent on the Cerebriline hub): {subject}\n"
                    "Read it with mailbox-read; it is also announced at "
                    "your next turn.")
            return self.wake_fn(slots, text, here=self.here)
        except Exception:
            log.info("netapi: waking the recipients failed", exc_info=True)
            return []

    # ─── reading ─────────────────────────────────────────────────────

    @staticmethod
    def _msg(r: dict, body: bool = False) -> dict:
        d = {"id": r["id"], "from": _addr(r["from_alias"], r["from_host"]),
             "to": _addr(r.get("to_alias"), r.get("to_host"))
             or r.get("to_session"),
             "subject": r["subject"], "priority": r.get("priority") or 0,
             "sent_at": _ts(r["created_at"])}
        if "read_at" in r:
            d["read_at"] = _ts(r.get("read_at"))
            d["acked"] = bool(r.get("ack_body"))
        if "body_chars" in r:
            d["size"] = int(r.get("body_chars") or 0)
        if body:
            d["body"] = r["body"]
            d["ack_note"] = r.get("ack_body")
        return d

    def inbox(self, query: dict, hub) -> dict:
        from claude_hooks.netapi.server import _q
        row = self._as(_q(query, "as"), hub)
        try:
            since = parse_when(_q(query, "since") or None)
            pg = self.store.inbox_page(
                alias=row["alias"], session_id=row["session_id"],
                host=row["host"],
                include_read=_q(query, "include_read") in ("1", "true",
                                                           "yes"),
                since=since, query=_q(query, "query"),
                page=page_number(_q(query, "page") or 1),
                page_size=page_size(_q(query, "limit") or None))
        except FilterError as e:
            raise self.Err(400, "bad_request", str(e))
        return {"as": _addr(row["alias"], row["host"]),
                "messages": [self._msg(r) for r in pg.rows],
                "total": pg.total, "page": pg.page,
                "page_size": pg.page_size}

    def _ids(self, body: dict) -> list[int]:
        raw = _list(body.get("ids")) or _list(body.get("id"))
        try:
            ids = [int(i) for i in raw]
        except (TypeError, ValueError):
            raise self.Err(400, "bad_request", "ids: message ids (integers)")
        if not ids:
            raise self.Err(400, "bad_request", "ids: at least one message id")
        return ids[:200]

    def read(self, body: dict, hub) -> dict:
        row = self._as(body.get("as"), hub)
        rows = self.store.read(self._ids(body), reader_session=row[
            "session_id"], alias=row["alias"], host=row["host"])
        return {"messages": [self._msg(r, body=True) for r in rows]}

    def ack(self, body: dict, hub) -> dict:
        row = self._as(body.get("as"), hub)
        out = []
        for mid in self._ids(body):
            res = self.store.ack(mid, str(body.get("note") or ""),
                                 session_id=row["session_id"],
                                 alias=row["alias"], host=row["host"])
            out.append({"id": mid, "action": res["action"]})
        return {"acked": out}

    # ─── the hub's bridge ────────────────────────────────────────────

    def _boxes(self, query_or_body, hub) -> list[tuple]:
        names = _list(query_or_body.get("as"))
        if not names:
            return [self._box(r) for r in self._owned_rows(hub)]
        return [self._box(self._as(n, hub)) for n in names]

    def wait(self, query: dict, hub, max_wait_s: float) -> dict:
        from claude_hooks.netapi.server import _q
        try:
            timeout = float(_q(query, "timeout") or max_wait_s)
        except ValueError:
            timeout = max_wait_s
        timeout = max(0.0, min(max_wait_s, timeout))
        boxes = self._boxes(query, hub)
        end = time.monotonic() + timeout
        while True:
            rows = self.store.undelivered(boxes)
            if rows or time.monotonic() >= end:
                break
            time.sleep(min(self.wait_poll_s,
                           max(0.0, end - time.monotonic())))
        return {"messages": [self._msg(r) for r in rows],
                "event": "mail" if rows else "timeout",
                "aliases": [_addr(a, h) for a, h, _ in boxes]}

    def delivered(self, body: dict, hub) -> dict:
        boxes = self._boxes({"as": body.get("as")}, hub)
        ids = self._ids(body)
        res = self.store.mark_delivered(ids, boxes)
        if res["foreign"]:
            raise self.Err(403, "not_your_mail",
                           "not mail for this hub's aliases (or no such "
                           f"id): {res['foreign']}; nothing was marked",
                           extra={"foreign": res["foreign"]})
        return {"delivered": res["stamped"], "already": res["already"]}
