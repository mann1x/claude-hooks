# Task tracking

A persistent task list per project, kept in plain files and indexed in
the memory store, pushed into every session by the hooks. Design and
the measurements behind it: [`PLAN-task-tracking.md`](PLAN-task-tracking.md).

**Why it exists.** Claude Code's own task tools are not a record. They
are not offered to current models unless `CLAUDE_CODE_ENABLE_TODO_TOOLS=1`
is set, completed tasks are garbage-collected, and the list lives in the
session. backup_models made 2,513 task calls over four months. When its
session moved to Claude Code 2.1.247 on 2026-08-27 the tools disappeared,
and the 849 tasks survived only in a 4.2 GB transcript.

## Where things are

```
<project>/.claude-hooks/tasks/
  config.toml        project = "backup_models", prefix = "bm"
  bm-42.md           open tasks (pending / active / waiting)
  archive/bm-7.md    done and cancelled ones
  .gitignore         in-flight write locks, and state files' old names
<project>/TASKS.md   the board, regenerated on every change
~/.claude/claude-hooks-tasks/<project>-<hash>/
  .index-state.json  reconcile cache: (mtime, size) per task file
  .nudge-<sid>.json  which Stop nudges a session has had
  .cc-<sid>.json     Claude Code task ids → ours, for the mirror
```

**Per-host state lives under `~/.claude`, not in the task folder.** None
of it is a task, and the hook daemon cannot write project folders: its
unit runs with `ProtectSystem=strict` and only `~/.claude` writable, so
the reconcile cache failed with `Read-only file system` on every write
there. The directory is keyed on the task folder's resolved path, so two
checkouts with the same name never share it. State left in a task folder
from before the move is read once and removed where that is allowed.
`CLAUDE_HOOKS_TASKS_STATE_DIR` overrides the root.

- **The files are the record.** Edit them by hand if you like. A hand
  edit wins: the next tool call or session start re-indexes any file
  whose size or mtime changed.
- **The index** is a `tasks` table (plus `task_projects`) on the store
  the host already runs (pgvector or sqlite_vec). It borrows the
  provider's connection, as the mailbox does. It serves cross-project
  listing and recall. Without a SQL store, tasks still work from files
  alone.
- **The project root** is `CLAUDE_PROJECT_DIR` or the current directory,
  walked up to the nearest existing task folder, then to a `.git`
  boundary.
- **Ids carry the project's prefix**, so `bm-42` is unambiguous in mail,
  notes and recall:
  - The prefix is derived once from the project name: the initials of
    its words (`backup_models` → `bm`), or the first two letters of a
    single word (`opencoti` → `op`).
  - On a clash with another project in the index, it is extended
    (`bmo`, `bm2`).
  - It is written to `config.toml` and never re-derived.
  - Set your own with `claude-hooks-tasks init --prefix xx` before the
    first task.

## Worktrees and clones: one checkout indexes a project

Index rows are keyed on the project name, which every checkout of a
repository shares, so exactly one checkout writes them. Without that, a
session in an older release worktree rewrote the rows with that branch's
copies and deleted every row whose file the branch lacked (`reconcile()`
lets the files win), and a worktree could hand out a number the main
checkout had already given out.

| checkout | reads | writes the index | create / done / cancel | edit an existing task |
|---|---|---|---|---|
| main worktree (or no git) | its folder | yes, if it owns the project | yes | yes |
| linked worktree on a branch (**worker**) | its folder | never | refused, naming the main checkout | yes, in its own file (the change travels on its branch) |
| detached linked worktree, or named by `read_only_worktrees` (**read-only**) | the main checkout's folder | never | refused | refused |

- The kind is read from git's own files (`.git` → `gitdir:` →
  `commondir`), no `git` subprocess: `checkout_of()` in
  `claude_hooks/tasks/files.py`. A submodule or a bare repository's
  worktree has no main checkout and counts as main.
- A linked worktree with no task folder of its own is a mirror too:
  creating there used to start a new project named after the worktree.
  One whose own folder names a different project is its own main.
