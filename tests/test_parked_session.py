"""A conversation Claude Code parks into a background job keeps its mailbox
alias and its resource claims (backup_models #2557).

Parking moves the conversation to a new process (``claude bg-pty-host`` →
``versions/<v> --fork-session --resume``, session file ``kind: "bg"``,
``jobId: J``) while the old window process lives on as a view, its file
saying ``parkedJobId: J``. Claims and the alias followed the window, so
closing it released GPU claims under running jobs and the live session
was a stranger to its own name and mail.

Two real processes stand in: this test process is the background job, its
parent is the parked window.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from claude_hooks._proc import process_start_time  # noqa: E402
from claude_hooks import session_kind  # noqa: E402
from claude_hooks.mailbox import identity  # noqa: E402
from claude_hooks.resources import api, hook  # noqa: E402
from claude_hooks.resources.model import parse_item  # noqa: E402
from claude_hooks.resources.store import Owner  # noqa: E402
from tests.test_mailbox import StoreHarness  # noqa: E402

JOB = os.getpid()
WINDOW = os.getppid()
JOB_STARTED = process_start_time(JOB)
WINDOW_STARTED = process_start_time(WINDOW)

pytestmark = pytest.mark.skipif(not Path(f"/proc/{JOB}/stat").exists(),
                                reason="needs /proc")


def _ticks(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def session_file(pid: int, sid: str, **extra) -> None:
    d = Path(os.environ[identity.SESSIONS_DIR_ENV])
    d.mkdir(parents=True, exist_ok=True)
    rec = {"pid": pid, "sessionId": sid, "procStart": _ticks(pid), **extra}
    (d / f"{pid}.json").write_text(json.dumps(rec))


def park(job: str = "ef75778a") -> None:
    session_file(WINDOW, "window-sid", kind="interactive", parkedJobId=job)
    session_file(JOB, "job-sid", kind="bg", jobId=job)


class TestFindingTheProcess:
    def test_the_versioned_binary_of_a_background_job_is_claude(self):
        assert identity._is_claude(
            "2.1.335", "/root/.local/share/claude/versions/2.1.335 "
            "--session-id x --fork-session --resume y.jsonl")

    def test_windows_spelling_too(self):
        assert identity._is_claude(
            "2.1.335.exe",
            r"C:\Users\u\.local\share\claude\versions\2.1.335.exe --resume")

    def test_unrelated_binaries_are_not(self):
        assert not identity._is_claude("python3", "/usr/bin/python3 x.py")
        assert not identity._is_claude("2.1.335", "/opt/versions/2.1.335")


class TestParkLink:
    def test_the_job_finds_the_window_it_continues(self):
        park()
        assert identity.parked_predecessors((JOB, JOB_STARTED)) == [
            (WINDOW, WINDOW_STARTED, "window-sid")]
        assert identity.parked_job(WINDOW, WINDOW_STARTED) == "ef75778a"

    def test_another_job_is_not_its_window(self):
        park()
        session_file(JOB, "job-sid", kind="bg", jobId="other")
        assert identity.parked_predecessors((JOB, JOB_STARTED)) == []

    def test_an_ordinary_session_has_none(self):
        session_file(WINDOW, "window-sid", parkedJobId="ef75778a")
        session_file(JOB, "job-sid", kind="interactive")
        assert identity.parked_predecessors((JOB, JOB_STARTED)) == []

    def test_a_stale_file_under_a_reused_pid_is_not_a_window(self):
        park()
        d = Path(os.environ[identity.SESSIONS_DIR_ENV])
        rec = json.loads((d / f"{WINDOW}.json").read_text())
        rec["procStart"] = str(int(rec["procStart"]) - 500)
        (d / f"{WINDOW}.json").write_text(json.dumps(rec))
        assert identity.parked_predecessors((JOB, JOB_STARTED)) == []
        assert identity.parked_job(WINDOW, WINDOW_STARTED) is None

    def test_live_session_id_reads_the_job_file(self):
        park()
        assert identity.live_session_id((JOB, JOB_STARTED)) == "job-sid"


BG_HOOK_ENV = {"CLAUDE_CODE_ENTRYPOINT": "cli",
               "CLAUDE_CODE_SESSION_ATTENDED": "0"}


class TestHooksRunInTheJob:
    """Claude Code gives a background job's children ATTENDED=0 (no
    terminal attached); the gate took that for a spawned `claude -p` and
    the parked conversation ran with no hooks at all."""

    def test_a_background_job_keeps_its_hooks(self):
        park()
        client = (JOB, JOB_STARTED)
        assert session_kind.background_job(client)
        assert not session_kind.is_subprocess(BG_HOOK_ENV, client=client)

    def test_unattended_without_a_bg_session_file_is_still_gated(self):
        session_file(JOB, "job-sid", kind="interactive")
        assert session_kind.is_subprocess(BG_HOOK_ENV,
                                          client=(JOB, JOB_STARTED))

    def test_no_session_file_is_still_gated(self):
        assert session_kind.is_subprocess(BG_HOOK_ENV,
                                          client=(JOB, JOB_STARTED))

    def test_claude_p_inside_a_job_is_still_gated(self):
        park()
        env = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli",
               "CLAUDE_CODE_SESSION_ATTENDED": "0"}
        assert session_kind.is_subprocess(env, client=(JOB, JOB_STARTED))


class MailboxTests(StoreHarness):
    def setUp(self):
        super().setUp()
        self.sessions = Path(self._tmp.name) / "sessions"
        self._env = os.environ.get(identity.SESSIONS_DIR_ENV)
        os.environ[identity.SESSIONS_DIR_ENV] = str(self.sessions)

    def tearDown(self):
        if self._env is None:
            os.environ.pop(identity.SESSIONS_DIR_ENV, None)
        else:
            os.environ[identity.SESSIONS_DIR_ENV] = self._env
        super().tearDown()

    def test_the_job_takes_the_parked_window_alias_and_its_mail(self):
        self.store.claim("window-sid", "backup_models",
                         client=(WINDOW, WINDOW_STARTED))
        self.store.send("backup_models", "for the conversation", "body",
                        from_alias="automaticum")
        park()
        res = self.store.claim("job-sid", "backup_models",
                               client=(JOB, JOB_STARTED))
        self.assertEqual(res["alias"], "backup_models")
        self.assertIsNone(self.store.registered_alias("window-sid"))
        inbox = self.store.inbox(alias="backup_models", session_id="job-sid")
        self.assertEqual([m["subject"] for m in inbox],
                         ["for the conversation"])

    def test_an_unparked_live_window_keeps_its_name(self):
        self.store.claim("window-sid", "backup_models",
                         client=(WINDOW, WINDOW_STARTED))
        session_file(WINDOW, "window-sid", kind="interactive")
        session_file(JOB, "job-sid", kind="interactive")
        res = self.store.claim("job-sid", "backup_models",
                               client=(JOB, JOB_STARTED))
        self.assertEqual(res["alias"], "backup_models-2")


@pytest.fixture
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOOKS_HOST", "solidpc")
    monkeypatch.setenv("CLAUDE_HOOKS_RESOURCES_STATE_DIR",
                       str(tmp_path / "state"))
    api.reset_store()
    s = api.store({})
    s._alive = lambda pid, started: True
    yield s
    api.reset_store()


def claim(st, session, spec, pid, started):
    return st.request([parse_item(spec)],
                      Owner(session_id=session, alias="backup_models",
                            host="solidpc", pid=pid, pid_started=started),
                      ttl_s=3600).claim


class TestClaims:
    def test_hand_over_moves_the_window_claims_to_the_job(self, st):
        mine = claim(st, "window-sid", "bs2/gpu0", WINDOW, WINDOW_STARTED)
        other = claim(st, "x", "bs2/gpu1", WINDOW + 7, 1.0)
        moved = st.hand_over(WINDOW, WINDOW_STARTED, session_id="job-sid",
                             pid=JOB, pid_started=JOB_STARTED)
        assert [c.id for c in moved] == [mine.id]
        c = st.get(mine.id).claim
        assert (c.pid, c.pid_started, c.session_id) == (
            JOB, JOB_STARTED, "job-sid")
        assert st.get(other.id).claim.session_id == "x"

    def test_the_hook_hands_over_once(self, st):
        park()
        c = claim(st, "window-sid", "bs2/gpu0", WINDOW, WINDOW_STARTED)
        ev = {"session_id": "job-sid", "claude_client": [JOB, JOB_STARTED]}
        assert hook.hand_over_parked(event=ev, store=st) == 1
        assert st.get(c.id).claim.session_id == "job-sid"
        assert hook.hand_over_parked(event=ev, store=st) == 0

    def test_session_start_and_touch_both_hand_over(self, st):
        park()
        a = claim(st, "window-sid", "bs2/gpu0", WINDOW, WINDOW_STARTED)
        text = hook.session_block(
            event={"session_id": "job-sid",
                   "claude_client": [JOB, JOB_STARTED]}, config={})
        assert "yours (held): bs2/gpu0" in text
        assert st.get(a.id).claim.pid == JOB

    def test_closing_the_window_then_releases_nothing(self, st, monkeypatch):
        park()
        monkeypatch.setattr(hook, "_is_claude_pid", lambda pid: True)
        c = claim(st, "window-sid", "bs2/gpu0", WINDOW, WINDOW_STARTED)
        hook.hand_over_parked(event={"session_id": "job-sid",
                                     "claude_client": [JOB, JOB_STARTED]},
                              store=st)
        assert hook.session_end(event={"session_id": "window-sid",
                                       "reason": "prompt_input_exit"},
                                config={}) == 0
        assert st.get(c.id) is not None

    def test_an_ordinary_session_touches_nothing(self, st):
        session_file(JOB, "job-sid", kind="interactive")
        c = claim(st, "window-sid", "bs2/gpu0", WINDOW, WINDOW_STARTED)
        assert hook.hand_over_parked(
            event={"session_id": "job-sid",
                   "claude_client": [JOB, JOB_STARTED]}, store=st) == 0
        assert st.get(c.id).claim.session_id == "window-sid"
