"""Task tracking in the hooks: the part that makes the list impossible to
forget.

- **SessionStart** (every source: startup, resume, ``/clear``, compaction)
  injects the project's open work. After a compaction this *is* the fix
  for "restore the tasks": the list comes back without the model having
  to remember that one exists.
- **UserPromptSubmit** injects any task the prompt names (``bm-42``) and
  the tasks most similar to the prompt, open ones first.
- **Stop** nudges once when the turn changed files while a task is active
  but no task was touched — the same once-per-change rule as the mail
  nudge, never on a continuation.
- **PostToolUse** on Claude Code's own ``TaskCreate`` / ``TaskUpdate``
  mirrors them here, so a session where the built-in tools exist still
  ends up in the record.

Everything here soft-fails: a task block that cannot be built is left
out, never allowed to delay or break the turn.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from typing import Optional

from claude_hooks.tasks import decisions
from claude_hooks.tasks.model import OPEN_STATUSES
from claude_hooks.tasks.render import counts_line, row_line

log = logging.getLogger("claude_hooks.tasks.hook")

DEFAULTS = {
    "enabled": True,
    "session_start": True,
    "prompt_mentions": True,
    "prompt_recall": True,
    "recall_k": 3,
    # Measured on backup_models with qwen3-embedding (2026-10-02): the
    # task a prompt is about scores 0.74-0.81, its close relatives
    # 0.62-0.65, same-domain noise 0.58-0.61, off-topic prompts <= 0.44.
    "recall_min_score": 0.62,
    "stop_nudge": True,
    "mirror_builtin": True,
    "session_ready": 5,
    # Linked worktrees, by directory name, whose task tools change
    # nothing even on a branch (a detached one never does).
    "read_only_worktrees": [],
    # Closing a task mails the session of each other project it unblocks.
    "unblock_mail": True,
    # ch-36: decision lines of task logs (claude_hooks/tasks/decisions.py).
    # Recalled on each prompt and before every AskUserQuestion (context
    # only, never a denial), captured from AskUserQuestion answers, and
    # the active tasks' latest shown at SessionStart.
    "decisions": True,
    "decision_k": 3,
    # Measured on backup_models (2026-12-05): the decision a question
    # re-asks scored 0.71 (AskUserQuestion query) and 0.58 (a work prompt
    # about it); unrelated decisions at most 0.52.
    "decision_min_score": 0.56,
    "decision_capture": True,
    "session_decisions": 6,
    # ch-37: with the reranker on (``reranker.enabled``), decisions are
    # fetched from a wider pool (``decision_rerank_pool`` above
    # ``decision_rerank_min_score``) and the reranker picks the top
    # ``decision_k`` above ``decision_rerank_floor``. Measured on 12
    # backup_models prompts (benchmarks/rerank/results/2026-12-05-
    # decisions): decisions that bear on the prompt shown 12 -> 18 of 35
    # at the same precision (0.90 -> 0.91).
    "decision_rerank": False,
    "decision_rerank_pool": 12,
    "decision_rerank_min_score": 0.45,
    "decision_rerank_floor": 0.1,
}

_MENTION = re.compile(r"(?<![\w-])([a-z][a-z0-9]{0,7})-(\d{1,6})(?![\w-])",
                      re.IGNORECASE)
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
_TASK_TOOL = re.compile(r"(^|__)task-")


def settings(config: dict) -> dict:
    section = ((config or {}).get("hooks") or {}).get("tasks") or {}
    return {**DEFAULTS, **section}


def _service(event: dict, config: dict, providers, *, embed: bool = False):
    from claude_hooks.tasks import (
        read_only_worktree_globs, service_for, sql_provider,
    )
    root = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or None
    svc = service_for(sql_provider(providers), cwd=root,
                      session_id=str(event.get("session_id") or ""),
                      embed=embed,
                      read_only_worktrees=read_only_worktree_globs(config))
    svc.embed_on_write = False
    return svc


# ─── SessionStart ────────────────────────────────────────────────────


def session_block(*, event: dict, config: dict, providers) -> str:
    s = settings(config)
    if not (s["enabled"] and s["session_start"]):
        return ""
    try:
        svc = _service(event, config, providers)
        if not svc.initialised:
            return (f"**Tasks:** no task list in {svc.dir.root.name} yet. "
                    "For work that outlives this turn, `task-create` starts "
                    "one (files under `.claude-hooks/tasks/`, kept across "
                    "compaction and sessions).")
        opened = _check_cheap_gates(svc, providers)
        board = svc.board()
        text = render_session(board, svc.project, int(s["session_ready"]))
        if opened:
            text += "\nGates opened since last time: " + "; ".join(opened)
        text += _active_decisions(svc, board, s)
        return text
    except Exception:
        log.warning("tasks: session block failed", exc_info=True)
        return ""


def _active_decisions(svc, board: dict, s: dict, per_task: int = 2) -> str:
    """The active tasks' latest decisions, so a session that starts or
    comes back from compaction does not ask them again (ch-36).

    Read from the task files, not the index: the log is newest first, so
    two decisions in the same minute keep their order (the index's
    minute-resolution ``ts`` cannot), and a host without a store sees
    them too."""
    limit = int(s.get("session_decisions") or 0)
    if not (s.get("decisions") and limit > 0):
        return ""
    rows = []
    for r in board.get("active") or []:
        try:
            task, _ = svc.show(r["id"])
        except Exception:
            log.info("tasks: decisions of %s skipped", r.get("id"),
                     exc_info=True)
            continue
        for ln in decisions.decision_lines(task.log_lines)[:per_task]:
            ts, text = decisions.split(ln)
            rows.append({"task_id": task.id, "ts": ts, "text": text})
    if not rows:
        return ""
    # Stable: same-minute lines keep their log order.
    rows.sort(key=lambda d: d["ts"], reverse=True)
    return ("\n**Decisions on record (active tasks; do not ask again):**\n"
            + "\n".join(decisions.show(r) for r in rows[:limit]))


def _check_cheap_gates(svc, providers) -> list[str]:
    """Mail, timer and commit gates, checked at session start (GitHub
    ones only on request); returns ``"<id> <gate>: <why>"`` per gate that
    opened. Soft-fails to nothing."""
    try:
        if not any((t.links.get("gates") for t, tf, _ in
                    svc.dir.iter_tasks() if not tf.archived)):
            return []
        mail_store = None
        try:
            from claude_hooks.mailbox.integration import store_for_provider
            from claude_hooks.tasks import sql_provider
            prov = sql_provider(providers)
            mail_store = store_for_provider(prov) if prov else None
        except Exception:
            log.info("tasks: no mailbox for gates", exc_info=True)
        res = svc.check_gates(cheap_only=True, mail_store=mail_store)
        return [f"{t} {g}: {v.why}" for t, g, v in res if v.resolved]
    except Exception:
        log.info("tasks: gate check failed", exc_info=True)
        return []


def render_session(board: dict, project: str, ready_n: int = 5) -> str:
    lines = [f"**Tasks ({project}):** {counts_line(board)}"]
    for r in board.get("active") or []:
        lines.append(f"- {row_line(r)}")
    ready = board.get("ready") or []
    for r in ready[:ready_n]:
        lines.append(f"- {row_line(r)}")
    if len(ready) > ready_n:
        lines.append(f"- … {len(ready) - ready_n} more ready")
    lines.append("Full board: `TASKS.md` · `task-ready`, `task-show <id>`, "
                 "`task-note` / `task-done` as work moves.")
    return "\n".join(lines)


# ─── UserPromptSubmit ────────────────────────────────────────────────


def mentioned_ids(prompt: str, prefixes: set) -> list[str]:
    seen: list[str] = []
    for m in _MENTION.finditer(prompt or ""):
        tid = f"{m.group(1).lower()}-{int(m.group(2))}"
        if m.group(1).lower() in prefixes and tid not in seen:
            seen.append(tid)
    return seen[:5]


def _summary(task, path) -> str:
    head = row_line({"id": task.id, "status": task.status,
                     "priority": task.priority, "area": task.area,
                     "title": task.title, "updated": task.updated})
    out = [f"- {head}"]
    desc = " ".join(task.description.split())
    if desc:
        out.append(f"  {desc[:400]}{'…' if len(desc) > 400 else ''}")
    for ln in task.log_lines[:3]:
        out.append(f"  {ln[2:]}")
    done, total = task.acceptance_counts()
    if total:
        out.append(f"  acceptance {done}/{total}")
    return "\n".join(out)


class PromptRecall:
    """Started before memory recall and joined after it, so the extra
    embedding overlaps the one recall already pays for."""

    def __init__(self, *, event: dict, config: dict, providers):
        self.event, self.config, self.providers = event, config, providers
        self.result = ""
        self._thread: Optional[threading.Thread] = None

    def start(self) -> "PromptRecall":
        s = settings(self.config)
        if not s["enabled"]:
            return self
        self._thread = threading.Thread(target=self._run, name="task-recall",
                                        daemon=True)
        self._thread.start()
        return self

    def join(self, timeout: float = 20.0) -> str:
        if self._thread is not None:
            self._thread.join(timeout)
        return self.result

    def _run(self) -> None:
        try:
            self.result = prompt_block(event=self.event, config=self.config,
                                       providers=self.providers)
        except Exception:
            log.warning("tasks: prompt block failed", exc_info=True)


def prompt_block(*, event: dict, config: dict, providers) -> str:
    s = settings(config)
    prompt = (event.get("prompt") or "").strip()
    if not prompt:
        return ""
    svc = _service(event, config, providers, embed=bool(s["prompt_recall"]))
    if not svc.initialised:
        return ""
    parts: list[str] = []
    found: list[str] = []
    shown: set[str] = set()
    if s["prompt_mentions"]:
        prefixes = {svc.dir.prefix}
        if svc.index is not None:
            try:
                prefixes |= {p["prefix"] for p in svc.index.projects()}
            except Exception:
                pass
        for tid in mentioned_ids(prompt, prefixes):
            if not tid.startswith(svc.dir.prefix + "-"):
                continue        # another project's: no local file to read
            try:
                task, path = svc.show(tid)
            except Exception:
                continue
            parts.append(_summary(task, path))
            shown.add(tid)
    if (s["prompt_recall"] and svc.index is not None and svc.embedder
            and len(prompt) >= 30):
        try:
            from claude_hooks.prompt_origin import classify
            if classify(prompt, event.get("transcript_path")).synthetic:
                raise StopIteration
            vec = svc.embedder(prompt[:2000])
            hits = svc.index.similar(vec, svc.embed_model,
                                     project=svc.project,
                                     k=int(s["recall_k"]) * 3) if vec else []
            ranked = []
            for score, row in hits:
                if row["id"] in shown:
                    continue
                if row["status"] in OPEN_STATUSES:
                    score += 0.03
                if score >= float(s["recall_min_score"]):
                    ranked.append((score, row))
            ranked.sort(key=lambda x: x[0], reverse=True)
            for score, row in ranked[:int(s["recall_k"])]:
                parts.append(f"- {row_line(row)} ({score:.2f})")
            if vec and s["decisions"]:
                found = decision_hits(svc, vec, s, query=prompt,
                                      config=config)
        except StopIteration:
            pass
        except Exception:
            log.info("tasks: semantic task recall skipped", exc_info=True)
    out = []
    if parts:
        out.append("**Tasks related to this prompt:**\n" + "\n".join(parts))
    if found:
        out.append(DECISIONS_HEAD + "\n".join(found))
    return "\n".join(out)


DECISIONS_HEAD = "**Decisions on record related to this prompt:**\n"


def decision_hits(svc, vec, s: dict, *, query: str = "",
                  config: Optional[dict] = None) -> list[str]:
    """Decision lines of this project scoring at least
    ``decision_min_score`` against ``vec``, as bullets. With
    ``decision_rerank`` and the reranker answering, a wider pool is
    reranked against ``query`` instead (ch-37); the bullet then shows the
    reranker's probability."""
    from claude_hooks import reranker
    k = int(s["decision_k"])
    rerank = bool(s.get("decision_rerank") and query
                  and reranker.available(config))
    try:
        hits = svc.index.similar_decisions(
            vec, svc.embed_model, project=svc.project,
            k=int(s["decision_rerank_pool"]) if rerank else k)
    except Exception:
        log.info("tasks: decision recall skipped", exc_info=True)
        return []
    if rerank:
        pool = [(score, row) for score, row in hits
                if score >= float(s["decision_rerank_min_score"])]
        ranked = reranker.order(
            query, pool, lambda t: f"{t[1].get('task_id', '')}: {t[1].get('text', '')}",
            config, k=k, floor=float(s["decision_rerank_floor"]))
        if ranked is not None:
            return [decisions.show(row, prob) for (_, row), prob in ranked]
    floor = float(s["decision_min_score"])
    return [decisions.show(row, score) for score, row in hits[:k]
            if score >= floor]


