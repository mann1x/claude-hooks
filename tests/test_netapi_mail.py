"""claude-hooks-api mail routes (ch-34 M1, docs/PLAN-resource-api.md §4):
hub-owned durable aliases, send with client_msg_id, inbox / read / ack,
the wait + delivered bridge, and waking a session on the server's host."""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
import threading
import time

import pytest

from claude_hooks.mailbox import inbox_socket
from claude_hooks.mailbox.store import MailboxStore
from claude_hooks.netapi import certs
from claude_hooks.netapi.pairing import Pairing
from claude_hooks.netapi.server import Api, ApiServer
from claude_hooks.resources.store import ResourceStore
from tests.test_netapi import PASSWORD, Hub


class _Conn:
    def __init__(self, path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.RLock()

    def __call__(self):
        return self.conn


@pytest.fixture
def mailserved(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOOKS_HOST", "solidpc")
    certs.make(tmp_path)
    res = ResourceStore("sqlite", str(tmp_path / "res.db"), host="solidpc",
                        alive=lambda pid, st: True)
    db = _Conn(tmp_path / "mail.db")
    mail = MailboxStore(db, db.lock, dialect="sqlite")
    mail.ensure_schema()
    woke: list = []

    def wake(slots, text, *, here):
        woke.append(([s["alias"] for s in slots], text, here))
        return [f"{s['alias']}@{here}" for s in slots]

    pairing = Pairing(tmp_path / "pairing.json")
    pairing.set_password(PASSWORD)
    api = Api(res, pairing, cert_dir=tmp_path, max_wait_s=5,
              mail_store=mail, here="solidpc", mail_wait_poll_s=0.05,
              wake_fn=wake)
    srv = ApiServer(("127.0.0.1", 0), api)
    srv.serve_in_thread()
    base = f"https://localhost:{srv.server_address[1]}"
    yield api, base, mail, woke
    srv.shutdown()
    srv.server_close()
    res.close()
    db.conn.close()


def hub(base, hub_id="h1") -> Hub:
    h = Hub(base)
    status, out = h.pair(PASSWORD, hub_id=hub_id)
    assert status == 200, out
    return h


def agent(h, name="issues-triage"):
    status, out, _ = h.call("POST", "/v1/mail/aliases", {"alias": name})
    assert status in (200, 201), out
    return out["alias"]


class TestAliases:
    def test_an_agent_alias_defaults_to_the_hubs_host_and_renews(
            self, mailserved):
        _, base, mail, _ = mailserved
        h = hub(base)
        status, out, _ = h.call("POST", "/v1/mail/aliases",
                                {"alias": "issues-triage", "ttl_days": 30})
        assert status == 201 and out["alias"] == "issues-triage@pandorum"
        assert out["until"] and not out["renewed"]
        status, again, _ = h.call("POST", "/v1/mail/aliases",
                                  {"alias": "issues-triage@pandorum"})
        assert status == 200 and again["renewed"]
        row = mail.owned("issues-triage", "pandorum", "hub:h1")
        assert row is not None and row["durable"]
        _, listed, _ = h.call("GET", "/v1/mail/aliases")
        assert [a["alias"] for a in listed["aliases"]] == [
            "issues-triage@pandorum"]

    def test_another_hub_cannot_take_or_act_as_it(self, mailserved):
        _, base, _, _ = mailserved
        a, b = hub(base, "h1"), hub(base, "h2")
        agent(a)
        status, out, _ = b.call("POST", "/v1/mail/aliases",
                                {"alias": "issues-triage@pandorum"})
        assert status == 409 and out["error"]["code"] == "refused"
        status, out, _ = b.call("GET", "/v1/mail/inbox?as=issues-triage")
        assert status == 403 and out["error"]["code"] == "not_your_alias"
        status, out, _ = b.call("POST", "/v1/mail/messages", {
            "from": "issues-triage@pandorum", "to": "x", "subject": "s",
            "body": "b"})
        assert status == 403

    def test_a_live_sessions_alias_is_refused(self, mailserved):
        _, base, mail, _ = mailserved
        mail.register("S1", "claude-hooks", host="pandorum")
        status, out, _ = hub(base).call("POST", "/v1/mail/aliases",
                                        {"alias": "claude-hooks"})
        assert status == 409

    def test_remove(self, mailserved):
        _, base, mail, _ = mailserved
        h = hub(base)
        agent(h)
        status, out, _ = h.call("DELETE", "/v1/mail/aliases/issues-triage")
        assert status == 200 and out["removed"]
        assert mail.owned("issues-triage", "pandorum", "hub:h1") is None


class TestSend:
    def test_send_wakes_a_local_session_and_a_resend_is_not_a_second_mail(
            self, mailserved):
        _, base, mail, woke = mailserved
        mail.register("S1", "claude-hooks", host="solidpc")
        h = hub(base)
        agent(h)
        msg = {"from": "issues-triage", "to": "claude-hooks",
               "subject": "new issue #12", "body": "details",
               "client_msg_id": "out-1"}
        status, out, _ = h.call("POST", "/v1/mail/messages", msg)
        assert status == 201, out
        assert out["destinations"] == ["claude-hooks@solidpc"]
        assert out["woken"] == ["claude-hooks@solidpc"]
        assert woke and "new issue #12" in woke[0][1]
        assert "issues-triage@pandorum" in woke[0][1]
        status, again, _ = h.call("POST", "/v1/mail/messages", msg)
        assert status == 200 and again["duplicate"]
        assert again["ids"] == out["ids"] and len(woke) == 1
        rows = mail.inbox(alias="claude-hooks", host="solidpc")
        assert len(rows) == 1 and rows[0]["from_host"] == "pandorum"

    def test_mail_to_another_host_wakes_nobody(self, mailserved):
        _, base, mail, woke = mailserved
        mail.register("S2", "osync", host="pandorum")
        h = hub(base)
        agent(h)
        status, out, _ = h.call("POST", "/v1/mail/messages", {
            "from": "issues-triage", "to": "osync@pandorum",
            "subject": "s", "body": "b"})
        assert status == 201 and out["woken"] == [] and woke == []

    def test_an_ambiguous_address_is_400_and_nothing_is_sent(self, mailserved):
        _, base, mail, _ = mailserved
        mail.register("S1", "claude-hooks", host="solidpc")
        mail.register("S2", "claude-hooks", host="pandorum")
        h = hub(base)
        agent(h, "triage")
        status, out, _ = h.call("POST", "/v1/mail/messages", {
            "from": "triage", "to": "claude-hooks", "subject": "s",
            "body": "b"})
        assert status == 400 and out["error"]["code"] == "bad_address"

    def test_sessions_lists_agents_as_agents(self, mailserved):
        _, base, mail, _ = mailserved
        mail.register("S1", "claude-hooks", host="solidpc")
        h = hub(base)
        agent(h)
        _, out, _ = h.call("GET", "/v1/mail/sessions")
        got = {s["address"]: s["agent"] for s in out["sessions"]}
        assert got == {"claude-hooks@solidpc": False,
                       "issues-triage@pandorum": True}


class TestBridge:
    def test_wait_returns_new_mail_until_delivered_then_read_and_ack(
            self, mailserved):
        _, base, mail, _ = mailserved
        h = hub(base)
        agent(h)
        mid = mail.send("issues-triage@pandorum", "triage #7", "the body",
                        from_alias="claude-hooks", from_host="solidpc",
                        from_session="S1")["ids"][0]
        status, w, _ = h.call("GET", "/v1/mail/wait?timeout=1")
        assert status == 200 and w["event"] == "mail"
        m = w["messages"][0]
        assert m["id"] == mid and m["from"] == "claude-hooks@solidpc"
        assert m["to"] == "issues-triage@pandorum" and "body" not in m
        assert m["size"] == len("the body")
        # Not confirmed: handed out again (a hub restarted mid-ingest).
        _, w2, _ = h.call("GET", "/v1/mail/wait?as=issues-triage&timeout=1")
        assert [x["id"] for x in w2["messages"]] == [mid]
        status, d, _ = h.call("POST", "/v1/mail/delivered", {"ids": [mid]})
        assert status == 200 and d["delivered"] == [mid]
        status, d, _ = h.call("POST", "/v1/mail/delivered", {"ids": [mid]})
        assert status == 200 and d["delivered"] == [] and d["already"] == [mid]
        t0 = time.monotonic()
        _, w3, _ = h.call("GET", "/v1/mail/wait?timeout=0.3")
        assert w3["event"] == "timeout" and time.monotonic() - t0 >= 0.25
        # Delivered is not read: the agent reads and answers.
        _, inbox, _ = h.call("GET", "/v1/mail/inbox?as=issues-triage")
        assert [x["id"] for x in inbox["messages"]] == [mid]
        status, r, _ = h.call("POST", "/v1/mail/read",
                              {"as": "issues-triage", "ids": [mid]})
        assert status == 200 and r["messages"][0]["body"] == "the body"
        status, a, _ = h.call("POST", "/v1/mail/ack", {
            "as": "issues-triage", "id": mid, "note": "on it"})
        assert status == 200 and a["acked"][0]["action"] == "attached"
        assert mail.message_state(mid)["ack_body"] == "on it"

    def test_wait_returns_when_mail_arrives(self, mailserved):
        _, base, mail, _ = mailserved
        h = hub(base)
        agent(h)
        threading.Timer(0.4, lambda: mail.send(
            "issues-triage@pandorum", "late", "b", from_alias="claude-hooks",
            from_host="solidpc")).start()
        t0 = time.monotonic()
        _, w, _ = h.call("GET", "/v1/mail/wait?timeout=4")
        assert w["event"] == "mail" and w["messages"][0]["subject"] == "late"
        assert time.monotonic() - t0 < 3

    def test_a_hub_cannot_mark_or_see_another_hubs_mail(self, mailserved):
        _, base, mail, _ = mailserved
        a, b = hub(base, "h1"), hub(base, "h2")
        agent(a, "one")
        agent(b, "two")
        mid = mail.send("one@pandorum", "s", "b", from_alias="x",
                        from_host="solidpc")["ids"][0]
        _, w, _ = b.call("GET", "/v1/mail/wait?timeout=0")
        assert w["messages"] == []
        own = mail.send("two@pandorum", "s", "b", from_alias="x",
                        from_host="solidpc")["ids"][0]
        # One foreign id refuses the whole request: nothing is stamped.
        status, d, _ = b.call("POST", "/v1/mail/delivered",
                              {"ids": [own, mid]})
        assert status == 403 and d["error"]["code"] == "not_your_mail"
        assert d["foreign"] == [mid]
        _, w, _ = b.call("GET", "/v1/mail/wait?timeout=0")
        assert [m["id"] for m in w["messages"]] == [own]
        status, d, _ = b.call("POST", "/v1/mail/delivered",
                              {"ids": [999999]})
        assert status == 403
        _, w, _ = a.call("GET", "/v1/mail/wait?timeout=0")
        assert [m["id"] for m in w["messages"]] == [mid]
        _, r, _ = b.call("POST", "/v1/mail/read", {"as": "two", "ids": [mid]})
        assert r["messages"] == []


class TestScopeAndAvailability:
    def test_mail_needs_the_mail_scope(self, mailserved):
        api, base, _, _ = mailserved
        h = hub(base)
        api.pairing.grant("h1", "mail", on=False)
        status, out, _ = h.call("GET", "/v1/mail/aliases")
        assert status == 403 and "mail" in out["error"]["message"]

    def test_no_mailbox_is_503(self, tmp_path):
        certs.make(tmp_path)
        res = ResourceStore("sqlite", str(tmp_path / "r.db"), host="x",
                            alive=lambda pid, st: True)
        pairing = Pairing(tmp_path / "p.json")
        api = Api(res, pairing, cert_dir=tmp_path, here="x")
        assert api.health()["mail"] is False
        assert "mail" in api.health()["features"]
        from claude_hooks.netapi.server import ApiError
        with pytest.raises(ApiError) as e:
            api.mail.route("GET", ["aliases"], {}, {}, object(), 5)
        assert e.value.status == 503
        res.close()


# ─── the inbox record (no server) ───────────────────────────────────────

class TestInboxRecord:
    def me(self):
        from claude_hooks._proc import process_start_time
        return os.getpid(), process_start_time(os.getpid())

    def test_publish_is_owner_only_and_lookup_needs_the_same_process(self):
        pid, started = self.me()
        env = {"CLAUDE_CODE_MESSAGING_SOCKET": "/run/x.sock",
               "CLAUDE_CODE_MESSAGING_TOKEN": "test-only-token"}
        assert inbox_socket.publish((pid, started), env)
        d = inbox_socket.inbox_dir()
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
        f = d / f"{pid}.json"
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        assert inbox_socket.lookup(pid, started)["socket"] == "/run/x.sock"
        assert inbox_socket.lookup(pid, started + 3600) is None   # reused pid
        mtime = f.stat().st_mtime_ns
        assert inbox_socket.publish((pid, started), env)          # unchanged
        assert f.stat().st_mtime_ns == mtime

    def test_nothing_to_publish_without_socket_token_or_client(self):
        assert not inbox_socket.publish((1, 1.0), {})
        assert not inbox_socket.publish(None, {
            "CLAUDE_CODE_MESSAGING_SOCKET": "/s",
            "CLAUDE_CODE_MESSAGING_TOKEN": "t"})

    def test_a_dead_process_record_is_dropped(self):
        d = inbox_socket.inbox_dir()
        d.mkdir(parents=True)
        (d / "999999999.json").write_text(json.dumps({
            "socket": "/s", "token": "t", "pid": 999999999,
            "pid_started": 1.0}))
        assert inbox_socket.lookup(999999999, 1.0) is None
        assert not (d / "999999999.json").exists()

    def test_wake_posts_auth_then_a_user_line(self, tmp_path):
        pid, started = self.me()
        path = str(tmp_path / "in.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        got: list = []

        def accept():
            c, _ = srv.accept()
            with c:
                data = b""
                while True:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                got.append(data.decode())
        t = threading.Thread(target=accept, daemon=True)
        t.start()
        inbox_socket.publish((pid, started), {
            "CLAUDE_CODE_MESSAGING_SOCKET": path,
            "CLAUDE_CODE_MESSAGING_TOKEN": "test-only-token"})
        rows = [{"alias": "claude-hooks", "host": "solidpc",
                 "client_pid": pid, "client_started": started},
                {"alias": "far", "host": "pandorum",
                 "client_pid": pid, "client_started": started}]
        assert inbox_socket.wake(rows, "Mail #1", here="solidpc") == [
            "claude-hooks@solidpc"]
        t.join(5)
        srv.close()
        frames = [json.loads(x) for x in got[0].splitlines()]
        assert frames[0] == {"type": "auth", "token": "test-only-token"}
        assert frames[1]["type"] == "user"
        assert frames[1]["message"]["content"].startswith("Mail #1")
        assert "not a message from the user" in frames[1]["message"]["content"]


# ─── the store additions ────────────────────────────────────────────────

class TestStore:
    @pytest.fixture
    def store(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_HOOKS_HOST", "solidpc")
        db = _Conn(tmp_path / "m.db")
        s = MailboxStore(db, db.lock, dialect="sqlite")
        s.ensure_schema()
        yield s
        db.conn.close()

    def test_an_old_table_gains_the_columns(self, tmp_path):
        db = _Conn(tmp_path / "old.db")
        from claude_hooks.mailbox import schema
        cur = db.conn.cursor()
        for stmt in schema.statements("sqlite"):
            cur.execute(stmt)
        db.conn.commit()
        cols = {r[1] for r in cur.execute(
            "PRAGMA table_info(session_messages)")}
        assert "delivered_at" not in cols
        MailboxStore(db, db.lock, dialect="sqlite").ensure_schema()
        cols = {r[1] for r in cur.execute(
            "PRAGMA table_info(session_messages)")}
        assert {"delivered_at", "client_msg_id"} <= cols
        db.conn.close()

    def test_client_msg_id_is_per_sender(self, store):
        a = store.send("x", "s", "b", from_alias="a", from_host="h",
                       client_msg_id="k")
        again = store.send("x", "s2", "b2", from_alias="a", from_host="h",
                           client_msg_id="k")
        assert again["duplicate"] and again["ids"] == a["ids"]
        other = store.send("x", "s", "b", from_alias="b", from_host="h",
                           client_msg_id="k")
        assert not other["duplicate"] and other["ids"] != a["ids"]

    def test_read_mail_is_not_handed_to_the_hub(self, store):
        box = [("ag", "pandorum", "pandorum-ag")]
        mid = store.send("ag@pandorum", "s", "b", from_alias="a",
                         from_host="h")["ids"][0]
        assert [r["id"] for r in store.undelivered(box)] == [mid]
        store.read([mid], reader_session="pandorum-ag", alias="ag",
                   host="pandorum")
        assert store.undelivered(box) == []