- `hooks.tasks.read_only_worktrees` (directory-name globs, default `[]`)
  makes branch worktrees read-only, e.g. `["opencoti-rel-*"]`, whose
  release checkouts are partly on `release/*` branches.
- **Ownership.** `task_projects` names the owner `(root, host)`. Another
  root never takes the rows, another host's clone included; it works on
  its files and leaves the index alone (logged once). The rows move only
  when the registered root is on this host and is gone, or is a worktree
  of this checkout, or with `claude-hooks-tasks adopt`, which rewrites
  every row.
- **Id floor.** A new id is above the local folder and the index's highest
  number for the project, so a clone behind the owner never reuses a
  number it has not pulled yet.
- `claude-hooks-tasks where` prints the checkout's kind, which folder it
  reads, who indexes the project and whether this checkout writes.

## The graph: dependencies and links across projects

Every project on a host indexes into the same store, and prefixes are
unique there, so a task id names one task everywhere: `op-347` is
opencoti's task 347 from any project.

- **`depends` takes any project's ids.** This project's must exist.
  Another project's must resolve through the index: an unknown prefix or
  an unknown task is refused (typo guard). When the index cannot be read
  the id is kept and blocks until it resolves.
- **Unresolved is blocking, never done.** A dependency counts as met only
  when it resolves to a `done` or `cancelled` task; `task-ready` marks an
  unresolved one with `?` (`after op-347?`).
- **Cycles are refused** on every write, across projects:
  `that would close a cycle: op-1 → ch-1 → op-1`.
- **Blocking counts reach across projects**: a task another project waits
  for ranks higher in its own project's `task-ready`.
- **Typed links** (`task-link <id> <kind> <task id>`), stored in `links`;
  only `depends` blocks:

  | kind | meaning | also |
  |---|---|---|
  | `parent` | the epic it belongs to | one value; a loop is refused |
  | `discovered-from` | found while working on that task | |
  | `related` | see also | shown from both sides |
  | `caused-by` | root cause | |
  | `supersedes` | replaces that task | closes it when it is in this project |
  | `duplicate-of` | same as that task | closes this one |

- **A task only writes its own project's files.** A link into another
  project is stored on our side; `task-show` computes the other side
  (dependents, children, related, led to, caused, superseded by,
  duplicated by) from the index and lists it under `## Graph`.
- Cross-project answers are as fresh as the other project's last
  reconcile, which every task tool call and session start runs.

### Gates: waiting on something outside the task list

A task can wait on more than other tasks. `task-gate <id> add <gate>`
(CLI: `claude-hooks-tasks gate <id> add <gate>`) adds one; it blocks like
an open dependency until it opens, then it is removed and the log says
why.

| gate | opens when | checked |
|---|---|---|
| `mail:<id>` | the mail is answered: acked with a note, or a reply from its recipient naming `#<id>` | session start, `check` |
| `human:<what>` | someone resolves it: `task-gate <id> resolve human:<what>` | by hand |
| `timer:<ISO time>` | the time has passed | session start, `check` |
| `commit:<sha>@<branch>` | the branch contains the commit (`git merge-base --is-ancestor`) | session start, `check` |
| `gh-pr:<owner/repo>#<n>` | the pull request is merged | `check` only |
| `gh-run:<owner/repo>#<id>` | the workflow run succeeded | `check` only |

`task-gate` with `action: check` (CLI `claude-hooks-tasks gates`) checks
every open gate of the project, GitHub included, and records what opened.
A gate that will never open by itself (a PR closed unmerged, a failed
run, cancelled mail) is logged once and stays, for a person to resolve or
remove. Gates live in the task's `links` under `gates`, so older code
keeps them. A read-only checkout reports but records nothing.

### Views: layers, blocked, Mermaid