# ─── AskUserQuestion (ch-36) ─────────────────────────────────────────


def pre_ask_block(*, event: dict, config: dict, providers) -> str:
    """PreToolUse on ``AskUserQuestion``: the decisions already on record
    that match the pending question, as context. Never a denial (owner,
    2026-12-05): a stale decision must stay open to revisit."""
    s = settings(config)
    if not (s["enabled"] and s["decisions"]):
        return ""
    query = decisions.query_of(event.get("tool_input") or {})
    if len(query) < 10:
        return ""
    try:
        svc = _service(event, config, providers, embed=True)
        if not (svc.initialised and svc.index is not None and svc.embedder):
            return ""
        vec = svc.embedder(query[:2000])
        found = decision_hits(svc, vec, s, query=query,
                              config=config) if vec else []
    except Exception:
        log.info("tasks: pre-ask decision check skipped", exc_info=True)
        return ""
    if not found:
        return ""
    return ("**Before asking: decisions already on record that may answer "
            "this question.** If one does, use it and do not ask; ask only "
            "what it leaves open, and say which decision you are "
            "revisiting.\n" + "\n".join(found))


def capture_answers(*, event: dict, config: dict, providers) -> Optional[str]:
    """PostToolUse on ``AskUserQuestion``: write each answer into the
    session's active task as a decision line. Returns the task id, or
    None when nothing was written."""
    s = settings(config)
    if not (s["enabled"] and s["decisions"] and s["decision_capture"]):
        return None
    pairs = decisions.answers_of(event)
    if not pairs:
        return None
    try:
        svc = _service(event, config, providers)
        if not svc.initialised or svc.checkout.kind == "read-only":
            return None
        tid = _decision_task(svc, str(event.get("session_id") or ""))
        if not tid:
            return None
        for q, a in pairs:
            svc.note(tid, decisions.log_text(q, a))
        return tid
    except Exception:
        log.info("tasks: decision capture failed", exc_info=True)
        return None


