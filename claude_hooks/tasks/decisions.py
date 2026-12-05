"""Decisions recorded in task logs, found again before they are re-asked
(backup_models #2584, ch-36).

An owner decision lives as one line in a task's ``## Log``. The task's
embedding carries only its newest log lines, so a decision forty
entries down never matched a prompt, and a session that had lost it to
compaction asked the owner a third time. Decision-shaped lines are
therefore indexed one by one (``task_decisions``, beside ``tasks``),
recalled on each prompt and before every ``AskUserQuestion``, and the
active tasks' latest ones are shown at SessionStart, compaction
included.

An ``AskUserQuestion`` answer is itself a decision: PostToolUse writes it
into the session's active task as a ``DECISION`` line, so the file stays
the record and the index follows it.
"""
from __future__ import annotations

import hashlib
import re
from typing import Iterable, Optional

#: What makes a log line a decision. Matched case-insensitively against
#: the line without its timestamp. Measured on backup_models (142 of
#: 3,747 log lines) and claude-hooks (26 of 270).
DECISION_RX = re.compile(
    r"\bdecision\b|\bdecided\b|\bdecides\b|\bruling\b|\bruled\b"
    r"|\bapproved\b|\bagreed\b"
    r"|\b(?:owner|user)\b[^.;:]{0,40}?\b(?:said|says|chose|chooses|choice"
    r"|wants|picked|answered|confirmed|go|ok)\b",
    re.IGNORECASE)

#: ``- 2026-12-02 12:21Z [4208dc59] text`` (session tag optional).
_STAMP = re.compile(r"^-\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}Z)\s*(?:\[[^\]]*\]\s*)?")

#: Characters of a decision shown in a block. The line itself is kept
#: whole in the file and the index.
SHOW_CHARS = 360


def is_decision(line: str) -> bool:
    return bool(DECISION_RX.search(_STAMP.sub("", line or "")))


def split(line: str) -> tuple[str, str]:
    """(timestamp, text) of one log line; timestamp '' when absent."""
    m = _STAMP.match(line or "")
    if not m:
        return "", (line or "").lstrip("- ").strip()
    return m.group(1), line[m.end():].strip()


def line_hash(line: str) -> str:
    return hashlib.sha1(" ".join((line or "").split()).encode()).hexdigest()


def decision_lines(log_lines: Iterable[str]) -> list[str]:
    """The decision-shaped lines of a log, newest first, as written."""
    return [ln.strip() for ln in log_lines if is_decision(ln)]


def show(row: dict, score: Optional[float] = None) -> str:
    """One bullet: ``- bm-909 2026-12-02 12:21Z: text (0.71)``."""
    text = " ".join(str(row.get("text") or "").split())
    if len(text) > SHOW_CHARS:
        text = text[:SHOW_CHARS - 1].rstrip() + "…"
    when = f" {row['ts']}" if row.get("ts") else ""
    tail = f" ({score:.2f})" if score is not None else ""
    return f"- {row.get('task_id', '?')}{when}: {text}{tail}"


# ─── AskUserQuestion ─────────────────────────────────────────────────


def questions_of(tool_input: dict) -> list[str]:
    out = []
    for q in (tool_input or {}).get("questions") or []:
        if isinstance(q, dict) and str(q.get("question") or "").strip():
            out.append(" ".join(str(q["question"]).split()))
    return out


def query_of(tool_input: dict) -> str:
    """The text a pending question is matched on: each question with its
    header and option labels, which name the topic more often than the
    question's own wording does."""
    parts = []
    for q in (tool_input or {}).get("questions") or []:
        if not isinstance(q, dict):
            continue
        labels = [str(o.get("label") or "") for o in q.get("options") or []
                  if isinstance(o, dict)]
        parts.append(" ".join(filter(None, [
            str(q.get("header") or ""), str(q.get("question") or ""),
            "; ".join(filter(None, labels))])))
    return " ".join(" ".join(parts).split())


def answers_of(event: dict) -> list[tuple[str, str]]:
    """(question, answer) pairs from a PostToolUse event for
    ``AskUserQuestion``: ``tool_response.answers`` maps question → answer,
    and an annotation's notes are appended to its answer."""
    resp = event.get("tool_response") or {}
    if not isinstance(resp, dict):
        return []
    answers = resp.get("answers") or {}
    notes = resp.get("annotations") or {}
    if not isinstance(answers, dict):
        return []
    asked = questions_of(event.get("tool_input") or {}) or list(answers)
    out = []
    for q in asked:
        a = answers.get(q)
        if a is None:
            # The input's whitespace may differ from the answer key's.
            a = next((v for k, v in answers.items()
                      if " ".join(str(k).split()) == q), None)
        if a is None or not str(a).strip():
            continue
        a = " ".join(str(a).split())
        note = (notes.get(q) or {}).get("notes") if isinstance(notes, dict) else None
        if note and str(note).strip():
            a += f" (note: {' '.join(str(note).split())})"
        out.append((q, a))
    return out


#: Characters of the question kept in the log line; the answer is kept whole.
QUESTION_CHARS = 240


def log_text(question: str, answer: str) -> str:
    q = question if len(question) <= QUESTION_CHARS else (
        question[:QUESTION_CHARS - 1].rstrip() + "…")
    return f"owner DECISION (AskUserQuestion): {q} → {answer}"
