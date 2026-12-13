"""Mailbox persistence, over whichever backend the host already has.

Deliberately **not** its own connection. On pgvector the provider's
``psycopg`` handle is not thread-safe and is already ``RLock``-guarded,
and recall is fanned out in parallel by ``_parallel.py``; a second
unguarded consumer would race cursor state. So this borrows the
provider's connection and its lock, and every soft-failure path rolls
back — a leaked aborted transaction makes the *next* caller fail with
"transaction is aborted", which surfaces as a recall returning nothing,
i.e. a memory-loss bug that looks like an empty store.

The two dialects differ in three ways and no more: the parameter
placeholder, the returning-id idiom, and the fact that SQLite stores
times as ISO-8601 UTC text. Text timestamps sort correctly, which is
what lets one set of queries serve both.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional, Sequence

from claude_hooks.mailbox import schema
from claude_hooks.mailbox.addressing import (
    Address, AddressError, Session, parse_address, resolve,
)

log = logging.getLogger("claude_hooks.mailbox")

DEFAULT_EXPIRY_DAYS = 180
DEFAULT_REGISTRY_DAYS = 30

#: How long since ``last_seen`` a registration still counts as a live
#: session. ``touch()`` runs once per turn, so an *open but idle* session
#: goes untouched for as long as its user is away — which is why nothing
#: may be lost by falling outside this window: a stale row is ignored for
#: addressing, and :meth:`touch` re-creates one that has been evicted.
DEFAULT_LIVE_HOURS = 12

#: Grace before a stale registration is physically deleted. Deliberately
#: longer than the window above, so a row stops being *used* before it
#: stops being *readable* — the ten dead rows behind the eleven-fold
#: delivery were the only evidence of what had happened.
DEFAULT_EVICT_HOURS = 24

#: How long an identical message from the same sender to the same
#: destination blocks a repeat.
#:
#: The duplication that prompted this was not a sender sending twice: one
#: ``send()`` in a process still running the pre-fan-out-fix code wrote
#: one row per *registration*, five of them, and the recipient read the
#: same text five times. The code had been fixed two days earlier — the
#: MCP server holding the old ``send()`` had simply never restarted, and
#: nothing about a long-lived child process makes it obvious that it is
#: serving code the repository no longer contains.
#:
#: Which is the argument for checking at the destination rather than
#: trusting the writer: a guard that only holds while every process is
#: current is a guard that holds until it matters. Ten minutes covers a
#: retry, a double tool call, and a sender that repeats itself after an
#: answer it did not see — and it is short enough that a deliberate
#: re-send of the same text is only delayed, never prevented.
DEFAULT_DEDUP_WINDOW_SECONDS = 600

#: A durable alias's name and host: what an alias is everywhere else.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")

#: The registry fields that belong to an ``(alias, host)`` slot rather
#: than to the session holding it, so every path that replaces the row
#: hands them to the new one.
DURABLE_FIELDS = ("durable", "owner", "durable_until")


def durable_session_id(alias: str, host: str) -> str:
    """The registry key of a durable alias with no session behind it —
    ``cloud-<alias>`` for ``<alias>@cloud``, the key the file relay
    already uses, so both reach one mailbox."""
    return f"{host}-{alias}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def host_name() -> str:
    return (os.environ.get("CLAUDE_HOOKS_HOST")
            or socket.gethostname().split(".")[0].lower())


def os_name() -> str:
    return {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")


def _chunks(items: Sequence, size: int):
    for i in range(0, len(items), size):
        yield list(items[i:i + size])


@contextmanager
def _cursor(conn):
    """A cursor that closes, on either driver.

    psycopg cursors are context managers; ``sqlite3`` cursors are not —
    ``with conn.cursor()`` raises ``TypeError`` there. Wrapping keeps
    every query in this module written once for both.
    """
    cur = conn.cursor()
    try:
        yield cur
    finally:
        try:
            cur.close()
        except Exception:      # pragma: no cover — driver-dependent
            pass


class MailboxError(RuntimeError):
    pass


class MailboxStore:
    """Mailbox operations against a borrowed connection.

    ``connect`` returns a live DB-API connection and is called on every
    operation, so the provider's own dead-handle detection and reconnect
    logic applies here too. That matters: a Postgres restart used to
    brick long-lived processes permanently, and a mailbox that answered
    "no messages" through an outage would be the same bug with a new
    face.
    """

    def __init__(self, connect, lock, *, dialect: str = "postgres",
                 expiry_days: int = DEFAULT_EXPIRY_DAYS,
                 dedup_window_seconds: int = DEFAULT_DEDUP_WINDOW_SECONDS):
        self._connect = connect
        self._lock = lock
        self.dialect = dialect
        self._expiry_days = expiry_days
        self._dedup_window = dedup_window_seconds
        self._ready = False

    # ─── plumbing ────────────────────────────────────────────────────

    @property
    def _ph(self) -> str:
        return "%s" if self.dialect == "postgres" else "?"

    def _q(self, sql: str) -> str:
        """Rewrite the portable ``?`` placeholder for the dialect."""
        return sql.replace("?", "%s") if self.dialect == "postgres" else sql

    def _now(self):
        """Postgres takes datetimes; SQLite takes ISO text."""
        now = utcnow()
        return now if self.dialect == "postgres" else iso(now)

    def _at(self, dt: datetime):
        return dt if self.dialect == "postgres" else iso(dt)

    def ensure_schema(self) -> None:
        if self._ready:
            return
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    for stmt in schema.statements(self.dialect):
                        cur.execute(stmt)
                    for table in ("session_registry", "session_messages"):
                        for col, coltype in schema.missing_columns(
                                cur, self.dialect, table):
                            try:
                                cur.execute(schema.add_column(
                                    col, coltype, self.dialect, table))
                            except Exception:
                                # SQLite has no IF NOT EXISTS here: a
                                # concurrent process added it first.
                                if self.dialect != "sqlite":
                                    raise
                conn.commit()
                self._ready = True
            except Exception:
                self._rollback(conn)
                raise

    @staticmethod
    def _rollback(conn) -> None:
        try:
            conn.rollback()
        except Exception:      # pragma: no cover — already broken
            log.debug("mailbox rollback failed", exc_info=True)

    def _rows(self, cur, columns: Sequence[str]) -> list[dict]:
        return [dict(zip(columns, row)) for row in cur.fetchall()]

    # ─── registry ────────────────────────────────────────────────────

    def _claim_alias_host(self, cur, alias: str, host: str,
                          session_id: str) -> int:
        """Make ``(alias, host)`` this session's, evicting any other.

        A restarted or upgraded client comes back with a new
        ``session_id``, and ``session_id`` is the primary key — so the
        old row survived and the alias accumulated one registration per
        restart. ``xollama@solidpc`` had five.

        Evicting is right because ``(alias, host)`` is the unit the rest
        of the mailbox already addresses: ``send()`` collapses recipients
        to distinct ``(alias, host)`` pairs, so a second row was never a
        second addressee — only a second *claim* about who is alive
        there, and the older claim is the false one.

        The consequence to know about: two genuinely concurrent sessions
        in the same cwd on the same host now take turns owning the row,
        each reclaiming it on its next action. Their mail is unaffected —
        an inbox is read by alias, not by registration — but
        ``mailbox-sessions`` shows one of them, and a message addressed
        to the evicted ``session_id`` has nowhere to resolve.
        """
        cur.execute(self._q(
            "DELETE FROM session_registry "
            "WHERE alias = ? AND host = ? AND session_id <> ?"),
            (alias, host, session_id))
        return cur.rowcount or 0

    def _slot_meta(self, cur, alias: str, host: str) -> Optional[dict]:
        """The durable fields of ``(alias, host)``, or None when the slot
        is not durable. Read before a path deletes the row, so the row
        that replaces it stays durable (ch-18): durability belongs to the
        address, not to whichever session last held it."""
        cur.execute(self._q(
            "SELECT durable, owner, durable_until FROM session_registry "
            "WHERE alias = ? AND host = ? AND durable = 1"), (alias, host))
        row = cur.fetchone()
        return dict(zip(DURABLE_FIELDS, row)) if row else None

    def _apply_meta(self, cur, session_id: str,
                    meta: Optional[dict]) -> None:
        if meta:
            cur.execute(self._q(
                "UPDATE session_registry SET durable = 1, owner = ?, "
                "durable_until = ? WHERE session_id = ?"),
                (meta["owner"], meta["durable_until"], session_id))

    def register(self, session_id: str, alias: str, *, cwd: str = "",
                 host: Optional[str] = None,
                 client: Optional[tuple] = None) -> list[Session]:
        """Record this session and return the *other* live sessions that
        share its alias.

        Returning the collisions is what lets ``SessionStart`` say so
        once, in the only place a sender can later be surprised by it.
        """
        self.ensure_schema()
        h = host or host_name()
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    meta = self._slot_meta(cur, alias, h)
                    cur.execute(self._q(
                        "DELETE FROM session_registry WHERE session_id = ?"),
                        (session_id,))
                    evicted = self._claim_alias_host(cur, alias, h,
                                                     session_id)
                    self._insert_row(cur, session_id, alias, h, cwd, now,
                                     client)
                    self._apply_meta(cur, session_id, meta)
                    # Same-host duplicates are gone by construction now,
                    # so this only ever returns *other hosts* — which is
                    # the collision actually worth warning about, since
                    # ``xollama@solidpc`` and ``xollama@pandorum`` really
                    # are two different correspondents.
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
                        " FROM session_registry WHERE alias = ? "
                        "AND session_id <> ?"), (alias, session_id))
                    others = self._rows(cur, schema.SESSION_COLUMNS)
                if evicted:
                    log.info("mailbox: %s@%s reclaimed from %d stale "
                             "registration(s)", alias, h, evicted)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return [_as_session(r) for r in others]

    def _insert_row(self, cur, session_id: str, alias: str, host: str,
                    cwd: str, now, client: Optional[tuple],
                    os_label: Optional[str] = None) -> None:
        pid, started = client or (None, None)
        cur.execute(self._q(
            "INSERT INTO session_registry "
            "(session_id, alias, host, os, cwd, started_at, last_seen, "
            " client_pid, client_started) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"),
            (session_id, alias, host,
             os_name() if os_label is None else os_label, cwd, now, now,
             pid, started))

    def _row(self, cur, where: str, params: Sequence) -> Optional[dict]:
        cur.execute(self._q(
            "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
            " FROM session_registry WHERE " + where), tuple(params))
        rows = self._rows(cur, schema.SESSION_COLUMNS)
        return rows[0] if rows else None

    def registration(self, session_id: str) -> Optional[dict]:
        """This session id's registry row, or None."""
        if not session_id:
            return None
        return self._read(lambda cur: self._row(
            cur, "session_id = ?", (session_id,)))

    def registration_for_client(self, client: Optional[tuple],
                                host: Optional[str] = None
                                ) -> Optional[dict]:
        """The newest row written by this Claude Code process.

        What the MCP server needs after ``/clear``: Claude Code starts a
        new session id but keeps the MCP child, whose environment still
        names the old one. The process is the same, so its newest row is
        the current session.
        """
        if not client:
            return None
        from claude_hooks.mailbox.identity import same_process
        pid, started = client
        h = host or host_name()

        def q(cur):
            cur.execute(self._q(
                "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
                " FROM session_registry WHERE host = ? AND client_pid = ? "
                "ORDER BY started_at DESC"), (h, pid))
            for r in self._rows(cur, schema.SESSION_COLUMNS):
                if same_process(r["client_pid"], r["client_started"],
                                pid, started):
                    return r
            return None
        return self._read(q)

    def _read(self, fn):
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    out = fn(cur)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return out

    #: How far the numbered suffix goes before giving up on a name.
    MAX_SUFFIX = 99

    def claim(self, session_id: str, wanted: str, *,
              host: Optional[str] = None, cwd: str = "",
              client: Optional[tuple] = None,
              is_alive=None) -> dict:
        """Register ``session_id`` under ``wanted``, or the first free
        ``wanted-2``, ``wanted-3``, … on this host.

        ``(alias, host)`` holds one row, and :meth:`register` simply
        takes it — right for a restarted client, whose old row is a dead
        claim, and wrong for a second session running in the same
        directory: the second one evicted the first and its badge counted
        the first one's mail. Here the slot is taken only from a holder
        that is gone (``is_alive`` says no), or that is this same Claude
        Code process (``/clear`` starts a new session id in the same
        process). A live holder keeps its name and this session gets the
        next number.

        When this session already held another alias (it was renamed),
        unread mail sent to the old alias *while this session held it*
        moves with it; older mail there was someone else's.

        Returns ``{"alias", "previous", "moved", "wanted"}``.
        """
        from claude_hooks.mailbox.identity import holder_alive, same_process
        self.ensure_schema()
        h = host or host_name()
        if is_alive is None:
            now_ts = utcnow().timestamp()

            def is_alive(row):
                return holder_alive(row, host=h, now_ts=now_ts)
        pid, started = client or (None, None)
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    mine = self._row(cur, "session_id = ?", (session_id,))
                    chosen = None
                    for n in range(1, self.MAX_SUFFIX + 1):
                        cand = wanted if n == 1 else f"{wanted}-{n}"
                        holder = self._row(cur, "alias = ? AND host = ?",
                                           (cand, h))
                        if (holder is None
                                or holder["session_id"] == session_id
                                # A durable slot nobody is running in is
                                # an address waiting for a session, not
                                # a session: the one starting here takes
                                # it and keeps it durable.
                                or (holder.get("durable")
                                    and not holder.get("client_pid"))
                                or same_process(holder["client_pid"],
                                                holder["client_started"],
                                                pid, started)
                                or not is_alive(holder)):
                            chosen = cand
                            break
                    if chosen is None:
                        raise MailboxError(
                            f"every alias from {wanted} to "
                            f"{wanted}-{self.MAX_SUFFIX} is held by a live "
                            f"session on {h}")
                    moved = 0
                    if mine is not None and mine["alias"] == chosen:
                        cur.execute(self._q(
                            "UPDATE session_registry SET last_seen = ?, "
                            "client_pid = COALESCE(?, client_pid), "
                            "client_started = COALESCE(?, client_started) "
                            "WHERE session_id = ?"),
                            (now, pid, started, session_id))
                    else:
                        meta = self._slot_meta(cur, chosen, h)
                        cur.execute(self._q(
                            "DELETE FROM session_registry "
                            "WHERE session_id = ?"), (session_id,))
                        evicted = self._claim_alias_host(cur, chosen, h,
                                                         session_id)
                        self._insert_row(cur, session_id, chosen, h,
                                         cwd or (mine or {}).get("cwd") or "",
                                         now, client)
                        self._apply_meta(cur, session_id, meta)
                        if mine is not None and mine["host"] == h:
                            cur.execute(self._q(
                                "UPDATE session_messages SET to_alias = ? "
                                "WHERE to_alias = ? AND read_at IS NULL "
                                "AND cancelled_at IS NULL "
                                "AND created_at >= ? "
                                "AND (to_host IS NULL OR to_host = ?)"),
                                (chosen, mine["alias"], mine["started_at"],
                                 h))
                            moved = cur.rowcount or 0
                        if evicted:
                            log.info("mailbox: %s@%s taken over from %d "
                                     "ended session(s)", chosen, h, evicted)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return {"alias": chosen, "wanted": wanted, "moved": moved,
                "previous": (mine or {}).get("alias")}

    def registered_alias(self, session_id: str) -> Optional[str]:
        """The alias this session registered under, if it has one.

        The default alias is the *current directory's* name, recomputed
        from the event on every call — so a session that changed
        directory changed its name, registered under the new one, and
        left the old registration behind. Two rows, one session, and
        everything addressed to the name it started with parks on an
        alias nobody is listening to.

        A session's identity is decided once, when it registers, and
        then remembered. Directory is a property of the session, not the
        key to it. The derived name is only a *default* for a session
        that has no registration yet, which also repairs the MCP-side
        binding, where there is no event to take a cwd from and the
        server process's own cwd was standing in for one.

        The cost of remembering is that renaming a live session — via
        ``.claude-hooks/mailbox.toml`` — takes effect at its next
        SessionStart rather than its next turn. That is the right way
        round: a rename that took effect mid-session would strand
        everything already addressed to the old name.
        """
        if not session_id:
            return None
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT alias FROM session_registry "
                        "WHERE session_id = ?"), (session_id,))
                    row = cur.fetchone()
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return row[0] if row else None

    def forget(self, session_id: str) -> bool:
        """Drop this session's registration. Called at SessionEnd.

        Without it a registration lived until the 30-day sweep, so every
        session that had *ever* run in a directory stayed listed under
        its alias. Ten short sessions in ten minutes left ten dead rows
        beside the live one, which is how ``xollama@solidpc`` came to
        have eleven registrations — visible in ``mailbox-sessions``, and
        counted as ten peers by the SessionStart collision warning.

        A session that ends and is later resumed re-registers at
        SessionStart, so forgetting here loses nothing. A session that
        dies without SessionEnd still falls to the sweep.
        """
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    # A durable slot outlives the session that held it:
                    # its process is forgotten, the address is kept.
                    cur.execute(self._q(
                        "UPDATE session_registry SET client_pid = NULL, "
                        "client_started = NULL "
                        "WHERE session_id = ? AND durable = 1"),
                        (session_id,))
                    kept = cur.rowcount or 0
                    cur.execute(self._q(
                        "DELETE FROM session_registry WHERE session_id = ? "
                        "AND (durable IS NULL OR durable <> 1)"),
                        (session_id,))
                    gone = (cur.rowcount or 0) + kept
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return gone > 0

    def touch(self, session_id: str, *, alias: Optional[str] = None,
              host: Optional[str] = None, cwd: str = "",
              client: Optional[tuple] = None) -> None:
        """Refresh ``last_seen``, re-registering if the row is gone.

        Called once per turn off the hook path. The re-registration is
        what makes eviction safe: a session open long enough to fall
        outside the live window is not dead, it is quiet, and its next
        turn must put it back rather than leave it unaddressable for the
        rest of its life. Without ``alias`` there is nothing to rebuild
        from, so the refresh is best-effort as before.
        """
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    pid, started = client or (None, None)
                    cur.execute(self._q(
                        "UPDATE session_registry SET last_seen = ?, "
                        "client_pid = COALESCE(?, client_pid), "
                        "client_started = COALESCE(?, client_started) "
                        "WHERE session_id = ?"),
                        (self._now(), pid, started, session_id))
                    missing = (cur.rowcount or 0) == 0
                    if missing and alias:
                        now = self._now()
                        h = host or host_name()
                        # Claim first. Re-inserting blind would violate
                        # the one-row-per-(alias, host) index the moment
                        # anything else holds the slot — and this path
                        # exists precisely for the case where something
                        # does: the row was evicted, by the sweep or by a
                        # newer session, while this one was quiet.
                        meta = self._slot_meta(cur, alias, h)
                        self._claim_alias_host(cur, alias, h, session_id)
                        self._insert_row(cur, session_id, alias, h, cwd,
                                         now, client)
                        self._apply_meta(cur, session_id, meta)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise

    def touch_alias(self, alias: str, host: Optional[str] = None) -> bool:
        """Refresh ``alias@host``'s row without knowing the session id.

        Claude Code does not export ``CLAUDE_SESSION_ID`` to an MCP
        child — verified on three live stdio servers, none of which had
        it — so on the tool path ``session_id`` is empty and
        :meth:`touch` has nothing to key on. That is the path where the
        mail actually happens: a session reading and sending for fifteen
        minutes inside one turn does all of it through the tools, and
        only the once-per-turn hook was moving ``last_seen``.

        Addressing the row by ``(alias, host)`` is exactly what the
        unique index makes safe. Before it, "this alias's registration"
        was a set of up to five rows and refreshing one of them was a
        guess; now it identifies one row or none.

        Returns False when there is no row, and deliberately does not
        create one: a session that cannot state its id cannot be
        registered, and inventing an id would put a row in the registry
        that nothing can ever clean up. ``SessionStart`` creates it.

        The imprecision to know about: the alias comes from the server
        process's own directory, so the shared ``--http`` server refreshes
        the alias of the directory *it* was started in, not of whoever
        called it. That is how those clients have always been identified
        — the derivation is older than this refresh — and it is only ever
        wrong about which session is alive, never about delivery.
        """
        if not alias:
            return False
        self.ensure_schema()
        h = host or host_name()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "UPDATE session_registry SET last_seen = ? "
                        "WHERE alias = ? AND host = ?"),
                        (self._now(), alias, h))
                    moved = (cur.rowcount or 0) > 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return moved

    def sessions(self, *, alias: Optional[str] = None,
                 os_filter: Optional[str] = None,
                 include_stale: bool = False,
                 live_hours: Optional[float] = None) -> list[Session]:
        """Live registrations, newest-seen first within an alias.

        Stale rows are excluded by default, because a registration is
        evidence that a session *was* running and addressing needs to
        know which ones still are. Until this filter existed, an alias
        accumulated a row per session that had ever run in its directory
        — `xollama@solidpc` reached eleven — and every one of them was
        treated as a live addressee.

        Pass ``include_stale=True`` to see everything, which is what an
        operator listing the registry wants; delivery never does.
        """
        self.ensure_schema()
        sql = ("SELECT " + ", ".join(schema.SESSION_COLUMNS) +
               " FROM session_registry")
        where, params = [], []
        if alias:
            where.append("alias = ?")
            params.append(alias)
        if os_filter:
            where.append("os = ?")
            params.append(os_filter)
        if not include_stale:
            hours = (DEFAULT_LIVE_HOURS if live_hours is None else live_hours)
            # A durable registration is live until its owner's expiry,
            # however quiet: it is an address, not a heartbeat.
            where.append("(last_seen >= ? OR (durable = 1 AND "
                         "(durable_until IS NULL OR durable_until > ?)))")
            params += [self._at(utcnow() - timedelta(hours=hours)),
                       self._now()]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY alias, host"
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(sql), tuple(params))
                    rows = self._rows(cur, schema.SESSION_COLUMNS)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return [_as_session(r) for r in rows]

    def sweep_registry(self, *, days: int = DEFAULT_REGISTRY_DAYS) -> int:
        """Forget sessions nobody has seen for ``days``.

        Messages already addressed to them are untouched and keep their
        own expiry, so forgetting a session never loses its mail.
        """
        self.ensure_schema()
        cutoff = self._at(utcnow() - timedelta(days=days))
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    n = self._delete_quiet(cur, cutoff)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return n

    def _delete_quiet(self, cur, cutoff) -> int:
        """Delete rows quiet since ``cutoff``, never a durable one whose
        owner's expiry has not passed. A passed expiry first makes the
        row ordinary again, so the quiet rule then applies to it."""
        cur.execute(self._q(
            "UPDATE session_registry SET durable = NULL, owner = NULL, "
            "durable_until = NULL WHERE durable = 1 "
            "AND durable_until IS NOT NULL AND durable_until <= ?"),
            (self._now(),))
        cur.execute(self._q(
            "DELETE FROM session_registry WHERE last_seen < ? "
            "AND (durable IS NULL OR durable <> 1)"), (cutoff,))
        return cur.rowcount or 0

    def evict_stale(self, *, hours: float = DEFAULT_EVICT_HOURS) -> int:
        """Physically remove registrations nobody has touched in ``hours``.

        The counterpart of :meth:`sweep_registry`, which keeps a 30-day
        horizon for the archive pass. Thirty days is the wrong scale for
        *addressing*: ten sessions that ran and ended inside ten minutes
        left ten rows that a send then fanned out over, and they would
        have sat there for a month.

        Nothing is lost. Messages already addressed to a forgotten
        session keep their own expiry, an alias's mail is addressed to
        the alias rather than to a row, and a session still running
        re-creates its registration on the next :meth:`touch`.
        """
        self.ensure_schema()
        cutoff = self._at(utcnow() - timedelta(hours=hours))
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    n = self._delete_quiet(cur, cutoff)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        if n:
            log.info("mailbox: evicted %d stale registration(s)", n)
        return n

    # ─── durable aliases (ch-18) ─────────────────────────────────────

    def _live_holder(self, row: dict, now) -> bool:
        """Is a non-durable registry row a session still running? Its
        process when it is on this host and recorded, else seen within
        the live window — a cloud or other-host row has no process here
        to look at."""
        from claude_hooks.mailbox.identity import process_alive
        pid, started = row.get("client_pid"), row.get("client_started")
        if row.get("host") == host_name() and pid and started is not None:
            return process_alive(pid, started)
        seen = row.get("last_seen")
        if isinstance(seen, str):
            try:
                seen = datetime.fromisoformat(seen.replace("Z", "+00:00"))
            except ValueError:
                return False
        if seen is None:
            return False
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=timezone.utc)
        return now - seen < timedelta(hours=DEFAULT_LIVE_HOURS)

    def register_durable(self, alias: str, host: str, *, owner: str,
                         until: Optional[datetime] = None, cwd: str = "",
                         force: bool = False,
                         os_label: Optional[str] = None) -> dict:
        """Make ``alias@host`` a lasting registration owned by ``owner``.

        Kept until :meth:`release_durable` or ``until``, however quiet —
        what a cloud thread linked to a machine needs, since it has no
        session of its own to stay alive with. Refused (``MailboxError``)
        when the slot is another owner's durable alias, when a live
        session holds it, or when a live session has the same alias on
        another host: a bare ``osync`` would then be ambiguous and every
        sender's mail to it refused. ``force`` (an operator) skips the
        first two, never the third. Registering it again renews it.

        ``os_label`` defaults to this machine's OS for an alias of this
        host and to "" for another host's, which this machine cannot see.

        Returns ``{"alias", "host", "session_id", "owner", "until",
        "renewed"}``.
        """
        alias, host, owner = (alias or "").strip(), (host or "").strip(), \
            (owner or "").strip()
        if not _NAME_RE.match(alias):
            raise MailboxError(f"{alias!r} is not an alias: letters, digits, "
                               "'.', '_' and '-', starting with a letter or "
                               "digit.")
        if not _NAME_RE.match(host):
            raise MailboxError(f"{host!r} is not a host name.")
        if not owner:
            raise MailboxError("a durable alias needs an owner (alias@host).")
        self.ensure_schema()
        sid = durable_session_id(alias, host)
        now_dt = utcnow()
        if until is not None and until <= now_dt:
            raise MailboxError("the expiry is already past.")
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
                        " FROM session_registry WHERE alias = ?"), (alias,))
                    rows = self._rows(cur, schema.SESSION_COLUMNS)
                    slot = next((r for r in rows if r["host"] == host), None)
                    for r in rows:
                        if r["host"] == host:
                            continue
                        if r.get("durable") or self._live_holder(r, now_dt):
                            raise MailboxError(
                                f"`{alias}` is registered at "
                                f"{alias}@{r['host']}: a second "
                                f"`{alias}` at {host} would make a bare "
                                f"`{alias}` ambiguous, and mail to it "
                                "refused. Pick another alias.")
                    if slot is not None and not force:
                        if slot.get("durable") and slot.get("owner") != owner:
                            raise MailboxError(
                                f"{alias}@{host} is a durable alias of "
                                f"{slot.get('owner') or 'another owner'}; "
                                "only its owner can renew or remove it.")
                        if (not slot.get("durable")
                                and slot["session_id"] != sid
                                and self._live_holder(slot, now_dt)):
                            raise MailboxError(
                                f"{alias}@{host} is held by a live session "
                                f"({slot['session_id']}); it keeps its "
                                "name. Pick another alias.")
                    renewed = bool(slot and slot.get("durable"))
                    until_v = self._at(until) if until is not None else None
                    if slot is not None:
                        # The holder keeps its row (and, on a session's
                        # row, its process); the slot becomes durable.
                        cur.execute(self._q(
                            "UPDATE session_registry SET durable = 1, "
                            "owner = ?, durable_until = ?, last_seen = ?, "
                            "os = COALESCE(?, os) WHERE session_id = ?"),
                            (owner, until_v, now, os_label,
                             slot["session_id"]))
                        sid = slot["session_id"]
                    else:
                        if os_label is None:
                            os_label = (os_name() if host == host_name()
                                        else "")
                        self._insert_row(cur, sid, alias, host, cwd, now,
                                         None, os_label)
                        self._apply_meta(cur, sid, {
                            "owner": owner, "durable_until": until_v})
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return {"alias": alias, "host": host, "session_id": sid,
                "owner": owner, "until": until, "renewed": renewed}

    def release_durable(self, alias: str, host: str, *, owner: str,
                        force: bool = False) -> bool:
        """End ``alias@host``'s durability. Its row goes unless a running
        session holds it, which keeps it as an ordinary registration. Mail
        already addressed to it stays. ``False`` when it was not durable;
        ``MailboxError`` when it is another owner's (unless ``force``)."""
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    slot = self._row(cur, "alias = ? AND host = ? "
                                     "AND durable = 1", (alias, host))
                    if slot is None:
                        conn.commit()
                        return False
                    if slot.get("owner") != owner and not force:
                        raise MailboxError(
                            f"{alias}@{host} is a durable alias of "
                            f"{slot.get('owner') or 'another owner'}; only "
                            "its owner can remove it.")
                    if slot.get("client_pid"):
                        cur.execute(self._q(
                            "UPDATE session_registry SET durable = NULL, "
                            "owner = NULL, durable_until = NULL "
                            "WHERE session_id = ?"), (slot["session_id"],))
                    else:
                        cur.execute(self._q(
                            "DELETE FROM session_registry "
                            "WHERE session_id = ?"), (slot["session_id"],))
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return True

    def slot_rows(self, pairs: Sequence[tuple]) -> list[dict]:
        """The registry rows of the given ``(alias, host)`` slots, with the
        Claude Code process behind each (``client_pid`` /
        ``client_started``) — what a server on that host needs to wake
        the session."""
        pairs = [(a, h) for a, h in pairs if a and h]
        if not pairs:
            return []
        where = " OR ".join("(alias = ? AND host = ?)" for _ in pairs)
        params = tuple(x for p in pairs for x in p)
        return self._read(lambda cur: (cur.execute(self._q(
            "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
            " FROM session_registry WHERE " + where), params),
            self._rows(cur, schema.SESSION_COLUMNS))[1])

    def durable_rows(self, *, owner: Optional[str] = None) -> list[dict]:
        """Durable registrations, optionally only ``owner``'s."""
        where, params = "durable = 1", []
        if owner:
            where += " AND owner = ?"
            params.append(owner)
        return self._read(lambda cur: (cur.execute(self._q(
            "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
            " FROM session_registry WHERE " + where +
            " ORDER BY host, alias"), tuple(params)),
            self._rows(cur, schema.SESSION_COLUMNS))[1])

    def owned(self, alias: str, host: str, owner: str) -> Optional[dict]:
        """``alias@host``'s row when it is a durable alias of ``owner``
        whose expiry has not passed, else None."""
        if not (alias and host and owner):
            return None
        row = self._read(lambda cur: self._row(
            cur, "alias = ? AND host = ? AND durable = 1 AND owner = ?",
            (alias, host, owner)))
        if row is None:
            return None
        until = row.get("durable_until")
        if isinstance(until, str):
            until = datetime.fromisoformat(until.replace("Z", "+00:00"))
        if until is not None:
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until <= utcnow():
                return None
        return row

    def dedupe_messages(self) -> dict:
        """Collapse the duplicate rows the old fan-out left behind.

        A repair, not a routine: ``send()`` can no longer produce these.
        It exists because the rows it removes are already in every
        mailbox that ran the old code — 30 of 65 on solidpc, three sends
        of eleven copies each — and an upgrade that fixes the cause
        without clearing the effect leaves the recipient re-reading the
        same message eleven times.

        Two rows are the same message when the sender, destination,
        subject, body **and** ``created_at`` all match. The timestamp
        carries microseconds on both dialects, so two deliberate sends of
        identical text cannot collide; only rows written by one
        ``INSERT`` loop can.

        Which copy survives is the whole difficulty. Read state lives on
        the row, and the copies do not share it: on solidpc one set had
        one read copy in eleven, so keeping the lowest id had a ~91%
        chance of resurfacing a message the recipient had already read.
        A read copy wins, then an acked one, then the original.

        A ``broadcast_group`` is cleared only when the group is left with
        a single row. A genuine broadcast fans out across *hosts*, whose
        rows differ in ``to_host`` and so are never duplicates of each
        other — but a broadcast sent while the fan-out bug was live has
        both kinds of multiplicity at once, and only the second is
        spurious.
        """
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT id, created_at, from_alias, to_alias, "
                        "to_host, subject, body, read_at, ack_body, "
                        "broadcast_group FROM session_messages ORDER BY id"))
                    rows = cur.fetchall()

                groups: dict = {}
                for r in rows:
                    key = (str(r[1]), r[2], r[3], r[4], r[5], r[6])
                    groups.setdefault(key, []).append(r)

                doomed: list = []
                touched_groups: set = set()
                for members in groups.values():
                    if len(members) < 2:
                        continue
                    # read first, then acked, then the original row
                    members = sorted(
                        members,
                        key=lambda m: (m[7] is None, m[8] is None, m[0]))
                    for m in members[1:]:
                        doomed.append(m[0])
                        if m[9]:
                            touched_groups.add(m[9])
                    if members[0][9]:
                        touched_groups.add(members[0][9])

                if not doomed:
                    return {"removed": 0, "kept": 0, "groups_cleared": 0}

                with _cursor(conn) as cur:
                    for chunk in _chunks(doomed, 500):
                        # Portable ``?`` — ``_q`` rewrites it per dialect.
                        ph = ", ".join(["?"] * len(chunk))
                        cur.execute(self._q(
                            f"DELETE FROM session_messages "
                            f"WHERE id IN ({ph})"), tuple(chunk))
                    cleared = 0
                    for grp in sorted(touched_groups):
                        cur.execute(self._q(
                            "SELECT id FROM session_messages "
                            "WHERE broadcast_group = ?"), (grp,))
                        left = [row[0] for row in cur.fetchall()]
                        if len(left) == 1:
                            # One destination is not a broadcast; the
                            # group id was an artefact of counting
                            # registrations rather than mailboxes.
                            cur.execute(self._q(
                                "UPDATE session_messages "
                                "SET broadcast_group = NULL WHERE id = ?"),
                                (left[0],))
                            cleared += 1
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        log.info("mailbox: removed %d duplicate row(s), cleared %d "
                 "broadcast group(s)", len(doomed), cleared)
        return {"removed": len(doomed),
                "kept": sum(1 for m in groups.values() if len(m) > 1),
                "groups_cleared": cleared}

    # ─── sending ─────────────────────────────────────────────────────

    def send(self, to: str, subject: str, body: str, *,
             from_alias: str, from_session: Optional[str] = None,
             from_host: Optional[str] = None,
             priority: int = 0,
             expires_days: Optional[int] = None,
             client_msg_id: Optional[str] = None) -> dict:
        """Resolve, then insert one row per recipient.

        Resolution happens *before* anything is written, so an ambiguous
        address leaves no partial delivery behind.

        ``client_msg_id`` is the sender's own id for this send (the
        network API's hubs keep an outbox and resend after a lost reply):
        when ``from_alias@from_host`` already sent one with that id, the
        first send's result comes back with ``duplicate: True`` and
        nothing is written.
        """
        if client_msg_id:
            first = self.sent_with_client_id(
                from_alias, from_host or host_name(), client_msg_id)
            if first:
                return {"ids": [r["id"] for r in first], "address": None,
                        "recipients": [],
                        "destinations": [(r["to_alias"], r["to_host"])
                                         for r in first],
                        "broadcast_group": first[0]["broadcast_group"],
                        "skipped": [], "duplicate": True}
        if not subject or not subject.strip():
            raise MailboxError("subject is required — it is the whole of "
                               "what the recipient sees before reading.")
        if not body or not body.strip():
            raise MailboxError("body is required.")
        address = parse_address(to)
        recipients = resolve(address, self.sessions())

        # One row per DESTINATION, never per registration.
        #
        # The row that gets written carries ``to_alias`` and ``to_host``
        # and nothing that distinguishes one session from another, so N
        # registrations of one alias on one host produced N rows that
        # were byte-identical apart from their id — and ``inbox()``
        # reads by alias, so the recipient saw the same message N times.
        # Observed live: ``xollama@solidpc`` had 11 registrations (one
        # live session plus ten from sessions that had ended minutes
        # apart), and a single send was delivered eleven times.
        #
        # A registration is not an addressee. The mailbox belongs to the
        # alias — which is also why parking mail on an alias nobody has
        # registered works at all — so the destination set is the
        # distinct ``(alias, host)`` pairs, and a broadcast is a message
        # reaching more than one of *those*, not more than one process.
        destinations: list[tuple[str, Optional[str]]] = []
        for r in recipients:
            key = (r.alias, r.host)
            if key not in destinations:
                destinations.append(key)

        group = str(uuid.uuid4()) if len(destinations) > 1 else None
        expires = self._at(utcnow() + timedelta(
            days=expires_days if expires_days is not None
            else self._expiry_days))
        now = self._now()
        # The sender's host is part of its identity (``alias@host``), and
        # every outbox query matches on it. Defaulting to this process's
        # host was right while every sender ran on the machine it sent
        # from; the cloud relay sends for ``alias@cloud`` from solidpc.
        host = from_host or host_name()

        # (target, row) pairs, so a target that already holds this exact
        # message can be dropped before anything is written.
        planned: list[tuple[tuple, tuple]] = []
        if address.is_session:
            planned.append((
                (None, address.session_id, None),
                (now, from_alias, from_session, host, None,
                 address.session_id, None, None, subject, body,
                 int(priority), expires)))
        elif destinations:
            for to_alias, to_host in destinations:
                planned.append((
                    (to_alias, None, to_host),
                    (now, from_alias, from_session, host, to_alias,
                     None, to_host, group, subject, body,
                     int(priority), expires)))
        else:
            # Nobody registered: park it on the alias. This is the point
            # of a mailbox — the session you have something for is
            # usually the one that is closed.
            planned.append((
                (address.alias, None, address.host),
                (now, from_alias, from_session, host, address.alias,
                 None, address.host, None, subject, body,
                 int(priority), expires)))

        already = self._recent_identical(
            from_alias=from_alias, from_host=host, subject=subject,
            body=body, targets=[t for t, _ in planned])
        fresh = [(t, r) for t, r in planned if t not in already]
        skipped = [(t, already[t]) for t, _ in planned if t in already]
        if not fresh:
            raise MailboxError(_duplicate_refusal(skipped))

        # A single surviving row is not a broadcast, by the same rule that
        # decided ``group`` in the first place.
        if group is not None and len(fresh) < 2:
            group = None
            fresh = [(t, r[:7] + (None,) + r[8:]) for t, r in fresh]
        rows = [r + (client_msg_id or None,) for _, r in fresh]

        sql = self._q(
            "INSERT INTO session_messages "
            "(created_at, from_alias, from_session, from_host, to_alias, "
            " to_session, to_host, broadcast_group, subject, body, "
            " priority, expires_at, client_msg_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
        ids: list[int] = []
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    for row in rows:
                        if self.dialect == "postgres":
                            cur.execute(sql + " RETURNING id", row)
                            ids.append(cur.fetchone()[0])
                        else:
                            cur.execute(sql, row)
                            ids.append(cur.lastrowid)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        # ``destinations`` keeps its shape — a list of ``(alias, host)`` —
        # and now lists the ones actually written. Reporting a skipped
        # destination here would make the confirmation a claim about a
        # mailbox that did not receive anything; that is what ``skipped``
        # is for.
        delivered = [(t[0], t[2]) for t, _ in fresh] if not address.is_session \
            else destinations
        return {"ids": ids, "address": address, "recipients": recipients,
                "destinations": delivered,
                "broadcast_group": group, "skipped": skipped,
                "duplicate": False}

    def sent_with_client_id(self, from_alias: str, from_host: str,
                            client_msg_id: str) -> list[dict]:
        """The rows one sender wrote under ``client_msg_id``, oldest first
        (a broadcast wrote several), cancelled ones included: a resend of
        a withdrawn message is still a resend."""
        self.ensure_schema()
        cols = ("id", "to_alias", "to_host", "broadcast_group")
        return self._read(lambda cur: (cur.execute(self._q(
            f"SELECT {', '.join(cols)} FROM session_messages "
            "WHERE from_alias = ? AND from_host = ? AND client_msg_id = ? "
            "ORDER BY id"), (from_alias, from_host, client_msg_id)),
            self._rows(cur, cols))[1])

    # ─── network API delivery (ch-34 M1) ─────────────────────────────

    #: What ``undelivered`` returns: never the body.
    DELIVERY_COLUMNS = ("id", "created_at", "from_alias", "from_host",
                        "to_alias", "to_session", "to_host", "subject",
                        "priority", "body_chars", "client_msg_id")

    def _to_any(self, mailboxes: Sequence[tuple]) -> tuple[str, list]:
        """A WHERE fragment matching mail for any ``(alias, host,
        session_id)``, as :meth:`_inbox_where` matches one."""
        parts, params = [], []
        for alias, host, sid in mailboxes:
            parts.append("(to_alias = ? AND (to_host IS NULL "
                         "OR to_host = ?))")
            params += [alias, host]
            if sid:
                parts.append("to_session = ?")
                params.append(sid)
        return "(" + " OR ".join(parts) + ")", params

    def undelivered(self, mailboxes: Sequence[tuple], *,
                    limit: int = 100) -> list[dict]:
        """Mail for the given mailboxes that no hub has taken yet
        (``delivered_at`` NULL) and nobody has read, oldest first — what
        ``/v1/mail/wait`` hands a hub until it confirms delivery."""
        if not mailboxes:
            return []
        self.ensure_schema()
        to, params = self._to_any(mailboxes)
        cols = self.DELIVERY_COLUMNS
        select = ", ".join("LENGTH(body)" if c == "body_chars" else c
                           for c in cols)
        sql = self._q(
            f"SELECT {select} FROM session_messages WHERE {to} "
            "AND cancelled_at IS NULL AND read_at IS NULL "
            "AND delivered_at IS NULL AND expires_at > ? "
            "ORDER BY id LIMIT ?")
        return self._read(lambda cur: (cur.execute(
            sql, tuple(params + [self._now(), int(limit)])),
            self._rows(cur, cols))[1])

    WAKE_COLUMNS = ("id", "created_at", "from_alias", "from_host",
                    "to_alias", "to_session", "to_host", "subject")

    def unwoken(self, *, ids: Optional[Sequence[int]] = None,
                since=None, before=None, limit: int = 200) -> list[dict]:
        """Live mail whose recipient has not been woken for it (``woken_at``
        NULL), unread, oldest first: ``ids`` (a send just written), or
        everything newer than ``since`` (the daemon's sweep)."""
        self.ensure_schema()
        where = ["woken_at IS NULL", "read_at IS NULL",
                 "cancelled_at IS NULL", "expires_at > ?"]
        params: list = [self._now()]
        if ids is not None:
            ids = [int(i) for i in ids]
            if not ids:
                return []
            where.append("id IN (" + ", ".join("?" for _ in ids) + ")")
            params += ids
        if since is not None:
            where.append("created_at > ?")
            params.append(self._at(since))
        if before is not None:
            where.append("created_at < ?")
            params.append(self._at(before))
        cols = self.WAKE_COLUMNS
        sql = self._q(f"SELECT {', '.join(cols)} FROM session_messages "
                      f"WHERE {' AND '.join(where)} ORDER BY id LIMIT ?")
        return self._read(lambda cur: (cur.execute(
            sql, tuple(params + [int(limit)])), self._rows(cur, cols))[1])

    def mark_woken(self, ids: Sequence[int]) -> int:
        """Stamp ``woken_at`` on ``ids`` still unstamped; returns how many."""
        ids = list(dict.fromkeys(int(i) for i in ids))
        if not ids:
            return 0
        self.ensure_schema()
        marks = ", ".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "UPDATE session_messages SET woken_at = ? "
                        f"WHERE id IN ({marks}) AND woken_at IS NULL"),
                        tuple([self._now()] + ids))
                    n = cur.rowcount or 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return int(n)

    def session_rows(self, session_ids: Sequence[str]) -> list[dict]:
        """The registry rows of the given session ids (mail addressed to
        a session rather than an alias)."""
        sids = [s for s in dict.fromkeys(session_ids) if s]
        if not sids:
            return []
        marks = ", ".join("?" for _ in sids)
        return self._read(lambda cur: (cur.execute(self._q(
            "SELECT " + ", ".join(schema.SESSION_COLUMNS) +
            f" FROM session_registry WHERE session_id IN ({marks})"),
            tuple(sids)), self._rows(cur, schema.SESSION_COLUMNS))[1])

    def mark_delivered(self, ids: Sequence[int],
                       mailboxes: Sequence[tuple]) -> dict:
        """Stamp ``delivered_at`` on ``ids`` when every one is mail for
        the given mailboxes. Returns ``{"stamped", "already", "foreign"}``:
        ``foreign`` (someone else's mail, or no such id) stamps nothing at
        all, so one hub can never hide another's mail; ``already`` is the
        caller's own mail confirmed before (a repeat is not an error)."""
        ids = list(dict.fromkeys(int(i) for i in ids))
        out = {"stamped": [], "already": [], "foreign": []}
        if not ids:
            return out
        if not mailboxes:
            out["foreign"] = ids
            return out
        self.ensure_schema()
        to, params = self._to_any(mailboxes)
        marks = ", ".join("?" for _ in ids)
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        f"SELECT id, delivered_at FROM session_messages "
                        f"WHERE id IN ({marks}) AND {to}"),
                        tuple(ids + params))
                    mine = {int(r[0]): r[1] for r in cur.fetchall()}
                    out["foreign"] = [i for i in ids if i not in mine]
                    out["already"] = [i for i in ids
                                      if mine.get(i) is not None]
                    hit = [i for i in ids if i in mine and mine[i] is None]
                    if hit and not out["foreign"]:
                        m = ", ".join("?" for _ in hit)
                        cur.execute(self._q(
                            "UPDATE session_messages SET delivered_at = ? "
                            f"WHERE id IN ({m}) AND delivered_at IS NULL"),
                            tuple([now] + hit))
                        out["stamped"] = hit
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return out

    def _recent_identical(self, *, from_alias: str, from_host: str,
                          subject: str, body: str,
                          targets: Sequence[tuple]) -> dict:
        """Map each target that already holds this exact message to its id.

        Two conditions count, and they answer different questions.

        *Still unread*, at any age: the recipient has not seen the first
        copy, so a second cannot tell them anything the first will not.
        This is the one that catches a duplicate whatever produced it —
        including a sender running code from before a fix, which is what
        actually happened here.

        *Sent within the window*, read or not: a retry, a double tool
        call, or a sender repeating itself because it never saw the
        confirmation. Bounded, so a deliberate re-send of the same text
        is delayed rather than forbidden.

        Cancelled messages do not count — withdrawing one is a statement
        that it should not have been sent — and neither do expired ones,
        which are only still present because the sweep has not run.

        The target comparison is done here rather than in SQL because
        ``to_host`` is NULL for a parked message, and NULL-safe equality
        is spelled ``IS NOT DISTINCT FROM`` in Postgres and ``IS`` in
        SQLite. The candidate set is one sender's messages with one
        subject inside the window, so matching the body in Python costs
        nothing and keeps one predicate meaning one thing in both
        dialects.

        Not atomic, deliberately. This runs in its own transaction and the
        insert in the next, so two senders sharing an alias could both
        look, both see nothing and both write. A unique index would close
        that, and was rejected: rows from the old fan-out share
        ``created_at`` exactly, so the constraint would abort the whole
        ``INSERT`` loop of a stale sender and deliver *nothing* rather
        than too much — trading a duplicate for an outage. The residue is
        one extra copy in a race, against five from the bug this guards,
        and :meth:`dedupe_messages` is the layer that mops up regardless.
        """
        if not targets:
            return {}
        cutoff = self._at(utcnow() - timedelta(seconds=self._dedup_window))
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT id, to_alias, to_session, to_host, body "
                        "FROM session_messages "
                        "WHERE from_alias = ? AND from_host = ? "
                        "AND subject = ? AND cancelled_at IS NULL "
                        "AND expires_at > ? "
                        "AND (read_at IS NULL OR created_at >= ?) "
                        "ORDER BY id"),
                        (from_alias, from_host, subject, now, cutoff))
                    candidates = cur.fetchall()
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise

        wanted = set(targets)
        found: dict = {}
        for mid, to_alias, to_session, to_host, cand_body in candidates:
            if cand_body != body:
                continue
            key = (to_alias, to_session, to_host)
            if key in wanted and key not in found:
                found[key] = mid          # earliest, by the ORDER BY
        return found

    # ─── reading ─────────────────────────────────────────────────────

    def _inbox_where(self, *, alias: str, session_id: Optional[str],
                     host: Optional[str], include_read: bool,
                     since: Optional[datetime], until: Optional[datetime],
                     query: str, sender: str) -> tuple[str, list]:
        """The WHERE clause every inbox read shares.

        A message addressed to ``alias@host`` is only for that host;
        one addressed to a bare alias is for whoever picks it up. Both
        are matched so a session sees its mail regardless of which form
        the sender used.
        """
        h = host or host_name()
        where = ("cancelled_at IS NULL AND ("
                 "(to_alias = ? AND (to_host IS NULL OR to_host = ?))")
        params: list[Any] = [alias, h]
        if session_id:
            where += " OR to_session = ?"
            params.append(session_id)
        where += ")"
        if not include_read:
            where += " AND read_at IS NULL"
        where += self._narrow(params, since=since, until=until, query=query,
                              party_col="from_alias", party=sender,
                              text_cols=("subject", "body", "from_alias"))
        return where, params

    def _narrow(self, params: list, *, since, until, query, party_col,
                party, text_cols) -> str:
        """Date, keyword and party filters, appended to ``params``.

        Keywords are ANDed, each matched case-insensitively against any
        of ``text_cols`` — portable ``LOWER() LIKE`` rather than
        Postgres' ``ILIKE``, so SQLite answers the same question.
        """
        from claude_hooks.mailbox.filters import like_pattern, split_terms
        sql = ""
        if since is not None:
            sql += " AND created_at > ?"
            params.append(self._at(since))
        if until is not None:
            sql += " AND created_at < ?"
            params.append(self._at(until))
        if party:
            sql += f" AND LOWER({party_col}) = ?"
            params.append(str(party).split("@", 1)[0].strip().lower())
        for term in split_terms(query):
            sql += " AND (" + " OR ".join(
                f"LOWER(COALESCE({c}, '')) LIKE ? ESCAPE '\\'"
                for c in text_cols) + ")"
            params.extend([like_pattern(term)] * len(text_cols))
        return sql

    def _select(self, where: str, params: Sequence, *, order: str,
                limit: Optional[int] = None, offset: int = 0) -> list[dict]:
        sql = ("SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
               " FROM session_messages WHERE " + where + " ORDER BY " + order)
        args = list(params)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += [int(limit), int(offset)]
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(sql), tuple(args))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return rows

    def _count(self, where: str, params: Sequence) -> int:
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT COUNT(*) FROM session_messages WHERE " + where),
                        tuple(params))
                    n = cur.fetchone()[0]
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return int(n or 0)

    @staticmethod
    def _inbox_order(order: Optional[str], include_read: bool) -> str:
        """Unread mail is a queue — most urgent, then oldest, first. A
        listing that includes read mail is history, newest first. ``id``
        breaks ties so pages never overlap or skip."""
        if order == "newest" or (not order and include_read):
            return "created_at DESC, id DESC"
        if order == "oldest":
            return "created_at ASC, id ASC"
        return "priority DESC, created_at ASC, id ASC"

    def inbox(self, *, alias: str, session_id: Optional[str] = None,
              host: Optional[str] = None, include_read: bool = False,
              since: Optional[datetime] = None,
              until: Optional[datetime] = None, query: str = "",
              sender: str = "") -> list[dict]:
        """Every message for this session that matches — unpaged. The
        tools and the hooks use :meth:`inbox_page`; this stays for
        callers that genuinely need the whole set."""
        self.ensure_schema()
        where, params = self._inbox_where(
            alias=alias, session_id=session_id, host=host,
            include_read=include_read, since=since, until=until,
            query=query, sender=sender)
        return self._select(where, params,
                            order=self._inbox_order(None, include_read))

    def inbox_page(self, *, alias: str, session_id: Optional[str] = None,
                   host: Optional[str] = None, include_read: bool = False,
                   since: Optional[datetime] = None,
                   until: Optional[datetime] = None, query: str = "",
                   sender: str = "", page: int = 1,
                   page_size: int = 20, order: Optional[str] = None):
        """One page of the inbox and the total it was cut from."""
        from claude_hooks.mailbox.filters import Page
        self.ensure_schema()
        where, params = self._inbox_where(
            alias=alias, session_id=session_id, host=host,
            include_read=include_read, since=since, until=until,
            query=query, sender=sender)
        total = self._count(where, params)
        page = max(1, int(page))
        rows = self._select(where, params,
                            order=self._inbox_order(order, include_read),
                            limit=page_size, offset=(page - 1) * page_size)
        return Page(rows=rows, total=total, page=page, page_size=page_size)

    def inbox_count(self, *, alias: str, session_id: Optional[str] = None,
                    host: Optional[str] = None,
                    since: Optional[datetime] = None) -> int:
        """Unread messages for this session, without fetching them — the
        status line asks this every refresh."""
        self.ensure_schema()
        where, params = self._inbox_where(
            alias=alias, session_id=session_id, host=host,
            include_read=False, since=since, until=None, query="", sender="")
        return self._count(where, params)

    def read(self, ids: Sequence[int], *, reader_session: str,
             alias: str, host: Optional[str] = None) -> list[dict]:
        """Return full bodies and stamp ``read_at``.

        Only stamps rows that were actually addressed to this reader, so
        reading someone else's id neither leaks it nor marks it read.
        """
        if not ids:
            return []
        self.ensure_schema()
        h = host or host_name()
        marks = ", ".join("?" for _ in ids)
        sql = self._q(
            "SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
            f" FROM session_messages WHERE id IN ({marks}) "
            "AND cancelled_at IS NULL AND ("
            "(to_alias = ? AND (to_host IS NULL OR to_host = ?)) "
            "OR to_session = ?)")
        params = list(ids) + [alias, h, reader_session]
        now = self._now()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(sql, tuple(params))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                    fresh = [r["id"] for r in rows if not r["read_at"]]
                    if fresh:
                        m = ", ".join("?" for _ in fresh)
                        cur.execute(self._q(
                            "UPDATE session_messages SET read_at = ?, "
                            f"read_by = ? WHERE id IN ({m})"),
                            tuple([now, reader_session] + fresh))
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        for r in rows:
            if not r["read_at"]:
                r["read_at"], r["read_by"] = now, reader_session
        return rows

    # ─── sender-side ─────────────────────────────────────────────────
    #
    # Every query here is scoped by ``from_alias`` **and** ``from_host``,
    # because the alias alone is not an identity. The default alias is
    # the project directory name, so two hosts checking out the same
    # repo are both ``claude-hooks`` — which the addressing layer
    # already knows, since that is exactly when it refuses a bare alias
    # and demands ``claude-hooks@solidpc``.
    #
    # Scoping on the alias alone gave one host authority over another's
    # mail. The expensive case was ``mark_receipts_seen``: pandorum
    # calling ``mailbox-sent`` marked solidpc's unseen receipts as seen,
    # so solidpc's announcement — the entire point of the receipt — never
    # fired, and nothing anywhere recorded that it had been swallowed.
    # ``edit`` and ``cancel`` were the same hole pointed at a message
    # body, with ``_own_message`` approving the rewrite.

    def _sent_where(self, *, from_alias: str, from_host: Optional[str],
                    since, until, query: str, to: str) -> tuple[str, list]:
        host = from_host if from_host is not None else host_name()
        params: list[Any] = [from_alias, host]
        where = "from_alias = ? AND from_host = ?" + self._narrow(
            params, since=since, until=until, query=query,
            party_col="to_alias", party=to,
            text_cols=("subject", "body", "to_alias"))
        return where, params

    def sent(self, *, from_alias: str, from_host: Optional[str] = None,
             limit: int = 50) -> list[dict]:
        self.ensure_schema()
        where, params = self._sent_where(from_alias=from_alias,
                                         from_host=from_host, since=None,
                                         until=None, query="", to="")
        # Unpaged callers keep the original order; only pages need the
        # ``id`` tie-break (broadcast copies share a timestamp).
        return self._select(where, params, order="created_at DESC",
                            limit=int(limit))

    def sent_page(self, *, from_alias: str, from_host: Optional[str] = None,
                  since: Optional[datetime] = None,
                  until: Optional[datetime] = None, query: str = "",
                  to: str = "", page: int = 1, page_size: int = 20,
                  order: Optional[str] = None):
        """One page of what this alias sent, newest first by default."""
        from claude_hooks.mailbox.filters import Page
        self.ensure_schema()
        where, params = self._sent_where(from_alias=from_alias,
                                         from_host=from_host, since=since,
                                         until=until, query=query, to=to)
        total = self._count(where, params)
        page = max(1, int(page))
        rows = self._select(
            where, params,
            order=("created_at ASC, id ASC" if order == "oldest"
                   else "created_at DESC, id DESC"),
            limit=page_size, offset=(page - 1) * page_size)
        return Page(rows=rows, total=total, page=page, page_size=page_size)

    def pending_receipts(self, *, from_alias: str,
                         from_host: Optional[str] = None) -> list[dict]:
        """Acks the sender has not seen yet — the announcement gate.

        A read with no ack is deliberately invisible: a bare "your
        message was read" is a notification about something that needs
        no action, which is why plain acknowledgement was dropped.
        """
        self.ensure_schema()
        host = from_host if from_host is not None else host_name()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
                        " FROM session_messages WHERE from_alias = ? "
                        "AND from_host = ? "
                        "AND ack_body IS NOT NULL AND receipt_read_at IS NULL "
                        "ORDER BY ack_at ASC"), (from_alias, host))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return rows

    def receipt_count(self, *, from_alias: str,
                      from_host: Optional[str] = None) -> int:
        """How many acks :meth:`pending_receipts` would return, without
        fetching them — the status line asks this every refresh. Same
        predicate, so the badge and the announcement cannot disagree."""
        self.ensure_schema()
        host = from_host if from_host is not None else host_name()
        return self._count(
            "from_alias = ? AND from_host = ? "
            "AND ack_body IS NOT NULL AND receipt_read_at IS NULL",
            [from_alias, host])

    def mark_receipts_seen(self, ids: Sequence[int], *,
                           from_alias: str,
                           from_host: Optional[str] = None) -> int:
        if not ids:
            return 0
        self.ensure_schema()
        host = from_host if from_host is not None else host_name()
        marks = ", ".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "UPDATE session_messages SET receipt_read_at = ? "
                        f"WHERE id IN ({marks}) AND from_alias = ? "
                        "AND from_host = ? "
                        "AND receipt_read_at IS NULL"),
                        tuple([self._now()] + list(ids)
                              + [from_alias, host]))
                    n = cur.rowcount or 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return n

    def edit(self, message_id: int, *, from_alias: str,
             from_host: Optional[str] = None,
             subject: Optional[str] = None, body: Optional[str] = None,
             priority: Optional[int] = None) -> dict:
        """Change an unread message you sent.

        Refused once read, and the refusal names the reader and the
        time — which is the failure this whole design exists to prevent,
        except now it is an error rather than a document changing
        silently under someone's reply.
        """
        host = from_host if from_host is not None else host_name()
        row = self._own_message(message_id, from_alias, host)
        self._require_editable(row, message_id, verb="edited")
        sets, params = [], []
        if subject is not None:
            sets.append("subject = ?")
            params.append(subject)
        if body is not None:
            sets.append("body = ?")
            params.append(body)
        if priority is not None:
            sets.append("priority = ?")
            params.append(int(priority))
        if not sets:
            raise MailboxError("nothing to change — pass subject, body "
                               "and/or priority.")
        sets.append("edited_at = ?")
        params.append(self._now())

        # A broadcast is one message; editing it means editing every
        # copy that has not been read, and saying how many were skipped.
        group = row["broadcast_group"]
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    if group:
                        cur.execute(self._q(
                            "UPDATE session_messages SET " + ", ".join(sets) +
                            " WHERE broadcast_group = ? AND from_alias = ? "
                            "AND from_host = ? "
                            "AND read_at IS NULL AND cancelled_at IS NULL"),
                            tuple(params + [group, from_alias, host]))
                    else:
                        cur.execute(self._q(
                            "UPDATE session_messages SET " + ", ".join(sets) +
                            " WHERE id = ? AND from_alias = ? "
                            "AND from_host = ? "
                            "AND read_at IS NULL AND cancelled_at IS NULL"),
                            tuple(params + [message_id, from_alias, host]))
                    n = cur.rowcount or 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return {"updated": n, "broadcast_group": group}

    def cancel(self, message_id: int, *, from_alias: str,
               from_host: Optional[str] = None) -> dict:
        host = from_host if from_host is not None else host_name()
        row = self._own_message(message_id, from_alias, host)
        self._require_editable(row, message_id, verb="withdrawn")
        group = row["broadcast_group"]
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    if group:
                        cur.execute(self._q(
                            "UPDATE session_messages SET cancelled_at = ? "
                            "WHERE broadcast_group = ? AND from_alias = ? "
                            "AND from_host = ? AND read_at IS NULL"),
                            (self._now(), group, from_alias, host))
                    else:
                        cur.execute(self._q(
                            "UPDATE session_messages SET cancelled_at = ? "
                            "WHERE id = ? AND from_alias = ? "
                            "AND from_host = ? AND read_at IS NULL"),
                            (self._now(), message_id, from_alias, host))
                    n = cur.rowcount or 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return {"cancelled": n, "broadcast_group": group}

    # ─── recipient-side ──────────────────────────────────────────────

    def message_state(self, message_id: int) -> Optional[dict]:
        """One message's delivery state, read-only, for a task's mail gate
        (ch-28): who sent it to whom, read / acked / cancelled, and
        ``reply_id`` — the first later message from its recipient back to
        its sender naming ``#<id>`` — or None when there is no such
        message."""
        cols = ("id", "created_at", "from_alias", "from_host", "to_alias",
                "to_host", "read_at", "ack_body", "ack_at", "cancelled_at")

        def fn(cur):
            cur.execute(self._q(f"SELECT {', '.join(cols)} FROM "
                                "session_messages WHERE id = ?"),
                        (int(message_id),))
            rows = self._rows(cur, cols)
            if not rows:
                return None
            row = rows[0]
            row["reply_id"] = None
            if row["to_alias"]:
                cur.execute(self._q(
                    "SELECT id FROM session_messages WHERE from_alias = ? "
                    "AND to_alias = ? AND id > ? AND cancelled_at IS NULL "
                    "AND (subject LIKE ? OR body LIKE ?) ORDER BY id LIMIT 1"),
                    (row["to_alias"], row["from_alias"], int(message_id),
                     f"%#{int(message_id)}%", f"%#{int(message_id)}%"))
                r = cur.fetchone()
                if r:
                    row["reply_id"] = int(r[0])
            return row
        return self._read(fn)

    def ack(self, message_id: int, note: str, *, session_id: str,
            alias: str, host: Optional[str] = None) -> dict:
        """Attach or replace the short note the sender will see.

        Not tied to the moment of reading: a session can read, start
        work, discover it is a day of work, and say so then. Frozen once
        the sender has seen it — same ownership rule as a message, in
        the other direction.
        """
        if not note or not note.strip():
            raise MailboxError("the ack note is the whole payload — "
                               "an empty one would announce nothing.")
        self.ensure_schema()
        h = host or host_name()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
                        " FROM session_messages WHERE id = ? AND ("
                        "(to_alias = ? AND (to_host IS NULL OR to_host = ?)) "
                        "OR to_session = ?)"),
                        (message_id, alias, h, session_id))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                    if not rows:
                        raise MailboxError(
                            f"Message {message_id} is not addressed to you, "
                            f"or does not exist.")
                    row = rows[0]
                    if not row["read_at"]:
                        raise MailboxError(
                            f"Message {message_id} has not been read yet. "
                            f"Read it first — an ack on an unread message "
                            f"would be a receipt for something nobody "
                            f"received.")
                    if row["receipt_read_at"]:
                        raise MailboxError(
                            f"The sender already read your note (at "
                            f"{row['receipt_read_at']}), so it is frozen. "
                            f"Send a new message with mailbox-send.")
                    now = self._now()
                    if row["ack_body"]:
                        cur.execute(self._q(
                            "UPDATE session_messages SET ack_body = ?, "
                            "ack_edited_at = ? WHERE id = ?"),
                            (note, now, message_id))
                        action = "replaced"
                    else:
                        cur.execute(self._q(
                            "UPDATE session_messages SET ack_body = ?, "
                            "ack_at = ? WHERE id = ?"),
                            (note, now, message_id))
                        action = "attached"
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return {"action": action, "id": message_id,
                "from_alias": row["from_alias"],
                "from_host": row["from_host"]}

    # ─── expiry ──────────────────────────────────────────────────────

    def expired(self, *, limit: int = 1000) -> list[dict]:
        self.ensure_schema()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
                        " FROM session_messages WHERE expires_at < ? "
                        "ORDER BY expires_at ASC LIMIT ?"),
                        (self._now(), int(limit)))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return rows

    def delete(self, ids: Sequence[int]) -> int:
        """Remove rows. Called *only* after the archive write returns —
        the same write-the-durable-copy-first ordering the distillation
        reaper uses, for the same reason."""
        if not ids:
            return 0
        self.ensure_schema()
        marks = ", ".join("?" for _ in ids)
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        f"DELETE FROM session_messages WHERE id IN ({marks})"),
                        tuple(ids))
                    n = cur.rowcount or 0
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return n

    # ─── internals ───────────────────────────────────────────────────

    def _require_editable(self, row: dict, message_id: int, *,
                          verb: str) -> None:
        """A message is the sender's until it is read.

        A **broadcast is one message**, so being read on one host does
        not freeze the copies nobody has opened — refusing there would
        mean a two-host broadcast becomes uncorrectable the moment the
        faster host looks at it, which is most of the time. Only when
        every copy has been read is there nothing left to change.
        """
        group = row["broadcast_group"]
        if group:
            if self._group_has_unread(group, row["from_alias"],
                                      row["from_host"]):
                return
            raise MailboxError(
                f"Every copy of broadcast {group} has been read, so it "
                f"can no longer be {verb} — send a correction with "
                f"mailbox-send instead.")
        if row["read_at"]:
            raise MailboxError(
                f"Message {message_id} was read by "
                f"{row['read_by'] or 'the recipient'} at {row['read_at']}. "
                f"It can no longer be {verb} — send a correction with "
                f"mailbox-send instead.")

    def _group_has_unread(self, group: str, from_alias: str,
                          from_host: Optional[str] = None) -> bool:
        host = from_host if from_host is not None else host_name()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT COUNT(*) FROM session_messages "
                        "WHERE broadcast_group = ? AND from_alias = ? "
                        "AND from_host = ? "
                        "AND read_at IS NULL AND cancelled_at IS NULL"),
                        (group, from_alias, host))
                    n = cur.fetchone()[0]
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        return bool(n)

    def _own_message(self, message_id: int, from_alias: str,
                     from_host: Optional[str] = None) -> dict:
        self.ensure_schema()
        host = from_host if from_host is not None else host_name()
        with self._lock:
            conn = self._connect()
            try:
                with _cursor(conn) as cur:
                    cur.execute(self._q(
                        "SELECT " + ", ".join(schema.MESSAGE_COLUMNS) +
                        " FROM session_messages WHERE id = ?"), (message_id,))
                    rows = self._rows(cur, schema.MESSAGE_COLUMNS)
                conn.commit()
            except Exception:
                self._rollback(conn)
                raise
        if not rows:
            raise MailboxError(f"No message with id {message_id}.")
        row = rows[0]
        if row["from_alias"] != from_alias:
            raise MailboxError(
                f"Message {message_id} was sent by {row['from_alias']!r}, "
                f"not you — one session cannot rewrite another's message.")
        if (row["from_host"] or "") != host:
            # Same alias, different host. Worth its own message: with the
            # default alias being the directory name, this is the *likely*
            # collision, and "sent by 'claude-hooks', not you" would be
            # baffling to a session that is also called claude-hooks.
            raise MailboxError(
                f"Message {message_id} was sent by "
                f"{row['from_alias']}@{row['from_host'] or '?'}, and you are "
                f"{from_alias}@{host} — the alias is shared but the session "
                f"is not. One host cannot rewrite another's message.")
        if row["cancelled_at"]:
            raise MailboxError(f"Message {message_id} was already withdrawn.")
        return row


