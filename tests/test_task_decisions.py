"""Decisions in task logs are found again before they are re-asked
(backup_models #2584, ch-36): the decision index, prompt and pre-ask
recall, AskUserQuestion capture, the SessionStart block, same-project
recall ranking and the MEMORY.md overflow line."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from claude_hooks import hook_parts, memory_index_check, recall
from claude_hooks.hooks import post_tool_use, pre_tool_use
from claude_hooks.providers.base import Memory
from claude_hooks.tasks import decisions
from claude_hooks.tasks import hook as th
from claude_hooks.tasks.service import DECISIONS_KEY, TaskService
from claude_hooks.tasks.store import TaskIndex

TOPICS = ("imatrix", "gpu", "deploy", "zebra")


def _topics(text):
    """One axis per topic word, plus a small constant so no vector is zero."""
    t = text.lower()
    return [float(t.count(w)) for w in TOPICS] + [0.05]


class _Db:
    def __init__(self, path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.RLock()

    def __call__(self):
        return self.conn


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "backup_models"
        self.root.mkdir()
        db = _Db(self.tmp / "t.db")
        self.addCleanup(db.conn.close)
        self.index = TaskIndex(db, db.lock, dialect="sqlite")
        self.svc = self._fresh()
        p = mock.patch.object(th, "_service", lambda *a, **k: self._fresh())
        p.start()
        self.addCleanup(p.stop)
        self.config = {}
        self.event = {"session_id": "sess1234", "cwd": str(self.root)}

    def _fresh(self):
        return TaskService(self.root, self.index, host="h",
                           session_id="sess1234", embedder=_topics,
                           embed_model="topics", embed_on_write=False)

    def decided(self, title="quant ladder", line="owner DECISION — imatrix "
                "per model: Coder = AC", status="active"):
        t = self.svc.create(title)
        self.svc.note(t.id, line)
        for i in range(10):              # bury it under newer log lines
            self.svc.note(t.id, f"tick {i}: step {i * 100}")
        if status != "pending":
            self.svc.set_status(t.id, status)
        self.svc.embed_pending(limit=100)
        return t.id

    def rows(self):
        cur = self.index._connect().execute(
            "SELECT task_id, text, embed_model FROM task_decisions")
        return cur.fetchall()


class LinesTests(unittest.TestCase):
    def test_what_counts_as_a_decision(self):
        yes = ["- 2026-12-02 12:21Z [4208dc59] owner DECISION — imatrix …",
               "- 2026-10-26 05:57Z Owner chose A2 + reduced flow",
               "- 2026-10-23 19:52Z Owner approved both",
               "- 2026-11-19 13:59Z built, agreed with the integrator"]
        no = ["- 2026-12-01 09:23Z sft17 probe verdict FLAT",
              "- 2026-12-01 09:23Z step 1250/1289, no nan"]
        self.assertTrue(all(decisions.is_decision(x) for x in yes))
        self.assertFalse(any(decisions.is_decision(x) for x in no))

    def test_the_timestamp_is_split_off(self):
        self.assertEqual(
            decisions.split("- 2026-12-02 12:21Z [4208dc59] owner said go"),
            ("2026-12-02 12:21Z", "owner said go"))

    def test_answers_from_the_tool_response(self):
        q = "Which imatrix for the Coder?"
        ev = {"tool_input": {"questions": [{"question": q}]},
              "tool_response": {"questions": [], "answers": {q: "AC"},
                                "annotations": {q: {"notes": "QAD too"}}}}
        self.assertEqual(decisions.answers_of(ev),
                         [(q, "AC (note: QAD too)")])
        self.assertIn("→ AC", decisions.log_text(q, "AC"))
        self.assertTrue(decisions.is_decision(
            "- 2026-12-05 08:00Z " + decisions.log_text(q, "AC")))

    def test_the_query_carries_header_and_labels(self):
        q = decisions.query_of({"questions": [{
            "header": "imatrix", "question": "Which one?",
            "options": [{"label": "AC"}, {"label": "sliced"}]}]})
        self.assertEqual(q, "imatrix Which one? AC; sliced")


class IndexTests(_Base):
    def test_a_buried_decision_is_indexed_and_embedded(self):
        tid = self.decided()
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], tid)
        self.assertIn("imatrix per model", rows[0][1])
        self.assertEqual(rows[0][2], "topics")

    def test_rows_follow_the_file(self):
        tid = self.decided()
        self.svc.note(tid, "owner decided: gpu1 only")
        self.assertEqual(len(self.rows()), 2)
        self.index.delete(self.svc.project, tid)
        self.assertEqual(self.rows(), [])

    def test_reconcile_backfills_files_indexed_before(self):
        tid = self.decided()
        self.index._connect().execute("DELETE FROM task_decisions")
        state = self.svc._load_state()
        state.pop(DECISIONS_KEY, None)
        from claude_hooks.tasks.files import write_state
        from claude_hooks.tasks.service import STATE_FILE
        write_state(self.svc.dir.dir, STATE_FILE, state)
        self.svc.reconcile()
        self.assertEqual([r[0] for r in self.rows()], [tid])
        self.assertEqual(self.svc._load_state()[DECISIONS_KEY], 1)


class PromptTests(_Base):
    def test_the_decision_is_shown_with_its_line(self):
        tid = self.decided()
        ev = dict(self.event, prompt="start the imatrix ladder for the Coder")
        out = th.prompt_block(event=ev, config=self.config, providers=[])
        self.assertIn(th.DECISIONS_HEAD.strip(), out)
        self.assertIn(f"- {tid} ", out)
        self.assertIn("imatrix per model: Coder = AC", out)

    def test_an_unrelated_prompt_shows_none(self):
        self.decided()
        ev = dict(self.event, prompt="check the gpu temperatures on bs2 now")
        out = th.prompt_block(event=ev, config=self.config, providers=[])
        self.assertNotIn("Decisions on record", out)

    def test_can_be_turned_off(self):
        self.decided()
        ev = dict(self.event, prompt="start the imatrix ladder for the Coder")
        cfg = {"hooks": {"tasks": {"decisions": False}}}
        self.assertNotIn("Decisions on record",
                         th.prompt_block(event=ev, config=cfg, providers=[]))


ASK = {"questions": [{"header": "imatrix",
                      "question": "Which imatrix should the ladder use?",
                      "options": [{"label": "AC"}, {"label": "sliced"}]}]}


class AskTests(_Base):
    def test_a_pending_question_gets_the_decision_as_context(self):
        tid = self.decided()
        ev = dict(self.event, tool_name="AskUserQuestion", tool_input=ASK)
        out = pre_tool_use.handle(event=ev, config=self.config, providers=[])
        hso = out["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", hso)      # never a denial
        self.assertIn("decisions already on record", hso["additionalContext"])
        self.assertIn(tid, hso["additionalContext"])

    def test_a_new_topic_gets_nothing(self):
        self.decided()
        ev = dict(self.event, tool_name="AskUserQuestion", tool_input={
            "questions": [{"question": "Deploy to which zebra host?"}]})
        self.assertIsNone(pre_tool_use.ask_question_response(ev, {}, []))

    def test_the_answer_lands_in_the_sessions_active_task(self):
        mine = self.decided(title="mine")
        elsewhere = TaskService(self.root, self.index, host="h",
                                session_id="otherses", embed_on_write=False)
        other = elsewhere.create("other work, touched later elsewhere")
        elsewhere.set_status(other.id, "active")
        q = ASK["questions"][0]["question"]
        ev = dict(self.event, tool_name="AskUserQuestion", tool_input=ASK,
                  tool_response={"answers": {q: "sliced"}})
        post_tool_use.handle(event=ev, config=self.config, providers=[])
        task, _ = self.svc.show(mine)
        self.assertIn("owner DECISION (AskUserQuestion): Which imatrix "
                      "should the ladder use? → sliced", task.log_lines[0])
        self.assertTrue(any("→ sliced" in r[1] for r in self.rows()))

    def test_no_active_task_writes_nothing(self):
        q = ASK["questions"][0]["question"]
        self.svc.create("idle")
        ev = dict(self.event, tool_input=ASK,
                  tool_response={"answers": {q: "AC"}})
        self.assertIsNone(th.capture_answers(event=ev, config=self.config,
                                             providers=[]))

    def test_the_marker_route_does_both(self):
        tid = self.decided()
        ev = dict(self.event, tool_name="AskUserQuestion", tool_input=ASK)
        out = hook_parts._pre_tool_use(ev, self.config, [], {"tasks"})
        self.assertIn(tid, out["hookSpecificOutput"]["additionalContext"])
        q = ASK["questions"][0]["question"]
        ev["tool_response"] = {"answers": {q: "AC"}}
        hook_parts._post_tool_use(ev, self.config, [], {"tasks"})
        self.assertIn("→ AC", self.svc.show(tid)[0].log_lines[0])


class SessionTests(_Base):
    def test_active_decisions_survive_compaction(self):
        tid = self.decided()
        self.decided(title="parked", line="owner decided: zebra",
                     status="pending")
        out = th.session_block(event=dict(self.event, source="compact"),
                               config=self.config, providers=[])
        self.assertIn("Decisions on record (active tasks", out)
        self.assertIn(f"- {tid} ", out)
        self.assertNotIn("zebra", out)          # not an active task

    def test_capped(self):
        tid = self.decided()
        for i in range(5):
            self.svc.note(tid, f"owner decided: option {i}")
        out = th.session_block(event=self.event, config={
            "hooks": {"tasks": {"session_decisions": 2}}}, providers=[])
        self.assertEqual(out.count("owner decided: option"), 2)


def _mem(text, sim, cwd=None):
    meta = {"_distance": 1.0 - sim}
    if cwd:
        meta["cwd"] = cwd
    return Memory(text=text, metadata=meta)


class ProjectScopeTests(unittest.TestCase):
    pg = SimpleNamespace(vector_distance="cosine")
    scope = recall.PROJECT_SCOPE_DEFAULTS

    def test_this_projects_memories_rise(self):
        mems = [_mem("arr ports", 0.666, "/srv/dev/xollama"),
                _mem("hand-written", 0.650),
                _mem("ours", 0.637, "/srv/dev/claude-hooks")]
        out = recall.rank_by_project(mems, self.pg, self.scope,
                                     cwd="/srv/dev/claude-hooks")
        self.assertEqual([m.text for m in out],
                         ["ours", "hand-written", "arr ports"])

    def test_the_floor_drops_weak_hits(self):
        out = recall.rank_by_project([_mem("weak", 0.4, "/p")], self.pg,
                                     self.scope, cwd="/p")
        self.assertEqual(out, [])

    def test_other_metrics_keep_their_order(self):
        mems = [_mem("a", 0.1), _mem("b", 0.9)]
        self.assertIs(recall.rank_by_project(
            mems, SimpleNamespace(vector_distance="l2"), self.scope), mems)

    def test_same_project(self):
        self.assertTrue(recall.same_project("/p/x/sub", "/p/x"))
        self.assertFalse(recall.same_project("/p/xy", "/p/x"))
        self.assertFalse(recall.same_project("/p", "/p/x"))
        self.assertIsNone(recall.same_project("", "/p/x"))

    def test_settings(self):
        self.assertFalse(recall.project_scope_settings(
            {"project_scope": False})["enabled"])
        self.assertTrue(recall.project_scope_settings({})["enabled"])


class MemoryIndexTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = self._tmp.name
        self.cwd = "/srv/x/backup_models"
        self.path = memory_index_check.index_path(self.cwd, self.home)
        self.path.parent.mkdir(parents=True)

    def test_slug(self):
        self.assertTrue(str(self.path).endswith(
            ".claude/projects/-srv-x-backup-models/memory/MEMORY.md"))

    def test_quiet_under_the_limit(self):
        self.path.write_text("- [a](a.md) — short\n" * 50)
        self.assertEqual(memory_index_check.warning(self.cwd, home=self.home),
                         "")

    def test_one_line_over_it(self):
        self.path.write_text(("- [a](a.md) — " + "x" * 290 + "\n") * 130)
        out = memory_index_check.warning(self.cwd, home=self.home)
        self.assertEqual(out.count("\n"), 0)
        self.assertIn("of 130 index lines are unseen", out)

    def test_line_cap(self):
        self.path.write_text("- x\n" * 230)
        self.assertEqual(memory_index_check.lines_cut("- x\n" * 230), (30, 230))

    def test_can_be_turned_off(self):
        self.path.write_text("x" * 30_000)
        cfg = {"hooks": {"session_start": {"memory_index_warning": False}}}
        self.assertEqual(memory_index_check.warning(
            self.cwd, config=cfg, home=self.home), "")


if __name__ == "__main__":
    unittest.main()
