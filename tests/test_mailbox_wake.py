"""The mailbox rings every message's doorbell itself (owner, 2026-12-13):
the send wakes recipients on its own host, each host's daemon wakes its own
sessions for mail rung by nobody, and the sender is told to SendMessage
only the recipients neither could reach."""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
from datetime import timedelta
from unittest import mock

import pytest

from claude_hooks.mailbox import inbox_socket, wake
from claude_hooks.mailbox.store import utcnow
from tests.test_mailbox import StoreHarness


class _Ring:
    """A ``wake_fn`` stand-in: records who was rung, reaches whoever has a
    client pid unless told the inbox is down."""

    def __init__(self, down=()):
        self.calls: list[tuple] = []
        self.down = set(down)

    def __call__(self, slots, text, *, here, notice, skip=()):
        self.calls.append(([s.get("alias") for s in slots], text, notice))
        return [f"{s['alias']}@{here}" for s in slots
                if s.get("host") == here and s.get("client_pid")
                and s["alias"] not in self.down
                and s["client_pid"] not in set(skip)]


class WakeHarness(StoreHarness):
    def setUp(self):
        super().setUp()
        self.store.register("s-osync", "osync", host="solidpc",
                            client=(4242, 1000.0))
        self.store.register("s-ch", "claude-hooks", host="solidpc",
                            client=(4343, 1001.0))
        self.store.register("s-far", "far", host="pandorum",
                            client=(5555, 1002.0))

    def woken_at(self, mid):
        return self.db.conn.execute(
            "SELECT woken_at FROM session_messages WHERE id = ?",
            (mid,)).fetchone()[0]

    def send(self, to, frm=("claude-hooks", "solidpc"), subject="s"):
        return self.store.send(to, subject, "b", from_alias=frm[0],
                               from_session="s-x", from_host=frm[1])


class SendRingsTests(WakeHarness):

    def test_send_rings_a_local_recipient_and_stamps_it(self):
        ring = _Ring()
        res = self.send("osync")
        got = wake.wake_ids(self.store, res["ids"], here="solidpc",
                            me=("claude-hooks", "solidpc"), wake_fn=ring)
        self.assertEqual(got, ["osync@solidpc"])
        self.assertIsNotNone(self.woken_at(res["ids"][0]))
        names, text, notice = ring.calls[0]
        self.assertIn(f"#{res['ids'][0]}", text)
        self.assertIn("claude-hooks@solidpc", text)
        self.assertIn("not a message from the user", notice)

    def test_another_hosts_recipient_is_left_to_its_daemon(self):
        ring = _Ring()
        res = self.send("far@pandorum")
        self.assertEqual(wake.wake_ids(self.store, res["ids"],
                                       here="solidpc", wake_fn=ring), [])
        self.assertIsNone(self.woken_at(res["ids"][0]))

    def test_an_unreachable_inbox_is_not_stamped(self):
        res = self.send("osync")
        wake.wake_ids(self.store, res["ids"], here="solidpc",
                      wake_fn=_Ring(down={"osync"}))
        self.assertIsNone(self.woken_at(res["ids"][0]))

    def test_the_senders_own_process_is_never_rung(self):
        ring = _Ring()
        res = self.send("claude-hooks")
        got = wake.wake_ids(self.store, res["ids"], here="solidpc",
                            skip_pids=[4343], wake_fn=ring)
        self.assertEqual(got, [])


class DaemonSweepTests(WakeHarness):

    def test_the_recipients_host_rings_mail_from_another_host(self):
        res = self.send("osync", frm=("far", "pandorum"))
        self.db.conn.execute(
            "UPDATE session_messages SET created_at = ?",
            ((utcnow() - timedelta(seconds=10)).isoformat(),))
        ring = _Ring()
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=ring), res["ids"])
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=ring), [], "rung once")
        self.assertEqual(len(ring.calls), 1)

    def test_a_brand_new_message_is_the_sends_to_ring(self):
        self.send("osync", frm=("far", "pandorum"))
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=_Ring()), [])

    def test_old_read_and_foreign_mail_is_not_rung(self):
        self.send("osync", subject="old")
        self.send("osync", subject="read")
        self.send("far@pandorum", subject="foreign")
        c = self.db.conn
        c.execute("UPDATE session_messages SET created_at = ? WHERE "
                  "subject = 'old'",
                  ((utcnow() - timedelta(hours=2)).isoformat(),))
        c.execute("UPDATE session_messages SET created_at = ?, read_at = ? "
                  "WHERE subject = 'read'",
                  ((utcnow() - timedelta(seconds=10)).isoformat(),
                   utcnow().isoformat()))
        c.execute("UPDATE session_messages SET created_at = ? WHERE "
                  "subject = 'foreign'",
                  ((utcnow() - timedelta(seconds=10)).isoformat(),))
        ring = _Ring()
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=ring), [])
        self.assertEqual(ring.calls, [])

    def test_an_unreachable_session_is_retried(self):
        res = self.send("osync")
        self.db.conn.execute(
            "UPDATE session_messages SET created_at = ?",
            ((utcnow() - timedelta(seconds=10)).isoformat(),))
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=_Ring(down={"osync"})), [])
        self.assertEqual(wake.sweep(self.store, here="solidpc",
                                    wake_fn=_Ring()), res["ids"])

    def test_settings_and_switch(self):
        self.assertFalse(wake.settings({})["enabled"])
        on = {"hooks": {"mailbox": {"enabled": True}}}
        s = wake.settings(on)
        self.assertTrue(s["enabled"])
        self.assertEqual((s["interval"], s["window"]), (5.0, 3600.0))
        off = {"hooks": {"mailbox": {"enabled": True, "wake": False}}}
        self.assertIsNone(wake.start_wake_thread(off,
                                                 stop_event=threading.Event()))
        fast = {"hooks": {"mailbox": {"enabled": True,
                                      "wake_interval_seconds": 0}}}
        self.assertEqual(wake.settings(fast)["interval"], wake.MIN_INTERVAL_S)