def _decision_task(svc, session_id: str) -> Optional[str]:
    """The active task this session last touched, else the project's most
    recently updated active task, else None."""
    active = list(svc.board().get("active") or [])
    if not active:
        return None
    active.sort(key=lambda r: str(r.get("updated") or ""), reverse=True)
    short = session_id[:8]
    mine = [r for r in active if short and short in (r.get("sessions") or [])]
    return (mine or active)[0]["id"]


# ─── Stop nudge ──────────────────────────────────────────────────────


def _is_turn_start(row: dict) -> bool:
    """A user record carrying text: the prompt that opened a turn."""
    content = (row.get("message") or {}).get("content")
    return row.get("type") == "user" and (
        isinstance(content, str) or any(
            isinstance(b, dict) and b.get("type") == "text"
            for b in content or []))


def _turn_tools(transcript_path: str) -> list[dict]:
    """tool_use blocks of the last turn (since the last real user text)."""
    if not transcript_path:
        return []
    from claude_hooks.transcript_tail import read_tail
    # The tail up to the turn's opening prompt, never the whole file: a
    # read_text() of a 5 GB transcript on every Stop is what held the
    # daemon at a 20.9 GB high-water mark.
    rows = read_tail(transcript_path, stop_at=_is_turn_start)
    if not rows:
        return []
    uses: list[dict] = []
    for row in reversed(rows):
        msg = row.get("message") or {}
        content = msg.get("content")
        if row.get("type") == "user" and (
                isinstance(content, str) or any(
                    isinstance(b, dict) and b.get("type") == "text"
                    for b in content or [])):
            break
        for b in content or [] if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                uses.append(b)
    return uses


