"""Task operations: the files first, then the index.

Every change is written to the task file before the row. If the index
write fails, the change is still recorded where a person (and the next
:meth:`TaskService.reconcile`) will find it; the reverse order would
leave a row describing a change that never happened.

The index is optional. A host without pgvector or sqlite_vec still has
tasks: listing and ``ready`` read the files instead, and only search
across projects and semantic recall need the index.
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from claude_hooks._atomic import write_text_atomic
from claude_hooks.tasks.files import (
    CONFIG, TASKS_DIR, Checkout, TaskDir, TaskNotFound, checkout_of,
    file_hash, git_main_root,
)
from claude_hooks.tasks.graph import (
    REVERSE_NAMES, TASK_LINK_KINDS, Graph, Ref, describe,
)
from claude_hooks.tasks.model import (
    ACCEPTANCE, CLOSED_STATUSES, DESCRIPTION, OPEN_STATUSES, PRIORITIES,
    Task, is_task_id, normalise_status, parse_stamp, split_id, stamp, utcnow,
)
from claude_hooks.tasks.store import TaskIndex, embed_text

log = logging.getLogger("claude_hooks.tasks")

STATE_FILE = ".index-state.json"
#: Key in the state file recording that the decision index (ch-36) was
#: filled from every file; bump the version to refill it.
DECISIONS_KEY = "_decisions"
DECISIONS_VERSION = 1
#: A decision is embedded with its task id, at most this long (the
#: embedder runs on CPU; payload is the cost).
DECISION_EMBED_CHARS = 600
#: What may appear in the task folder that is not a task. Per-host state
#: now lives under ``~/.claude`` (``files.state_dir_for``); its old names
#: stay listed for folders that still hold a copy from before the move.
GITIGNORE = (f"{STATE_FILE}\n"
             ".*.lock\n"          # in-flight writes
             ".nudge-*.json\n"    # Stop-nudge memory, per session
             ".cc-*.json\n")      # Claude Code task-id mapping, per session
_LOCK_WAIT_S = 3.0
_LOCK_STALE_S = 30.0

#: Taskwarrior's coefficients, cut down to the fields we keep.
URGENCY = {
    "priority": {"H": 6.0, "M": 3.9, "L": 1.8},
    "active": 4.0,
    "blocking": 8.0,
    "blocked": -5.0,
    "waiting": -3.0,
    "age_max": 2.0,         # reached at one year
    "due_max": 12.0,        # due now or overdue; fades over two weeks
}

LINK_KINDS = ("commits", "files", "mail", "consultancies", "plans", "urls",
              "tasks") + TASK_LINK_KINDS

#: What a link kind is called in one entry, and every spelling accepted
#: for it. The tool schema advertises the singular names, so each of
#: them must land here; "mail" has no plural and "consultancy" is not
#: pluralised by adding an s.
_LINK_SINGULAR = {
    "commits": "commit", "files": "file", "mail": "mail",
    "consultancies": "consultancy", "plans": "plan", "urls": "url",
    "tasks": "task", **{k: k for k in TASK_LINK_KINDS},
}
_LINK_ALIASES = {**{k: k for k in LINK_KINDS},
                 **{v: k for k, v in _LINK_SINGULAR.items()},
                 "mails": "mail",
                 # graph links (ch-28), every spelling a model reaches for
                 "epic": "parent", "child-of": "parent",
                 "discovered": "discovered-from", "found-in": "discovered-from",
                 "relates-to": "related", "related-to": "related",
                 "relates": "related", "relate": "related",
                 "cause": "caused-by", "caused": "caused-by",
                 "replaces": "supersedes", "supersede": "supersedes",
                 "duplicate": "duplicate-of", "duplicates": "duplicate-of",
                 "dup": "duplicate-of"}
_LINK_ALIASES.update({k.replace("-", "_"): v for k, v in
                      list(_LINK_ALIASES.items()) if "-" in k})


@dataclass
class ReconcileStats:
    scanned: int = 0
    indexed: int = 0
    removed: int = 0
    unreadable: int = 0

    def __str__(self) -> str:
        return (f"{self.scanned} files, {self.indexed} re-indexed, "
                f"{self.removed} rows removed, {self.unreadable} unreadable")


def _acceptance_text(items) -> str:
    if items is None:
        return ""
    if isinstance(items, str):
        return items.strip("\n")
    out = []
    for it in items:
        s = str(it).strip()
        if not s:
            continue
        out.append(s if s.startswith("- [") else f"- [ ] {s}")
    return "\n".join(out)


def urgency(task: dict, *, blocking: int, blocked: bool,
            now: Optional[datetime] = None) -> float:
    now = now or utcnow()
    u = URGENCY["priority"].get(task.get("priority") or "M", 3.9)
    status = task.get("status")
    if status == "active":
        u += URGENCY["active"]
    if status == "waiting":
        u += URGENCY["waiting"]
    if blocking:
        u += URGENCY["blocking"]
    if blocked:
        u += URGENCY["blocked"]
    created = parse_stamp(task.get("created") or "")
    if created:
        days = max(0.0, (now - created).total_seconds() / 86400)
        u += URGENCY["age_max"] * min(1.0, days / 365)
    due = parse_stamp(task.get("due") or "")
    if due:
        days_left = (due - now).total_seconds() / 86400
        if days_left <= 0:
            u += URGENCY["due_max"]
        elif days_left < 14:
            u += URGENCY["due_max"] * (1 - days_left / 14)
    return round(u, 2)


class TaskService:
    def __init__(self, root, index: Optional[TaskIndex] = None, *,
                 host: str = "", session_id: str = "",
                 embedder: Optional[Callable[[str], Optional[list]]] = None,
                 embed_model: str = "", embed_on_write: bool = True,
                 read_only_worktrees: Sequence[str] = ()):
        #: The checkout the session is in; ``dir`` is the folder it reads,
        #: which for a read-only worktree is the main checkout's.
        self.origin = Path(root)
        self.dir = TaskDir(self.origin)
        self.index = index
        #: Directory-name globs of linked worktrees that change nothing
        #: even on a branch (``hooks.tasks.read_only_worktrees``).
        self.read_only_worktrees = tuple(read_only_worktrees or ())
        self._checkout: Optional[Checkout] = None
        #: Whether this checkout owns the project's index rows; decided
        #: once per service, see :meth:`_writes_index`.
        self._owner: Optional[bool] = None
        self.host = host
        self.session_id = session_id or ""
        self.embedder = embedder
        self.embed_model = embed_model
        #: False keeps writes free of the embedder round-trip (seconds on
        #: a CPU embedder); the caller runs :meth:`embed_pending` later.
        self.embed_on_write = embed_on_write
        #: Regenerate TASKS.md after each write. Bulk callers (the
        #: importer) turn it off and write the board once at the end.
        self.board_on_write = True
        #: What the last close made ready, every project (``set_status``).
        self.last_unblocked: list[dict] = []
        # A read-only worktree (a release snapshot) shows the live list of
        # its main checkout; it writes nothing either way. A worker keeps
        # its own folder: its task's file travels on its branch.
        co = self.checkout
        if co.kind == "read-only":
            main = TaskDir(co.main_root)
            if main.exists:
                self.dir = main
        if not TaskDir(self.origin).exists:
            # Whether it is a mirror depends on the folder it may get.
            self._checkout = None

    # ─── setup ───────────────────────────────────────────────────────

    @property
    def project(self) -> str:
        return self.dir.project

    @property
    def initialised(self) -> bool:
        return self.dir.exists

    @property
    def checkout(self) -> Checkout:
        """Where this checkout stands in its repository.

        A linked worktree is a mirror of the main checkout unless both
        have a task folder and they name different projects (a worktree
        deliberately tracking its own). One with no folder of its own is
        a mirror too: starting one there made a new project named after
        the worktree directory.
        """
        if self._checkout is None:
            co = checkout_of(self.origin, self.read_only_worktrees)
            own = TaskDir(self.origin)
            if co.mirror and own.exists:
                main = TaskDir(co.main_root)
                if main.exists and main.project != own.project:
                    co = Checkout()
            self._checkout = co
        return self._checkout

    def _refuse_in_mirror(self, what: str) -> None:
        co = self.checkout
        if not co.mirror:
            return
        raise ValueError(
            f"{self.origin} is a {co.kind} worktree of {co.main_root}: "
            f"{what} in the main checkout, which hands out the ids")

    def _writes_index(self) -> bool:
        """Whether this checkout may write the project's index rows.

        Rows are keyed on the project name, which every checkout of a
        repository shares, so only one checkout may write them. A mirror
        never does. Otherwise the registered owner ``(root, host)`` does;
        an unregistered project is taken. Ownership moves only when the
        registered root is on this host and is gone or is a worktree of
        this checkout, or by :meth:`adopt`. Without this a session in an
        older release worktree rewrote the rows with that branch's copies
        and deleted every row whose file the branch lacked.
        """
        if self.index is None or self.checkout.mirror:
            return False
        if self._owner is None:
            try:
                self._owner = self._claim()
            except Exception:
                log.warning("tasks: cannot read the project registry; the "
                            "index is left alone", exc_info=True)
                return False        # not cached: the next call retries
        return self._owner

    def _claim(self) -> bool:
        root, host = str(self.dir.root), self.host
        row = self.index.project_row(self.project)
        # A row with no host on either side is no evidence of another
        # machine: the same root is ours.
        same_host = row is not None and (row["host"] == host
                                         or not row["host"] or not host)
        if row is None or (row["root"] == root and same_host):
            self._register()
            return True
        if row["host"] == host:
            old = Path(row["root"])
            gone = not (old / TASKS_DIR / CONFIG).is_file()
            main = git_main_root(old)
            ours = main is not None and main == _resolved(self.dir.root)
            if gone or ours:
                log.warning("tasks: %s moves from %s (%s) to %s",
                            self.project, row["root"],
                            "gone" if gone else "a worktree of it", root)
                self._register()
                return True
        log.warning("tasks: %s is indexed from %s on %s; this checkout (%s "
                    "on %s) leaves the index alone — `claude-hooks-tasks "
                    "adopt` moves it here", self.project, row["root"],
                    row["host"] or "?", root, host)
        return False

    def adopt(self) -> ReconcileStats:
        """Make this checkout the one that indexes the project, then
        reconcile. Refused in a mirror."""
        self._refuse_in_mirror("adopt the project")
        if self.index is None:
            raise ValueError("no task index on this host")
        self._register()
        self._owner = True
        return self.reconcile(force=True)

    def init(self, *, prefix: Optional[str] = None,
             project: Optional[str] = None) -> dict:
        if self.dir.exists:
            return self.dir.config()
        self._refuse_in_mirror("tasks are started")
        taken: set[str] = set()
        name = project or self.dir.root.name
        if self.index is not None:
            try:
                taken = self.index.prefixes_taken(except_project=name)
            except Exception:
                log.warning("tasks: could not read taken prefixes",
                            exc_info=True)
        cfg = self.dir.init(prefix=prefix, project=project, taken=taken)
        # Per-host state and in-flight locks never belong in a commit.
        write_text_atomic(self.dir.dir / ".gitignore", GITIGNORE)
        self._owner = None          # the project exists now; decide afresh
        self._writes_index()
        return cfg

    def _register(self) -> None:
        if self.index is None:
            return
        try:
            self.index.register_project(self.project, self.dir.prefix,
                                        str(self.dir.root), self.host)
        except Exception:
            log.warning("tasks: project registration failed", exc_info=True)

    # ─── locking ─────────────────────────────────────────────────────

    @contextmanager
    def _locked(self, task_id: str):
        """Serialise read-modify-write of one task across processes."""
        lock = self.dir.dir / f".{task_id}.lock"
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                break
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime > _LOCK_STALE_S:
                        lock.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise TimeoutError(f"task {task_id} is being written by "
                                       "another session; try again")
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                lock.unlink()
            except FileNotFoundError:
                pass

    # ─── index sync ──────────────────────────────────────────────────

    def _index_one(self, task: Task, path: Path, text: str) -> None:
        if not self._writes_index():
            return
        try:
            self.index.upsert(self.project, task, root=str(self.dir.root),
                              host=self.host, file_hash=file_hash(text),
                              archived=path.parent.name == "archive")
        except Exception:
            log.warning("tasks: index write failed for %s (the file is "
                        "written; the next reconcile repairs the row)",
                        task.id, exc_info=True)
            return
        self._embed_one(task, file_hash(text))

    def _embed_one(self, task: Task, fhash: str) -> None:
        if (self.embedder is None or not self.embed_model
                or not self.embed_on_write):
            return
        try:
            vec = self.embedder(embed_text(task))
            if vec:
                self.index.set_embedding(self.project, task.id, vec,
                                         file_hash=fhash,
                                         model=self.embed_model)
        except Exception:
            log.info("tasks: embedding %s deferred", task.id, exc_info=True)

    def _load_state(self) -> dict:
        from claude_hooks.tasks.files import read_state
        state = read_state(self.dir.dir, STATE_FILE)
        return state if isinstance(state, dict) else {}

    def reconcile(self, *, force: bool = False) -> ReconcileStats:
        """Bring the index in line with the files; the files win.

        Unchanged files are recognised by ``(mtime_ns, size)`` from a
        per-host state file, so a quiet project costs one directory
        scan, not a read of every task. ``force`` rewrites every row
        (after :meth:`adopt`, whose rows still name the old root).
        """
        stats = ReconcileStats()
        if not self.dir.exists or not self._writes_index():
            return stats
        state = self._load_state()
        new_state: dict = {}
        known = self.index.hashes(self.project)
        seen: set[str] = set()
        # ch-36: the decision index came after the task index, so files
        # unchanged since then are read once to fill it.
        backfill = state.get(DECISIONS_KEY) != DECISIONS_VERSION
        backfilled = True
        for tf in self.dir.scan():
            stats.scanned += 1
            key = f"{tf.mtime_ns}:{tf.size}:{int(tf.archived)}"
            cached = state.get(tf.id)
            if cached and cached[0] == key:
                h = cached[1]
            else:
                h = None
            if not force and h is not None and known.get(tf.id) == h:
                seen.add(tf.id)
                new_state[tf.id] = [key, h]
                if backfill:
                    try:
                        task = Task.from_markdown(
                            tf.path.read_text(encoding="utf-8"),
                            source=str(tf.path))
                        self.index.sync_decisions(self.project, task.id,
                                                  task.log_lines)
                    except Exception:
                        backfilled = False
                        log.info("tasks: decision backfill failed for %s",
                                 tf.id, exc_info=True)
                continue
            try:
                text = tf.path.read_text(encoding="utf-8")
                task = Task.from_markdown(text, source=str(tf.path))
            except Exception:
                stats.unreadable += 1
                log.warning("tasks: cannot read %s", tf.path, exc_info=True)
                continue
            if task.id != tf.id:
                stats.unreadable += 1
                log.warning("tasks: %s holds id %s; skipped", tf.path, task.id)
                continue
            h = file_hash(text)
            seen.add(tf.id)
            new_state[tf.id] = [key, h]
            if force or known.get(tf.id) != h:
                self.index.upsert(self.project, task, root=str(self.dir.root),
                                  host=self.host, file_hash=h,
                                  archived=tf.archived)
                stats.indexed += 1
        for gone in set(known) - seen:
            self.index.delete(self.project, gone)
            stats.removed += 1
        if backfilled:
            new_state[DECISIONS_KEY] = DECISIONS_VERSION
        try:
            from claude_hooks.tasks.files import write_state
            write_state(self.dir.dir, STATE_FILE, new_state)
        except OSError:
            log.debug("tasks: state file not written", exc_info=True)
        return stats

    def embed_pending(self, limit: int = 50) -> int:
        """Embed rows missing a current vector; returns how many."""
        if (self.embedder is None or not self.embed_model
                or not self._writes_index()):
            return 0
        n = 0
        for row in self.index.needing_embedding(
                self.embed_model, project=self.project, limit=limit):
            try:
                task, _, text = self.dir.read(row["id"])
            except (TaskNotFound, Exception):
                continue
            vec = self.embedder(embed_text(task))
            if not vec:
                break
            self.index.set_embedding(self.project, task.id, vec,
                                     file_hash=file_hash(text),
                                     model=self.embed_model)
            n += 1
        for row in self.index.decisions_needing_embedding(
                self.embed_model, project=self.project,
                limit=max(0, limit - n)):
            vec = self.embedder(f"{row['task_id']}: {row['text']}"[
                :DECISION_EMBED_CHARS])
            if not vec:
                break
            self.index.set_decision_embedding(
                self.project, row["task_id"], row["line_hash"], vec,
                model=self.embed_model)
            n += 1
        return n

    # ─── writes ──────────────────────────────────────────────────────

    def create(self, title: str, *, description: str = "",
               priority: str = "M", area: str = "",
               tags: Sequence[str] = (), depends: Sequence[str] = (),
               plan: str = "", due: str = "", acceptance=None,
               status: str = "pending", note: str = "") -> Task:
        title = " ".join(str(title or "").split())
        if not title:
            raise ValueError("a task needs a title")
        self._refuse_in_mirror("tasks are created")
        if not self.dir.exists:
            self.init()
        priority = (priority or "M").upper()[:1]
        if priority not in PRIORITIES:
            raise ValueError(f"priority is one of {', '.join(PRIORITIES)}")
        status = normalise_status(status)
        deps = self._check_depends(depends)

        def make(task_id: str) -> Task:
            now = utcnow()
            t = Task(id=task_id, title=title, status=status,
                     priority=priority, area=area.strip(),
                     tags=_clean_list(tags), depends=deps, plan=plan.strip(),
                     due=_due(due), created=stamp(now))
            t.set_section(DESCRIPTION, description)
            if acceptance:
                t.set_section(ACCEPTANCE, _acceptance_text(acceptance))
            t.add_log(note or "created", session=self.session_id, when=now)
            t.touch(self.session_id, now)
            return t

        task, path, text = self.dir.create(make, floor=self._id_floor())
        self._index_one(task, path, text)
        self._refresh_board()
        return task

    def _id_floor(self) -> int:
        """The highest number the index holds for this project, read by
        any checkout (reading is harmless): a clone behind the one that
        indexes must not reuse a number it has not pulled yet."""
        if self.index is None:
            return 0
        try:
            return self.index.max_number(self.project, self.dir.prefix)
        except Exception:
            log.info("tasks: no id floor from the index", exc_info=True)
            return 0

    def _modify(self, task_id: str, change: Callable[[Task], None]) -> Task:
        if self.checkout.kind == "read-only":
            self._refuse_in_mirror("tasks are changed")
        task_id = task_id.strip().lower()
        with self._locked(task_id):
            task, _, _ = self.dir.read(task_id)
            change(task)
            task.touch(self.session_id)
            path, text = self.dir.write(task)
        self._index_one(task, path, text)
        self._refresh_board()
        return task

    def _refresh_board(self) -> None:
        if not self.board_on_write:
            return
        try:
            from claude_hooks.tasks.board import write_board
            write_board(self)
        except Exception:
            log.warning("tasks: TASKS.md not regenerated", exc_info=True)

    def set_status(self, task_id: str, status: str, note: str = "") -> Task:
        """Change a task's status. Closing one records, in
        :attr:`last_unblocked`, the open tasks in every project whose last
        open dependency it was (read before the close)."""
        status = normalise_status(status)
        self.last_unblocked = []
        if status in CLOSED_STATUSES:
            self._refuse_in_mirror("tasks are closed")
            self.last_unblocked = self._would_unblock(task_id)

        def change(t: Task) -> None:
            if t.status == status and not note:
                return
            prev = t.status
            t.status = status
            if status in CLOSED_STATUSES:
                t.claimed_by = ""
            msg = f"{prev} → {status}" if prev != status else status
            t.add_log(f"{msg}: {note}" if note else msg,
                      session=self.session_id)
        return self._modify(task_id, change)

    def _would_unblock(self, task_id: str) -> list[dict]:
        tid = task_id.strip().lower()
        try:
            g = self.graph()
            cur = g.nodes.get(tid)
            if cur is not None and cur.status not in OPEN_STATUSES:
                return []               # already closed: unblocks nothing new
            return [{"id": n.id, "project": n.project, "title": n.title,
                     "status": n.status} for n in g.unblocked_by(tid)]
        except Exception:
            log.info("tasks: could not work out what %s unblocks", tid,
                     exc_info=True)
            return []

    def claim(self, task_id: str, owner: str, note: str = "") -> Task:
        """Start a task as ``owner`` (``alias@host``). Whether another live
        session already holds it is the caller's check (it knows the
        mailbox); this records the claim."""
        def change(t: Task) -> None:
            prev, before = t.status, t.claimed_by
            t.status, t.claimed_by = "active", owner
            what = f"{prev} → active" if prev != "active" else "active"
            if before and before != owner:
                what += f", taken over from {before}"
            t.add_log(f"{what}, claimed by {owner}"
                      + (f": {note}" if note else ""),
                      session=self.session_id)
        return self._modify(task_id, change)

    def note(self, task_id: str, text: str) -> Task:
        if not str(text or "").strip():
            raise ValueError("a note needs text")
        return self._modify(task_id, lambda t: t.add_log(
            text, session=self.session_id) and None)

    def update(self, task_id: str, *, title: Optional[str] = None,
               priority: Optional[str] = None, area: Optional[str] = None,
               tags: Optional[Sequence[str]] = None,
               add_tags: Sequence[str] = (), remove_tags: Sequence[str] = (),
               depends: Optional[Sequence[str]] = None,
               add_depends: Sequence[str] = (),
               remove_depends: Sequence[str] = (),
               plan: Optional[str] = None, due: Optional[str] = None,
               defer: Optional[str] = None,
               description: Optional[str] = None, acceptance=None,
               check: Sequence[int] = (), uncheck: Sequence[int] = (),
               note: str = "") -> Task:
        if priority is not None:
            priority = priority.upper()[:1]
            if priority not in PRIORITIES:
                raise ValueError(f"priority is one of {', '.join(PRIORITIES)}")
        new_deps = (self._check_depends(depends, self_id=task_id)
                    if depends is not None else None)
        added_deps = self._check_depends(add_depends, self_id=task_id)

        def change(t: Task) -> None:
            what = []
            if title is not None and title.strip() != t.title:
                t.title = " ".join(title.split())
                what.append("title")
            if priority is not None and priority != t.priority:
                what.append(f"priority {t.priority}→{priority}")
                t.priority = priority
            if area is not None and area.strip() != t.area:
                t.area = area.strip()
                what.append(f"area {t.area or '-'}")
            if tags is not None:
                t.tags = _clean_list(tags)
                what.append("tags")
            for tg in _clean_list(add_tags):
                if tg not in t.tags:
                    t.tags.append(tg)
                    what.append(f"+{tg}")
            for tg in _clean_list(remove_tags):
                if tg in t.tags:
                    t.tags.remove(tg)
                    what.append(f"-{tg}")
            if new_deps is not None:
                t.depends = new_deps
                what.append("depends")
            for d in added_deps:
                if d not in t.depends:
                    t.depends.append(d)
                    what.append(f"depends +{d}")
            for d in _clean_list(remove_depends):
                if d.lower() in t.depends:
                    t.depends.remove(d.lower())
                    what.append(f"depends -{d}")
            if plan is not None and plan.strip() != t.plan:
                t.plan = plan.strip()
                what.append("plan")
            if due is not None:
                t.due = _due(due)
                what.append(f"due {t.due or '-'}")
            if defer is not None:
                t.defer = _due(defer)
                what.append(f"deferred until {t.defer}" if t.defer
                            else "no longer deferred")
            if description is not None:
                t.set_section(DESCRIPTION, description)
                what.append("description")
            if acceptance is not None:
                t.set_section(ACCEPTANCE, _acceptance_text(acceptance))
                what.append("acceptance")
            if check or uncheck:
                t.set_section(ACCEPTANCE, _toggle(t.acceptance, check, uncheck))
                what.append("acceptance " + " ".join(
                    [f"✓{i}" for i in check] + [f"✗{i}" for i in uncheck]))
            if what or note:
                line = "updated " + ", ".join(what) if what else ""
                if note:
                    line = f"{line}: {note}" if line else note
                t.add_log(line, session=self.session_id)
        return self._modify(task_id, change)

    def link(self, task_id: str, kind: str, value: str, note: str = "") -> Task:
        kind = _LINK_ALIASES.get(kind.strip().lower(), "")
        if not kind:
            raise ValueError("link kind is one of "
                             + ", ".join(_LINK_SINGULAR.values()))
        value = str(value).strip()
        if not value:
            raise ValueError("a link needs a value")
        task_id = task_id.strip().lower()
        closes = ""            # the task this link closes, if any
        if kind in TASK_LINK_KINDS:
            value = value.lower().lstrip("#")
            if not is_task_id(value):
                raise ValueError(f"a {kind} link takes a task id, not "
                                 f"{value!r}")
            if value == task_id:
                raise ValueError(f"a task cannot be its own {kind}")
            g = self.graph()
            ref = g.ref(value)
            if not ref.found and not g.index_error:
                raise ValueError(f"cannot link {kind} {value}: {ref.reason}")
            if kind == "parent":
                path = g.cycle_through(task_id, [value], kind="parent")
                if path:
                    raise ValueError("that parent would close a loop: "
                                     + " → ".join(path))
            if kind == "duplicate-of":
                closes = task_id
            elif kind == "supersedes" and g.is_local(value):
                closes = value
            if closes:
                self._refuse_in_mirror("tasks are closed")

        def change(t: Task) -> None:
            if kind == "plans" and not t.plan:
                t.plan = value
            elif kind == "parent":
                if t.links.get("parent") == [value]:
                    return
                t.links["parent"] = [value]
            else:
                items = list(t.links.get(kind) or [])
                if value in items:
                    return
                items.append(value)
                t.links[kind] = items
            t.add_log(f"linked {_LINK_SINGULAR[kind]} {value}"
                      + (f": {note}" if note else ""),
                      session=self.session_id)
        task = self._modify(task_id, change)
        if closes == task_id and task.is_open:
            task = self.set_status(task_id, "cancelled",
                                   f"duplicate of {value}")
        elif closes and closes != task_id:
            try:
                old, _ = self.show(closes)
            except TaskNotFound:
                old = None
            if old is not None and old.is_open:
                self.set_status(closes, "cancelled",
                                f"superseded by {task_id}")
        return task

    def _check_depends(self, deps: Optional[Iterable[str]], *,
                       self_id: str = "") -> list[str]:
        """Validate dependency ids: this project's must exist; another
        project's must resolve through the index (kept, and blocking, when
        the index cannot be read); none may close a cycle, across
        projects included."""
        out, foreign = [], []
        prefix = self.dir.prefix if self.dir.exists else ""
        for d in _clean_list(deps or ()):
            d = d.lower().lstrip("#")
            if not is_task_id(d):
                raise ValueError(f"{d!r} is not a task id (e.g. op-347)")
            if d == self_id.lower():
                raise ValueError("a task cannot depend on itself")
            if split_id(d)[0] == prefix:
                if self.dir.find(d) is None:
                    raise ValueError(f"no task {d} to depend on")
            else:
                foreign.append(d)
            out.append(d)
        if not foreign and not (self_id and out):
            return out
        g = self.graph()
        for d in foreign:
            ref = g.ref(d)
            if not ref.found and not g.index_error:
                raise ValueError(f"cannot depend on {d}: {ref.reason}")
            if not ref.found:
                log.warning("tasks: %s kept unresolved (%s); it blocks until "
                            "it resolves", d, ref.reason)
        if self_id and out:
            path = g.cycle_through(self_id.lower(), out)
            if path:
                raise ValueError("that would close a cycle: "
                                 + " → ".join(path))
        return out

    # ─── gates (phase 3) ─────────────────────────────────────────────

    def gate(self, task_id: str, action: str, gate: str = "",
             note: str = "") -> Task:
        """``add`` / ``resolve`` / ``remove`` one gate on a task. Resolving
        by hand is how a ``human`` gate opens; any gate may be resolved or
        removed by hand, with the reason logged."""
        from claude_hooks.tasks.gates import normalise
        action = (action or "").strip().lower()
        if action not in ("add", "resolve", "remove"):
            raise ValueError("action is one of add, resolve, remove, check")
        g = normalise(gate)

        def change(t: Task) -> None:
            gates = [str(x) for x in t.links.get("gates") or []]
            if action == "add":
                if g in gates:
                    return
                gates.append(g)
                t.add_log(f"waits on gate {g}" + (f": {note}" if note
                                                  else ""),
                          session=self.session_id)
            else:
                if g not in gates:
                    raise ValueError(f"{t.id} has no gate {g}; its gates: "
                                     f"{', '.join(gates) or 'none'}")
                gates.remove(g)
                verb = "resolved" if action == "resolve" else "removed"
                t.add_log(f"gate {g} {verb}: {note or 'by hand'}",
                          session=self.session_id)
            if gates:
                t.links["gates"] = gates
            else:
                t.links.pop("gates", None)
        return self._modify(task_id, change)

    def check_gates(self, *, cheap_only: bool = False, mail_store=None,
                    task_id: str = "", checker=None) -> list[tuple]:
        """Evaluate the open gates of this project's open tasks (or of one
        task) and record each that resolved: removed from the task, the
        reason logged. A gate that will never resolve is logged once.
        Returns ``(task_id, gate, Verdict)`` for every gate checked; a
        read-only checkout only reports."""
        from claude_hooks.tasks.gates import Checker
        checker = checker or Checker(mail_store=mail_store,
                                     root=self.dir.root)
        results = []
        for task, tf, _ in self.dir.iter_tasks():
            if tf.archived or not task.is_open:
                continue
            if task_id and task.id != task_id.lower():
                continue
            for g in [str(x) for x in task.links.get("gates") or []]:
                v = checker.check(g, cheap_only=cheap_only)
                results.append((task.id, g, v))
                if self.checkout.kind == "read-only":
                    continue
                if v.resolved:
                    self.gate(task.id, "resolve", g, v.why)
                elif v.failed:
                    line = f"gate {g} will not open by itself: {v.why}"
                    if not any(line in ln for ln in task.log_lines[:20]):
                        self.note(task.id, line)
        return results

    # ─── the graph ───────────────────────────────────────────────────

    def graph(self, rows: Optional[list[dict]] = None) -> Graph:
        """This project from its files (or its own rows), every other
        project from the index. Reading the index is open to any
        checkout; only writing it is not."""
        rows = self.snapshot() if rows is None else rows
        prefix = self.dir.prefix if self.dir.exists else ""
        return Graph(self.project, prefix, rows, self.index)

    def relations(self, task_id: str,
                  graph: Optional[Graph] = None) -> list[str]:
        """One line per edge kind, both directions, every project:
        ``depends: op-2 (opencoti, active)``, ``children: ch-3 (pending)``."""
        task, _ = self.show(task_id)
        g = graph or self.graph()
        here = self.project

        def refs(ids):
            return ", ".join(describe(g.ref(i), here=here) for i in ids)

        def nodes(ns):
            return ", ".join(describe(Ref(n.id, n.project, n.status,
                                          n.title), here=here) for n in ns)
        out = []
        if task.depends:
            out.append(f"depends: {refs(task.depends)}")
        for kind in TASK_LINK_KINDS:
            ids = [str(i).lower() for i in task.links.get(kind) or []]
            back = g.reverse(task.id, kind)
            if kind == "related":
                back = [n for n in back if n.id not in ids]
                parts = [p for p in (refs(ids), nodes(back)) if p]
                if parts:
                    out.append("related: " + ", ".join(parts))
                continue
            if ids:
                out.append(f"{kind}: {refs(ids)}")
            if back:
                out.append(f"{REVERSE_NAMES[kind]}: {nodes(back)}")
        dependents = g.reverse(task.id)
        if dependents:
            out.append(f"{REVERSE_NAMES['depends']}: {nodes(dependents)}")
        return out

    # ─── reads ───────────────────────────────────────────────────────

    def show(self, task_id: str) -> tuple[Task, Path]:
        task, path, _ = self.dir.read(task_id)
        return task, path

    def snapshot(self) -> list[dict]:
        """Every task as a row, from the index when this checkout writes
        it; otherwise from the files, which are what this checkout sees."""
        if self._writes_index():
            try:
                self.reconcile()
                return self.index.all_rows(self.project)
            except Exception:
                log.warning("tasks: index unavailable, reading files",
                            exc_info=True)
        rows = []
        for task, tf, text in self.dir.iter_tasks():
            rows.append({
                "id": task.id, "num": task.number, "title": task.title,
                "status": task.status, "priority": task.priority,
                "area": task.area, "tags": task.tags,
                "depends": task.depends, "plan": task.plan, "due": task.due,
                "links": task.links, "claimed_by": task.claimed_by,
                "defer": task.defer,
                "created": task.created, "updated": task.updated,
                "archived": tf.archived,
                "log": "\n".join(task.log_lines[:3]),
                "description": task.description,
            })
        return rows

    def board(self, rows: Optional[list[dict]] = None) -> dict:
        """Open tasks split into active / ready / waiting / blocked, each
        ordered by urgency, plus recently closed ones."""
        rows = self.snapshot() if rows is None else rows
        g = self.graph(rows)
        out: dict = {"active": [], "ready": [], "waiting": [], "blocked": [],
                     "deferred": [], "closed": []}
        now = utcnow()

        def deferred(r) -> bool:
            dt = parse_stamp(r.get("defer") or "")
            return dt is not None and dt > now
        held = {r["id"] for r in rows
                if r["status"] in OPEN_STATUSES and deferred(r)}
        parent_of = {r["id"]: ((r.get("links") or {}).get("parent") or [""])[0]
                     for r in rows}
        for r in rows:
            if r["status"] in CLOSED_STATUSES:
                out["closed"].append(r)
                continue
            refs = g.open_depends(r.get("depends") or [])
            open_deps = [x.id for x in refs]
            gates = [str(x) for x in (r.get("links") or {}).get("gates")
                     or []]
            r = dict(r, open_depends=open_deps, open_gates=gates,
                     blocking=len(g.dependents_open(r["id"])))
            unresolved = {x.id: x.reason for x in refs if not x.found}
            if unresolved:
                r["unresolved"] = unresolved
            r["urgency"] = urgency(r, blocking=r["blocking"],
                                   blocked=bool(open_deps or gates), now=now)
            if r["status"] == "active":
                out["active"].append(r)
            elif r["id"] in held or parent_of.get(r["id"]) in held:
                out["deferred"].append(r)
            elif r["status"] == "waiting":
                out["waiting"].append(r)
            elif open_deps or gates:
                out["blocked"].append(r)
            else:
                out["ready"].append(r)
        for k in ("active", "ready", "waiting", "blocked", "deferred"):
            out[k].sort(key=lambda r: (-r["urgency"], r.get("num", 0)))
        out["closed"].sort(key=lambda r: r.get("updated") or "", reverse=True)
        return out


def _resolved(p: Path) -> Path:
    try:
        return Path(p).resolve()
    except OSError:
        return Path(p).absolute()


def _clean_list(items) -> list[str]:
    if items is None:
        return []
    if isinstance(items, str):
        items = items.replace(",", " ").split()
    return [str(i).strip() for i in items if str(i).strip()]


def _due(text: str) -> str:
    if not text:
        return ""
    dt = parse_stamp(str(text).strip())
    if dt is None:
        raise ValueError(f"due must be a date like 2026-10-15, not {text!r}")
    return stamp(dt)


def _toggle(text: str, check: Sequence[int], uncheck: Sequence[int]) -> str:
    """Tick or untick acceptance items by their 1-based position."""
    lines = text.splitlines()
    boxes = [i for i, ln in enumerate(lines)
             if ln.strip().lower().startswith(("- [ ]", "- [x]"))]
    for n, mark in [(c, "x") for c in check] + [(u, " ") for u in uncheck]:
        if not 1 <= int(n) <= len(boxes):
            raise ValueError(f"acceptance has {len(boxes)} items; "
                             f"no item {n}")
        i = boxes[int(n) - 1]
        ln = lines[i]
        j = ln.index("- [")
        lines[i] = ln[:j] + f"- [{mark}]" + ln[j + 5:]
    return "\n".join(lines)