class ToolReplyTests(WakeHarness):

    def setUp(self):
        super().setUp()
        from claude_hooks.mailbox.tools import MailboxTools
        self.me = MailboxTools(self.store, alias="claude-hooks",
                               session_id="s-ch", host="solidpc")
        self.them = MailboxTools(self.store, alias="osync",
                                 session_id="s-osync", host="solidpc")
        self.ring = _Ring()
        p = mock.patch.object(inbox_socket, "wake", self.ring)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(wake, "can_wake", lambda: True)
        p.start()
        self.addCleanup(p.stop)

    def test_a_rung_recipient_needs_no_sendmessage(self):
        out = self.me.call("mailbox-send", {"to": "osync", "subject": "s",
                                            "body": "b"})
        self.assertIn("Doorbell rung: osync@solidpc", out)
        self.assertNotIn("SendMessage", out)

    def test_an_unrung_recipient_must_be_rung_idle_or_busy(self):
        self.ring.down.add("osync")
        out = self.me.call("mailbox-send", {"to": "osync", "subject": "s",
                                            "body": "b"})
        self.assertIn("Ring the doorbell now — always", out)
        self.assertIn('SendMessage({to: "osync"', out)
        self.assertNotIn("if ListAgents lists them", out)

    def test_the_ack_rings_the_original_sender(self):
        self.me.call("mailbox-send", {"to": "osync", "subject": "s",
                                      "body": "b"})
        self.them.call("mailbox-read", {"ids": [1]})
        # The tools re-register their session without a client process
        # (none under pytest); a live session has one.
        self.store.register("s-ch", "claude-hooks", host="solidpc",
                            client=(4343, 1001.0))
        self.ring.calls.clear()
        out = self.them.call("mailbox-ack", {"id": 1, "note": "on it"})
        self.assertIn("Doorbell rung: claude-hooks@solidpc", out)
        names, text, _ = self.ring.calls[0]
        self.assertEqual(names, ["claude-hooks"])
        self.assertIn("answered your mail #1", text)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no AF_UNIX")
def test_the_send_posts_to_the_recipients_real_inbox(tmp_path, monkeypatch):
    """End to end through a real Unix socket: the recipient's inbox gets
    one auth frame and one user line naming the mail."""
    from claude_hooks._proc import process_start_time
    from claude_hooks.mailbox.store import MailboxStore
    from claude_hooks.mailbox.tools import MailboxTools
    from tests.test_mailbox import _SqliteConn
    monkeypatch.setenv("CLAUDE_HOOKS_HOST", "solidpc")
    monkeypatch.setenv("CLAUDE_HOOKS_CLIENT_PID", "0")
    pid, started = os.getpid(), process_start_time(os.getpid())
    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "in.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    got: list = []

    def accept():
        c, _ = srv.accept()
        with c:
            data = b""
            while chunk := c.recv(4096):
                data += chunk
            got.append(data.decode())
    t = threading.Thread(target=accept, daemon=True)
    t.start()
    inbox_socket.publish((pid, started), {
        "CLAUDE_CODE_MESSAGING_SOCKET": path,
        "CLAUDE_CODE_MESSAGING_TOKEN": "test-only-token"})
    db = _SqliteConn(tmp_path / "m.db")
    store = MailboxStore(db, db.lock, dialect="sqlite")
    store.ensure_schema()
    store.register("s-osync", "osync", host="solidpc", client=(pid, started))
    store.register("s-ch", "claude-hooks", host="solidpc")
    out = MailboxTools(store, alias="claude-hooks", session_id="s-ch",
                       host="solidpc").call(
        "mailbox-send", {"to": "osync", "subject": "hello", "body": "b"})
    t.join(5)
    srv.close()
    db.close()
    assert "Doorbell rung: osync@solidpc" in out
    frames = [json.loads(x) for x in got[0].splitlines()]
    assert frames[0] == {"type": "auth", "token": "test-only-token"}
    text = frames[1]["message"]["content"]
    assert text.startswith("New mail #1 from claude-hooks@solidpc: hello")
    assert "claude-hooks mailbox" in text
    assert "not a message from the user" in text