`task-graph` (CLI `claude-hooks-tasks graph [id] [--up|--down] [--all]
[--mermaid]`) prints the graph in layers: layer 0 can start now, a layer
waits only on the ones above it, and the tasks of one layer can run in
parallel. Without an id it shows this project's open work with what it
waits for in other projects; with one, what that task waits for
(`down`), what waits for it (`up`) or both; `all` takes every project on
the host. A dependency left out of the drawing that is still open keeps
its dependent out of layer 0. `format: mermaid` draws a flowchart grouped
by project. `view: blocked` (CLI `claude-hooks-tasks blocked`) lists every
blocked task with each dependency and gate that holds it.

### Claims and defer

- `task-start` from a session claims the task (`claimed_by: alias@host`
  in its file). Another session starting it is refused while the holder's
  session is live in the mailbox registry; `force: true` takes it over
  (logged). Closing clears the claim. The CLI starts without claiming.
- `task-update defer=YYYY-MM-DD` hides a task, and every task whose
  `parent` it is, from `task-ready` until the date (a `Deferred` section);
  an empty value clears it. An active task is never deferred.
- `claimed_by` and `defer` ride the index row inside its `links` JSON
  (`_claimed_by`, `_defer`) rather than as new columns: other hosts' older
  code writes that table with a fixed column list.

### Closing a task tells the projects it unblocks