def stop_nudge(*, event: dict, config: dict, providers) -> Optional[str]:
    """A reason to block the stop once, or None.

    Fires when the turn edited files, a task is active, and no task tool
    was called. Tracked by the set of active ids plus the edited files,
    so the same situation never nudges twice.
    """
    s = settings(config)
    if not (s["enabled"] and s["stop_nudge"]):
        return None
    if event.get("stop_hook_active"):
        return None
    uses = _turn_tools(event.get("transcript_path") or "")
    if not uses:
        return None
    if any(_TASK_TOOL.search(str(u.get("name") or "")) for u in uses):
        return None
    edited = sorted({str((u.get("input") or {}).get("file_path") or "")
                     for u in uses if u.get("name") in _EDIT_TOOLS} - {""})
    if not edited:
        return None
    try:
        svc = _service(event, config, providers)
        if not svc.initialised:
            return None
        active = [r for r in svc.snapshot() if r["status"] == "active"]
    except Exception:
        log.info("tasks: stop nudge skipped", exc_info=True)
        return None
    if not active:
        return None
    key = "|".join(sorted(r["id"] for r in active)) + "#" + "|".join(edited)
    if not _first_time(svc, str(event.get("session_id") or ""), key):
        return None
    ids = ", ".join(f"{r['id']} ({r['title'][:60]})" for r in active[:3])
    return (f"Task tracking: this turn changed {len(edited)} file(s) while "
            f"{ids} {'is' if len(active) == 1 else 'are'} active, and no "
            "task was updated. If the work moved a task, record it now "
            "(`task-note`, `task-done`, or `task-create` for new work); "
            "if not, carry on. This reminder fires once per change.")