def _describe_target(target: tuple) -> str:
    """``alias@host``, a session id, or a parked alias — as addressed."""
    to_alias, to_session, to_host = target
    if to_session:
        return to_session
    return f"{to_alias}@{to_host}" if to_host else str(to_alias)


def describe_skipped(skipped: Sequence[tuple]) -> str:
    """``xollama@solidpc (identical to #185)``, comma-joined."""
    return ", ".join(f"{_describe_target(t)} (identical to #{mid})"
                     for t, mid in skipped)


def _duplicate_refusal(skipped: Sequence[tuple]) -> str:
    """Why nothing was written, naming the message this repeats.

    Phrased so a *retrying* caller reads it correctly. The likeliest
    reason to see this is that the first attempt succeeded and its
    confirmation was lost, so "rejected" has to arrive together with
    "the message is already there" — otherwise the refusal reads as a
    failure and invites a third attempt.
    """
    one = len(skipped) == 1
    head = (f"Not sent. This is identical to #{skipped[0][1]}, already "
            f"sent to {_describe_target(skipped[0][0])}"
            if one else
            "Not sent. Every recipient already has this exact message: "
            + describe_skipped(skipped))
    return (f"{head}{'.' if one else ''} It is in their mailbox — nothing "
            f"more is needed. If this is a genuine follow-up rather than a "
            f"repeat, change the subject or body; to replace what you sent, "
            f"edit or withdraw "
            f"{'it' if one else 'the originals'} instead.")


def _as_session(row: dict) -> Session:
    return Session(session_id=row["session_id"], alias=row["alias"],
                   host=row["host"], os=row.get("os") or "",
                   cwd=row.get("cwd") or "",
                   last_seen=str(row.get("last_seen") or ""),
                   durable=bool(row.get("durable")),
                   owner=row.get("owner") or "")