`task-done` / `task-cancel` end with `Ready now: …`: every open task, in
any project, whose last open dependency was the one closed (worked out
from the graph before the close). For each other project the closing
session mails the session working there — the live registration whose
working directory is that project's indexed checkout on its host, the
most recently seen first — and the send's reply carries the doorbell
line, so an idle terminal hears of it now. A cancelled dependency is
said to be cancelled, not done. No session registered there: the reply
says so, and the project sees the task ready in its own `task-ready`.
Nothing is written into the other project. The mail goes out from the
MCP tools (the memory servers hand the task tools the session's mailbox);
the CLI only lists. `hooks.tasks.unblock_mail: false` turns the mail off.

## The task file

```markdown
---
id: bm-42
title: "R9.run3: GEPO brevity with the MoE router in LoRA scope"
status: active            # pending | active | waiting | done | cancelled
priority: H               # H | M | L
area: R9.gepo
tags: [gepo, coderx]
depends: [bm-41]
plan: docs/plans/plan_r9.md
links: {commits: [2f01f52], mail: [614]}
created: 2026-08-26T18:50:00Z
updated: 2026-08-26T19:33:00Z
sessions: [4208dc59]
---

## Description
What and why, kept current.

## Acceptance
- [ ] router LoRA targets present in both ranks
- [x] smoke gates pass

## Log
- 2026-08-26 19:33Z [4208dc59] pending → active: RUNNING on bs2
- 2026-08-26 18:50Z [4208dc59] created
```

- **Description and Acceptance** are rewritten in place.
- **The Log** is append-only, newest first; results go here.
- **Other sections** a person adds are kept.
- **Unknown front-matter keys** survive a round trip.
- **Hand-typed statuses are mapped:** `in_progress` → active,
  `completed` → done, `blocked` → waiting.

## Tools (MCP, on pgvector-mcp and sqlite-vec-mcp)

| tool | does |
|---|---|
| `task-create` | title, description, priority, area, tags, depends, plan, due, acceptance, `start` |
| `task-ready` | active tasks, then open unblocked ones by urgency, plus waiting / blocked |
| `task-list` | filters: status (`open` / `closed` / `all` / one), area (with sub-areas), tag, keywords, since/until, `project="all"`; 20 per page |
| `task-show` | the whole file and its path |
| `task-start` / `task-done` / `task-wait` / `task-cancel` | status change, with an optional log note |
| `task-note` | append a log line |
| `task-update` | change fields; `check` / `uncheck` tick acceptance items by number |
| `task-graph` | layers of the dependency graph (one task up / down, this project, or all), Mermaid, or every blocked task with its blockers |
| `task-gate` | add / resolve / remove a gate, or check them (mail, human, timer, commit, gh-pr, gh-run) |
| `task-link` | attach a commit, file, mail, consultancy, plan, url or task; or a graph link to any project's task (`parent`, `discovered-from`, `related`, `caused-by`, `supersedes`, `duplicate-of`) |

Writes return immediately; a background thread embeds what changed.

**Urgency** is Taskwarrior's formula, cut down:

| component | weight |
|---|---|
| priority | H 6, M 3.9, L 1.8 |
| active | +4 |
| blocking another task | +8 |
| blocked | −5 |
| waiting | −3 |
| age | up to +2 at one year |
| due date | up to +12, fading over the two weeks before it |

## CLI

```bash
claude-hooks-tasks ready                       # what to work on
claude-hooks-tasks list --status all -q gepo   # search
claude-hooks-tasks list --all-projects         # every project on this store
claude-hooks-tasks show bm-42
claude-hooks-tasks add "title" -p H --area R9 --depends bm-41 --accept "a" "b"
claude-hooks-tasks start|done|wait|cancel bm-42 -m "note"
claude-hooks-tasks note bm-42 "text"
claude-hooks-tasks update bm-42 --add-depends op-296 -p H --defer 2026-12-01 --check 1 -m "why"
claude-hooks-tasks link bm-42 commit 2f01f52
claude-hooks-tasks link bm-42 parent bm-40     # graph links take any project's id
claude-hooks-tasks init [--prefix xx]
claude-hooks-tasks reindex                     # files → index, then embed what is missing
claude-hooks-tasks where                       # checkout kind, who indexes the project
claude-hooks-tasks adopt                       # index the project from this checkout
claude-hooks-tasks board                       # regenerate TASKS.md
claude-hooks-tasks import --transcript <session.jsonl> [--dry-run]
```

`-C <dir>` runs against another project, and `--no-index` uses the files
only. The CLI works from the directory you are in, so its Windows shim
does not `cd` into the repo.

## Hooks

All of these are on by default on every OS. Each has a switch under
`hooks.tasks` in `config/claude-hooks.json`.

| hook | what | key |
|---|---|---|
| SessionStart (startup, resume, `/clear`, compaction) | counts, the active tasks and the top 5 ready ones; a one-line hint in a project with no list | `session_start`, `session_ready` |
| UserPromptSubmit | a summary of every task the prompt names (`bm-42`) | `prompt_mentions` |
| UserPromptSubmit | the tasks most similar to the prompt, open ones first | `prompt_recall`, `recall_k`, `recall_min_score` |
| Stop | block once when the turn edited files while a task is active and no task tool ran | `stop_nudge` |
| PostToolUse | mirror Claude Code's own `TaskCreate` / `TaskUpdate` into the list | `mirror_builtin` |
| UserPromptSubmit | decision lines from any task log most similar to the prompt, shown as written | `decisions`, `decision_k`, `decision_min_score` |
| PreToolUse (`AskUserQuestion`) | decisions already on record that match the pending question, as context (never a denial) | `decisions` |
| PostToolUse (`AskUserQuestion`) | each answer written to the session's active task as `owner DECISION (AskUserQuestion): <question> → <answer>` | `decision_capture` |
| SessionStart (compaction too) | the active tasks' latest decisions, at most 6 | `session_decisions` |

Notes on the hooks:

- **Prompt recall runs on a thread** next to memory recall, so its
  embedding overlaps recall's instead of adding to it. It skips
  synthetic prompts (task notifications, scheduled ticks).
- **`recall_min_score` is 0.62**, measured on backup_models with
  qwen3-embedding:

  | match | score |
  |---|---|
  | the task a prompt is about | 0.74–0.81 |
  | its close relatives | 0.62–0.65 |
  | same-domain noise | 0.58–0.61 |
  | off-topic prompts | ≤ 0.44 |

  Re-measure after an embedder change.
- **Decisions are indexed line by line** (backup_models #2584, ch-36).
  A task's own embedding carries only its 2 newest log lines, so an
  owner decision forty entries down never matched a prompt, and a
  compacted session asked the owner a third time. A log line counts as
  a decision when it matches `DECISION_RX` in
  `claude_hooks/tasks/decisions.py` (decision, decided, approved,
  agreed, ruling, owner/user chose, said …; about 5% of log lines). Each
  goes into `task_decisions` (a table beside `tasks`, never columns on
  it) on every upsert, and the first `reconcile()` after an upgrade
  reads every file once to fill it (`_decisions` in the state file).
  The background embedding pass embeds them after the tasks;
  `claude-hooks-tasks reindex` embeds every one now. `decision_min_score`
  is 0.56, measured on backup_models: the decision a question re-asked
  scored 0.71 against the question and 0.58 against a work prompt about
  it; unrelated decisions scored at most 0.52.
- **An `AskUserQuestion` answer is written to the active task** the
  session last touched, else the project's most recently updated active
  one; with no active task nothing is written. The pre-ask check only
  adds context, so a decision that is out of date can still be asked
  again.
- **The Stop nudge fires once per change:** once per (active tasks,
  edited files) per session, and never on a continuation. With unread
  mail it joins the mail nudge in one block.
- **The mirror and the decision capture need the PostToolUse matcher**
  to include `TaskCreate|TaskUpdate|AskUserQuestion` (and the pre-ask
  check `AskUserQuestion` in the PreToolUse one). `install.py` writes it, and `deploy.py`
  reconciles an older one.
- **`hooks.tasks.enabled: false`** turns off the hooks and the MCP
  tools.
- **In a project with a `.claude-hooks-disable` marker** the hooks run
  only if the marker keeps them: `keep: …, tasks`.

## Importing Claude Code's task history

```bash
cd /path/to/project
claude-hooks-tasks import --transcript ~/.claude/projects/<dir>/<session>.jsonl --dry-run
claude-hooks-tasks import --transcript ~/.claude/projects/<dir>/<session>.jsonl
claude-hooks-tasks reindex        # embeddings, in the background if large
```

The importer replays the `TaskCreate` / `TaskUpdate` calls:

- **Ids keep their number** with the prefix (`#856` → `bm-856`).
- **Statuses map:** `completed` → done and `deleted` → cancelled, both
  in `archive/`; `in_progress` → active.
- **Descriptions:** the final one is the Description. Every one it
  replaced is kept under `## Earlier descriptions` with the time it was
  superseded; sessions used descriptions as a running log, so they are
  history.
- **Status and title changes** become Log lines at their original
  times.
- **Dependencies:** `addBlockedBy` / `addBlocks` become `depends`.
- **Re-runs** skip ids that already have a file, so an interrupted
  import resumes.
- **Reading:** a full transcript is read line by line, and only lines
  naming a task tool are parsed.

**Save the input first.** Claude Code deletes a transcript 30 days after
its last use (`cleanupPeriodDays`). To keep the input:

```bash
grep -a -E 'TaskCreate|TaskUpdate|Task #[0-9]+ created' <session>.jsonl \
  > .claude-hooks/tasks-import/<session>-task-calls.jsonl
```

backup_models was imported this way on 2026-10-02:

- 849 tasks: 101 open, 748 archived.
- The extract is kept at `.claude-hooks/tasks-import/`.

## Embedding cost

The embedder runs on CPU at about 80 tok/s, so the size of what is
embedded is the cost:

- **A task's vector** comes from its title, area, the first 500
  characters of the description and the two latest log lines, capped
  at 800 characters. That is about 2.5 s a task; the full description
  measured about 6 s.
- **Vectors are tagged with the provider's table** (`memories_qwen3`).
  A host that changes embedding model re-embeds its tasks instead of
  comparing across spaces.

## Verify

`scripts/verify_deploy.py` checks three things:

- `tasks index`: a real query against the index;
- `PATH wrappers`: `claude-hooks-tasks` and every other `bin/*` CLI is
  on PATH;
- `hook matchers`: the installed blocks match `install.py`.

Tests:

- `tests/test_tasks.py`: format, folder, index on both dialects. The
  Postgres half runs with `CLAUDE_HOOKS_TEST_PG_DSN`, in a throwaway
  schema.
- `tests/test_tasks_tools.py`: tools, CLI, board, importer.
- `tests/test_tasks_hooks.py`: hooks and the marker route.
- `tests/test_deploy_completeness.py`: the deploy coverage.