def _first_time(svc, session_id: str, key: str) -> bool:
    from claude_hooks.tasks.files import read_state, write_state
    name = f".nudge-{(session_id or 'none')[:8]}.json"
    seen = read_state(svc.dir.dir, name)
    if not isinstance(seen, list):
        seen = []
    if key in seen:
        return False
    seen = (seen + [key])[-50:]
    try:
        write_state(svc.dir.dir, name, seen)
    except OSError:
        return False        # cannot remember it: do not risk nagging
    return True


# ─── Claude Code's own task tools ────────────────────────────────────


_CC_CREATED = re.compile(r"Task #(\d+) created")
_CC_STATUS = {"pending": "pending", "in_progress": "active",
              "completed": "done", "deleted": "cancelled"}


def mirror_builtin(*, event: dict, config: dict, providers) -> None:
    """PostToolUse on TaskCreate / TaskUpdate: keep a copy here."""
    s = settings(config)
    if not (s["enabled"] and s["mirror_builtin"]):
        return
    name = event.get("tool_name")
    if name not in ("TaskCreate", "TaskUpdate"):
        return
    inp = event.get("tool_input") or {}
    try:
        svc = _service(event, config, providers)
        sid = str(event.get("session_id") or "")
        from claude_hooks.tasks.files import read_state, write_state
        mname = f".cc-{sid[:8] or 'none'}.json"
        mapping = read_state(svc.dir.dir, mname)
        if not isinstance(mapping, dict):
            mapping = {}
        if name == "TaskCreate":
            resp = event.get("tool_response")
            text = resp if isinstance(resp, str) else json.dumps(resp)
            m = _CC_CREATED.search(text or "")
            title = str(inp.get("subject") or "").strip()
            if not title:
                return
            t = svc.create(title, description=str(inp.get("description")
                                                   or ""),
                           note="mirrored from Claude Code task"
                                + (f" #{m.group(1)}" if m else ""))
            if m:
                mapping[m.group(1)] = t.id
        else:
            ours = mapping.get(str(inp.get("taskId") or "").lstrip("#"))
            if not ours:
                return
            status = _CC_STATUS.get(str(inp.get("status") or ""))
            if status:
                svc.set_status(ours, status)
            fields = {}
            if inp.get("subject"):
                fields["title"] = str(inp["subject"])
            if inp.get("description"):
                fields["description"] = str(inp["description"])
            if fields:
                svc.update(ours, **fields)
        write_state(svc.dir.dir, mname, mapping)
    except Exception:
        log.info("tasks: built-in task mirror failed", exc_info=True)



__all__ = ["session_block", "prompt_block", "PromptRecall", "stop_nudge",
           "mirror_builtin", "settings", "render_session", "mentioned_ids"]
