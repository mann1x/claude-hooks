# `/consultants` — multi-agent council consultation

> **Status:** engine **v2** (post-v1.7.0, on `dev`) · opt-in
> install via `python install.py` · dedicated
> `claude-hooks-consultants` conda env (Py 3.11) with LangGraph +
> LangServe · per-OS service unit (or smart-start spawn-on-demand)
> · permanent on-disk session artifacts under
> `.claude-hooks/consultants/<sid>/`
>
> **v2 over v1.1 in one paragraph:** six roles instead of four
> (opt-in `tool_executor` + `coder` join the four base roles),
> proper composition under tool_executor + x-tier multi-model
> fan-out (M11c-3 `parent_lane_idx`-routed `Send` dispatch), an
> opt-in BaseStore-backed cross-session memory (M8) with
> per-namespace TTL + Caliber-style distillation-on-expiry (M14),
> and a `CitationLinter` that verifies every `path:line` claim
> before the answer leaves the council (#204 / #205 / #207).
> The role-by-role reference lives at
> [`docs/consultants-roles.md`](consultants-roles.md) — read it
> before flipping opt-ins on.

`/consultants` runs a **council** of LLM specialist agents on a
single deep question:

```
question
   │
   ▼
[planner]       ── decomposes the question, picks files / paths to
   │                ground in; optional JSON blocks request
   │                tool_executor or coder lanes
   ▼
[researcher×N]  ── one of two modes (planner picks):
   │                  Mode A (inline): tool-call loop directly over
   │                    read_file / grep / glob / list_files /
   │                    recall_memory; produces grounded report
   │                  Mode B (PLAN-REPORT split, opt-in):
   │                    researcher emits a tool_plan (PLAN),
   │                    tool_executor lanes run the tools,
   │                    researcher fans back in REPORT mode
   │                    against routed tool_results (M11c-3
   │                    parent_lane_idx)
   ▼  ── CitationLinter verifies every path:line before peer_findings
[tool_executor×K]   ── (opt-in role, default OFF as of 2026-05-18)
   │                    structured tool-call dispatcher feeding
   │                    routed evidence back to its parent
   │                    researcher lane. See the role doc for
   │                    when to enable.
   ▼
[critic×C]      ── reads researcher reports + the question; returns
   │                DECISION: ready | needs_more_research with gaps
   │                (xmax: meta-critic combines C critic verdicts)
   ▼
[synthesizer]   ── composes the final answer from research + critic
   │                verdict; CitationLinter runs again on output
   │  ── (if planner emitted coder_tasks) ────────────┐
   │                                                  ▼
   │                                              [coder]
   │                                              sandbox-bounded
   │                                              write_file role
   │                                              (50 KB/file,
   │                                              1 MB/lane,
   │                                              16 files/lane)
   ▼
final answer (lives on disk + returned to the user, store-distilled
into the project namespace at TTL expiry if the M8 store is enabled)
```

The council runs **in the background** while you keep working in
Claude Code. Sessions are permanent — they survive engine restarts,
OS reboots, and Claude Code updates — and live under
`<your-project>/.claude-hooks/consultants/<sid>/` as four files:

- `summary.md` — the synthesizer's final answer with YAML
  front-matter (sid, models, effort, duration, status, error if
  any)
- `transcript.md` — full role-by-role transcript with tool calls +
  results inline
- `metadata.json` — structured per-role token usage, retry counts,
  exit reason
- `transcript.db` — SQLite sidecar with the full per-role LLM
  message threads (system + user + tool-result messages
  accumulated across iters + the final assistant message). This is
  what makes follow-ups continuous with the parent: the engine
  reloads message threads from this file when reopening a session
  from disk. Schema:
  [`docs/consultants-transcript-db-schema.md`](consultants-transcript-db-schema.md).

> **v1.3 migration note:** The pre-v1.3 form had five separate
> slash commands (`/consultants`, `/consultants--config`,
> `/consultants--list`, `/consultants--show`,
> `/consultants--followup`). Those were collapsed into a single
> dispatcher with subverbs (`ask` default-implicit, `config`,
> `list`, `show`, `followup`) to cut the upfront slash-command
> menu cost. The installer removes the legacy
> `~/.claude/skills/consultants--*` dirs on first v1.3 upgrade run.

---

## When to use it

| Use `/consultants` when… | Use `/get-advice` when… |
|---|---|
| The question benefits from a **specialist split** — a researcher actively grounding in code while a critic challenges the evidence | One model is plenty |
| You want **iterative refinement** — the critic can re-route back to the researcher for more rounds | One conversation is plenty |
| You want the answer to **survive restarts** and be re-readable later via `/consultants show <sid>` | Single-shot is fine |
| You want **multi-model perspective** at `xmedium` / `xhigh` / `xmax` effort tiers — fan out the researcher across 2-N different cloud models and have a meta-critic combine multiple critic verdicts | One model's perspective is enough |
| Wall-clock budget: 1-15 min depending on effort tier | Wall-clock budget: seconds to a minute |
| Question types: architecture audits, refactor risk analysis, release-notes-vs-diff cross-check, design review on a decision that affects multiple files | Validation, sanity-check, recipe review, code review of one function |

`/consultants` is the heavier path. Use [`/get-advice`](get-advice.md)
for one-shot questions; reach for the council when the question
deserves a planner pass and grounded evidence-gathering.

---

## v2 engine — what changed since v1.1

The v1.1 council had four roles wired in a fixed
planner → researcher → critic → synthesizer topology. The v2
engine (post-v1.7.0, all on `dev`) keeps that as the default path
and adds three orthogonal pieces:

**1. Two opt-in roles (default OFF as of 2026-05-18).**

- **`tool_executor`** — splits researcher into PLAN-REPORT mode:
  researcher emits a structured `tool_plan` block, the
  tool_executor lane runs the calls, the researcher fans back in
  REPORT mode against routed `tool_results`. Default OFF because
  the M14 first-real-ask A/B benchmark showed 3× wall time, +43%
  tokens, and **fewer** edge cases caught on grep-shaped questions
  vs the synthesizer-direct path. Keep enabled only for
  slow-tool-budget questions where the synthesizer would otherwise
  re-issue the same five grep calls across nine x-tier lanes — the
  role's actual win condition. Record:
  [`benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md`](../benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md).
- **`coder`** — sandbox-bounded `write_file` role for "change
  these files, here's what they should look like after"
  questions. Planner emits a `coder_tasks` JSON block when
  `requires_code_generation=true`. Caps: 50 KB/file, 1 MB/lane,
  16 files/lane. Model picks matter — see the M11b skill-eval
  rubric at
  [`docs/consultants-skill-eval-protocol.md`](consultants-skill-eval-protocol.md).

Full per-role detail (responsibilities, prompts, planner JSON
contracts, model evidence, shortcomings, when to enable):
[`docs/consultants-roles.md`](consultants-roles.md).

**2. Optional BaseStore-backed cross-session memory (M8 + M14).**

When `[store].enabled = true`, the engine threads a LangGraph
BaseStore (pgvector or sqlite_vec backend) through every
researcher and synthesizer turn. Four canonical namespaces:

| Namespace                | Lifetime         | Default TTL |
|--------------------------|------------------|-------------|
| `(sid, "research")`      | per-session lane | 30 days     |
| `(sid, "tool_results")`  | per-session tool | 24 hours    |
| `("project", project_id)`| per-project     | never       |
| `("user", user_id)`      | user-global      | never       |

M14 ships a hourly daemon sweep that, for expiring research
entries, runs a **Caliber-style distillation pass** (primary
`gemma4:31b-cloud` → fallback `glm-5.1:cloud`) that summarizes
the session's findings into the durable
`("project", project_id)` namespace **before** deleting the
originals. Episodic short-term → semantic long-term. The
research originals are only deleted after a successful
project-namespace write — failed distillation keeps the
originals in place for the next sweep tick.

Defaults flipped on 2026-05-18 (commit `48f1c4e`):
`store.enabled=True`, `backend=sqlite_vec`, TTL+distillation on.
M12 parity holds because `medium` (the default effort) is not in
the M8 `enable_at_efforts` set — the store stays inactive until
you ask for `high` / `max` / x-tier.

**3. `CitationLinter` at the researcher boundary (#204 / #205 / #207).**

Every researcher REPORT (and synthesizer output) passes through
a three-layer verifier before flowing downstream:

1. **Path resolution** — the file must exist under one of the
   discovered allowed roots.
2. **Line bounds** — the cited line range must be within the file.
3. **Symbol match** — if the cite names a function / class /
   method, the symbol text must actually appear at the cited
   line (±1 slack). Backed by the in-process `code_graph`
   `enclosing_symbol_at` query for fast lookup; ast-parse
   fallback for files outside the graph.

Failures are annotated inline as
`[no <claimed> at this line; line is in <actual>]` so the
synthesizer (and the user) can see exactly which cites the
council fabricated. The linter runs at researcher-boundary
(annotations propagate via `peer_findings`) rather than only at
synthesizer-output, so downstream lanes see only verified cites.

**4. May-18 hardening pass (#212 / #215 / #216 / #218).**

A live regression run uncovered four issues in the M14 store
path; all four are fixed and the fixes ship as additive
defaults. None of these change role behavior — they fix the
machinery beneath the store.

- **#212 — silent durable-write hole.** `ProviderBackedStore._do_put`
  used to swallow provider failures from `provider.store(...)`.
  The M14 reaper's critical invariant ("research originals
  only deleted after a successful distillation write to the
  project namespace") was therefore conditional on the
  fallible provider call surfacing. Fix: failures re-raise to
  the caller; reaper catches `DistillationFailed` and skips
  the delete step, originals stay for the next sweep tick.
- **#215 — M14 reaper pacing.** Three configurable knobs so a
  backlog can't fan out into one big synchronous batch that
  saturates the embedder:
  - `store.ttl.jitter_pct = 0.1` — at write time,
    `expires_at = now + ttl * (1 + uniform(-jitter, +jitter))`.
    Spreads cohorts across ±10 % of the nominal TTL so the
    reaper doesn't see N sessions expire on one tick. Critical
    after the default-on flip stamped every existing session
    with the same 30 d expiry within one minute.
  - `store.distillation.max_groups_per_sweep = 5` — caps
    **successful** distillations per tick. Cost-gate skips
    (< `min_entries_per_distillation`) and tool_results
    deletes don't burn the budget; only LLM-driven
    distillations do. Remaining groups roll over to the next
    sweep, originals stay in place.
  - `store.distillation.pace_seconds_between_distillations = 5.0`
    — sleeps between consecutive distillations within one
    tick. Sliced 0.5 s so reaper shutdown stays responsive.
- **#216 — `tool_executor` write amplification.** With
  `tool_executor` enabled, a researcher lane that loops
  PLAN → tool → REPORT N times wrote N different rows to the
  store (one per round, different content_hash). The fix:
  `record_research` now uses a stable per-lane key (`L{lane_idx}`,
  no content hash), and `ProviderBackedStore._do_put` deletes
  the prior provider row on overwrite. One row per
  `(namespace, key)` pair regardless of how many rounds run.
- **#218 — pgvector read-only transaction leak.**
  `expire_before` / `count` / `_search_tables` /
  `_recall_hybrid_unlocked` / `_kg_search_nodes` used to
  return rows without closing the psycopg3 implicit
  transaction. The connection sat ``idle in transaction``
  holding `AccessShareLock`, blocking any concurrent
  `ALTER TABLE` from another connection — which is exactly
  what M14's lazy `ADD COLUMN IF NOT EXISTS expires_at`
  migration is on every researcher session's first store
  call. Fix: `_read_only_finish()` helper called at every
  read-only happy-path exit.

---

## Prerequisites

- An **Ollama backend** reachable from the install host. The
  engine resolves it as /get-advice and the caliber proxy do
  (`claude_hooks/ollama_upstream.py`): `CALIBER_GROUNDING_UPSTREAM`,
  a URL-shaped `OLLAMA_HOST`, `ollama.url` in
  `config/claude-hooks.json` (asked by `install.py`), else
  `http://localhost:11434`. `python -m claude_hooks.ollama_upstream
  --explain` and `scripts/verify_deploy.py` say which applies.
- The `claude-consultants` CLI on PATH. install.py drops it as a
  POSIX-shell wrapper at `~/.local/bin/claude-consultants` (Linux
  / macOS) or `%LOCALAPPDATA%\claude-hooks\bin\claude-consultants[.cmd]`
  (Windows, with User PATH auto-prepended).
- The `claude-hooks-consultants` conda env (Py 3.11). install.py
  creates this on opt-in and pip-installs the LangGraph + LangServe
  dependencies into it. **Conda is required — there is no bare-venv
  fallback.** install.py aborts with a clear message if conda isn't
  installed at the system level.
- A per-OS service unit OR the daemon's smart-start mode (see
  below). install.py walks you through both choices on opt-in.

The five `/consultants*` skills register automatically when the
`claude-hooks-consultants` env is present. On hosts where the env
is missing, the skills are skipped silently — you can still install
the rest of claude-hooks without /consultants.

---

## Service modes

`/consultants` needs a long-lived Python process to drive the
LangGraph state machine and hold warm ChatClients between turns.
You pick how that process is managed at install time:

### Always-on (default, recommended)

A per-OS service unit keeps the engine resident:

- **Linux**: `systemd/claude-hooks-consultants.service`,
  `Type=notify`, `Restart=on-failure`. Bound to `127.0.0.1:38095`.
- **macOS**: `~/Library/LaunchAgents/com.claude-hooks.consultants.plist`.
- **Windows**: scheduled task `claude-hooks-consultants` running
  `python -m consultants.server` on logon.

Steady-state RAM cost: ~250 MB. First-turn latency is sub-second
because Python + LangGraph are already paged in.

### Smart-start (opt-in)

No service unit. The `claude-hooks-daemon` lazily spawns the engine
as a child process on the first `/consultants` request, tracks
idle time, and `SIGTERM`s it after `idle_timeout_seconds` (default
30 min). Auto-respawn on the next request.

Trade-off: zero RAM idle, but you pay a 5-10 s cold start on each
first consultation after a quiet period. Choose this if you
consult rarely or run on a memory-constrained host.

Switch modes any time:

```
claude-consultants config set-service-mode always-on
# or
claude-consultants config set-service-mode smart-start
```

The CLI prints an exact follow-up command (re-run install.py to
install/uninstall the service unit, then restart the daemon).

**Which file owns the mode.** `[service].mode` in
`~/.claude/consultants-config.toml` is the single source of truth —
the engine reads it, and `set-service-mode` (and the `/consultants
config` menu) writes it. `hooks.consultants.smart_start.enabled` in
`config/claude-hooks.json` is a *mirror* install.py keeps for its own
task-registration and restart logic; you never edit it by hand. Every
install run reconciles the mirror to the TOML before it does anything
else, including on a `--non-interactive` deploy and on a run where you
decline the "Refresh /consultants engine deps?" prompt. If the two ever
disagree the installer prints a `[drift]` line saying which value it
adopted.

Before 2026-08-01 the installer resolved the mode from the mirror and
never read the TOML, so a mode set with `set-service-mode` was reverted
by the next deploy that got past the refresh prompt — pandorum ran
smart-start for two months with a config file that said `always-on`.

---

## Effort tiers

Effort caps the budget — researcher rounds, critic re-routes,
multi-model fan-out — that the council is allowed to spend. Eight
tiers, four "base" and four "x-prefix":

| Tier | Topology | Researcher rounds | Critic re-routes | Multi-model fan-out |
|---|---|---|---|---|
| `low` | planner → researcher → synthesizer | ≤1 | _no critic_ | none |
| `medium` *(default)* | full council | ≤1 | ≤1 | none |
| `high` | full council | ≤3 | ≤2 | none |
| `max` | full council | uncapped | uncapped | none |
| `xmedium` | full council | ≤1 | ≤1 | researcher across primary + extras |
| `xhigh` | full council | ≤3 | ≤2 | researcher across primary + extras |
| `xmax` | full council | uncapped | uncapped | researcher AND critic across primary + extras + meta-critic combine |

The **x-prefix tiers** activate multi-model fan-out:

- **researcher fan-out** (xmedium / xhigh / xmax): the planner
  emits N×M Sends — N plan-items × M models (primary + extras) —
  so each researcher lane runs a different model in parallel. The
  synthesizer sees the union of their reports.
- **critic fan-out + meta-critic combine** (xmax only): the
  council also runs C parallel critics across `critic.extra_models`,
  then a meta-critic synthesizes the C verdicts into one consensus
  decision. Critic identities are anonymized in the meta-critic
  prompt ("Critic 1", "Critic 2", …) — the audit map back to
  models lives in `transcript.db`'s `events.model` column.

To activate fan-out you must (a) set the effort tier to an
x-prefix tier AND (b) configure `extra_models` for the researcher
(or critic at xmax). Either alone is silent.

```
claude-consultants config set-role researcher --add-model glm-5.1:cloud
claude-consultants config set-effort xhigh
```

Every base tier silently ignores `extra_models` — the foot-gun
guard. So an `xhigh` config with no extras runs a single-model
researcher; a `medium` config with extras runs a single-model
researcher anyway.

### Concurrency — how many cloud calls a consult has in flight

Researcher lanes run in parallel, one cloud connection each. An Ollama
Pro account allows **3 concurrent connections in total**, and the
claude-hooks hooks already hold one. Past that, calls queue on the
account: they get slow, and then they time out. So the lane cap
(`FANOUT_MAX_LANES`) defaults to **2**. Plan items beyond it are folded
into the two lanes rather than dropped.

The cap counts plan-item lanes, not calls. At an **x-tier** each lane
runs once per model (primary + `extra_models`), so the calls in flight
are *lanes × models*. With 2 lanes and one extra that is 4, already over
a Pro account's budget. At xmax the critic fan-out adds its own. Keep
`extra_models` short on a Pro account, or use base tiers for work that
must not queue.

`CONSULTANTS_FANOUT_MAX_LANES` overrides the cap for one engine
process: higher for an account with more connections, `1` to serialize
a benchmark. It is read when the engine starts, so restart the service
after changing it.

---

### Run-time limits — deadline, stall detection, tool budget

Until 2026-09-30 none of these was active. Each one read
`state["runtime_control"]`, nothing seeded that record, and every
reader treats "absent" as "not configured". Both runners now seed it at
session start (`runner._seed_runtime_control`).

- **Deadline.** Hard deadline = the per-effort soft target × 3 (× 4 for
  xauto), plus a term for each extra fan-out model
  (`control.TIMING_BUDGETS`). That gives 20 min at low / medium, 60 min
  at high / xhigh and 90 min at max / xmax. The values are set above
  the p90 of 279 completed councils: medium p90 9.3 min, high 32.2,
  xhigh 41.6. Passing the deadline aborts nothing. It refuses further
  research rounds (`route_after_critic`), so the run goes straight to
  the synthesizer.
- **Stall detection** (researcher calls). If no token, reasoning chunk
  or tool call arrives within the stall threshold, the call is retried
  once. The threshold is the benchmark's per-model value, floored at
  120 s, or 300 s for a model that was never measured. A per-call hard
  cap comes from production latency (`stall_defaults.
  PRODUCTION_HARD_CAPS_BY_MODEL`: 3 × the p99 of 6,055 successful
  calls, clamped to 5–60 min). The bench's caps were sized on toy
  questions and sat below real councils' slow tail. Setting `stall_threshold_s` or
  `per_lane_hard_s` through `POST /control` overrides both.
- **Tool-loop budget.** Every iteration of a researcher or tooled-role
  loop is re-planned before it is sent. `num_predict` is sized from
  the history as it stands, and a history that has outgrown the window
  is compacted first, the same way a single-shot call is. Compaction
  never keeps a `tool` result whose calling assistant message it
  dropped.
- **Shared read cache.** Within one run, `survey_project`, `list_files`,
  `read_file`, `glob` and `grep` results are shared across lanes
  (`consultants/server/tool_cache.py`):
  - identical concurrent calls run once;
  - `read_file` is keyed on the file's size and mtime;
  - any effectful tool clears the cache;
  - errors are never kept.

  A follow-up starts with an empty cache.

**Tool turns of the other roles.** A planner, critic, meta-critic,
synthesizer or adversary with tools gets 3 tool turns and a fourth to
answer (`ROLE_TOOL_MAX_ITERATIONS` / `ROLE_TOOL_FORCE_ANSWER_AFTER` in
`consultants/engine/council.py`); a critic with the shell gets 10 more.
At the limit the role is asked for its own answer — the plan, the
`DECISION:` verdict, the final answer (`ROLE_DELIVERABLES`) — with
tools and thinking off. In recorded councils up to 2026-10-22 the planner
used all three turns in ~90% of runs on every model; the critic in 17%
of gemma4 runs and 86% on other models; the synthesizer never on gemma4
and in 61% on others. `CONSULTANTS_ROLE_TOOL_TURNS=N` gives these roles
N tool turns for one engine process — the measurement arm for changing
the default. It is read when the engine starts.
`CONSULTANTS_FORCED_THINK=graceful` keeps the role's own thinking on that
last call when the role ran out of turns, had its tools taken away or was
wrapped up (`LoopConfig.forced_think`, `GRACEFUL_STOPS`); a loop a guard
ended (reasoning loop, repeated call, mistakes, struggle) always answers
with thinking off. It is the A/B arm for the think-off default.

### Waiting on a run, and being woken by it

One waiter: `consult --wait`, `follow-up --wait` or `claude-consultants wait
<sid>`, run in the background. It exits 0 with the result, 1 on a failed or
cancelled run, and **10 while the run waits on the caller**, with one JSON
object naming `reason` (`adversary_checkpoint` / `tool_approval` / `paused` /
`pause_not_taking_effect`), `deadline_ts`, `on_timeout`, `answer` (the verb)
and `rewait`. `--wait-until terminal` returns only at the end (for callers
that cannot answer: the Workflow driver and the bench); `--wait-until
any-change` also returns, exit 11, on every progress change. The reading is
`consultants/attention.py`, shared with the engine.

The engine pushes as well (`consultants/server/attention_push.py`):
`consult` / `follow-up` send `notify` — the calling session's Claude Code
inbox socket (`CLAUDE_CODE_MESSAGING_SOCKET`), its token, the session id
and host — kept in the in-flight record (user-only file) so a resumed run
still has it. One watcher thread per run reads its status every 5 s and
posts once per distinct attention state, once per tool running 10+ min
(`slow_tool` guard events), and once at the end, as Claude Code's own
injection format (an auth line, then `{"type":"user",...}`). An idle
session starts a turn with it; Claude Code labels it as another session's
message, so it can never answer a permission prompt. On another host, or
when the socket does not answer, it is a priority-1 mail to the alias the
session registered. `--no-push` opts out. Background: backup_models #2414,
csl-2026-11-27-0656-503b idle 20 min at the checkpoint.

### Engine restarts — councils are suspended and resumed

Since 2026-10-01 an engine restart (deploy, `systemctl restart`, crash)
no longer loses the councils in flight.

- **Durable checkpoint.** Every run checkpoints to
  `<cwd>/.claude-hooks/consultants/<sid>/checkpoints.db`. The default
  `[checkpointer] backend = "sqlite"` does this; `postgres` is used with
  a `url`. If the durable saver can't be opened, the run falls back to
  the in-memory one and logs that it won't survive a restart.
- **In-flight index.** Each run is recorded in
  `~/.claude/consultants-inflight.json` when it is submitted. The record
  is the request that started it, so a runner can be rebuilt from it.
  The record is dropped when the run finishes, and a finished run's
  checkpoint is deleted with it. A run parked for human review keeps its
  checkpoint, because `/resume` continues from it.
- **Shutdown.** On SIGTERM every running council is asked to suspend.
  Nodes that haven't started stop at the gate (`RunSuspended`). A node
  that is mid-LLM-call finishes it first. The engine waits up to
  `CONSULTANTS_SHUTDOWN_GRACE_S` seconds (default 60). This must stay
  below systemd's `TimeoutStopSec`, which defaults to 90 s. A run still
  inside a node after the grace is marked `interrupted`, and the process
  exits without joining it.
- **Startup.** Every record left in the index is resumed under its own
  sid. Parallel lanes that had finished are saved in the checkpoint and
  are not run again; only the unfinished ones re-run. A crash (no
  graceful shutdown) resumes the same way, from the last completed step.
  A follow-up is resumed with its parent loaded from disk. A council
  already resumed `MAX_RESUMES` (3) times is given up and marked
  `failed`, so a run that crashes the engine can't put it into a crash
  loop.
- **Clients.** `claude-consultants … --wait` rides out an unreachable
  engine for up to 5 min and keeps polling. `suspended` is not a
  terminal status.

The adversary checkpoint and pauses don't hold a shutdown. A council
parked at the adversary checkpoint gets its window again after the
resume.

## Running a consultation

In a Claude Code prompt:

```
/consultants validate the v1.1.0 release notes against the
v1.0.3..HEAD diff. I want concrete entries we forgot to mention,
plus a yes/no on whether the SemVer bump is appropriate.
```

What happens:

1. The skill reads config via `claude-consultants config show`.
2. It builds a framing message (your question + project context +
   what "good" looks like + where to look) and starts the council:

   ```
   claude-consultants consult --message "<framing>" --cwd "$(pwd)"
   ```

   Returns `{"sid": "csl-2026-05-08-...", "status": "running",
   "status_url": "..."}`.

3. Claude polls status every ~10 s and surfaces per-role
   transitions to you ("planner: done; researcher: 2 tool calls so
   far; critic: ready; synthesizer: drafting"). You can keep
   working on other things — the council runs in the background.

4. On `status: completed`, Claude fetches `result <sid>` and
   prints the synthesizer's `summary_markdown` verbatim with a
   footer:

   ```
   sid: csl-2026-... · effort: medium · duration: 4m 12s ·
   models: planner=gemma4:31b-cloud researcher=gemma4:31b-cloud
   critic=glm-5.1:cloud synthesizer=gemma4:31b-cloud
   ```

5. Re-read any past consultation later with
   `/consultants show <sid>` (no engine call — reads `summary.md`
   from disk).

To override effort for a single consultation (e.g. force xhigh on
a particularly cross-cutting question without changing the default):

```
/consultants --effort xhigh <your question>
```

**Blocking mode (`--wait`).** The CLI is async by default — `consult`
returns a `sid` you poll. For scripts and Workflows that just want the
final answer in one call, pass `--wait`:

```
claude-consultants consult --message "<framing>" --cwd "$(pwd)" --wait
```

`--wait` polls the run to a terminal status and then prints the
**result** (same JSON shape as `result <sid>`) instead of the initial
run record — `{"ok": true, "summary_markdown": "...", ...}` on success,
`{"ok": false, "status": "failed", ...}` (exit 1) otherwise. Tune the
cadence with `--poll-interval <s>` (default 2.0) and bound the client
wait with `--wait-timeout <s>` (default 0 = wait indefinitely; a
positive cap aborts the *wait* only — the run keeps going server-side).
This is the verb the Workflow driver builds on (see **Adversarial
review** below).

### Pre-flight — the run refuses if it can't read the files

Before a single token is spent, the engine extracts every `path.ext`
and `path.ext:line` the question names and checks each against the
session's allowed roots (`--cwd` plus every `--add-dir`). Three
outcomes:

| Verdict | When | Effect |
|---|---|---|
| readable | resolves under some root | run proceeds |
| creatable | file missing, its directory resolves | run proceeds ("write me `pkg/new.py`" must not be blocked) |
| unreachable | neither the file nor its directory resolves | counted |

The run is **refused** only when the question names paths and *none*
of them are readable — the wrong-roots signature. A minority of
unreachable paths logs a warning and continues, because one bad path
among good ones is a typo, not a misconfigured sandbox. The refusal
is immediate, costs nothing, and names the paths, the roots that were
searched, and the fix:

```
pre-flight refused: none of the 3 file(s) this question names are
readable under the session's allowed roots.
Unreachable: eval/scorers.py, a2at/tools_dataset.py, netconfig/generate.py
Roots searched:
  - /srv/.../backup_models
Nothing was spent. Either the roots are wrong — put the subject repo
in --cwd and pass secondary trees with --add-dir — or every path named
is one that doesn't exist yet, in which case create the directory (or
name one file that does exist) and re-run.
```

The second reading is the known conservative case: a greenfield ask
that names *only* files under a directory that doesn't exist yet
(`mypkg/__init__.py`, `mypkg/core.py`) looks identical to wrong roots.
Naming one existing file — which such a question almost always does,
if only as the pattern to follow — clears it. So does the explicit
override:

```
claude-consultants consult --skip-preflight --message "…"
claude-consultants follow-up <sid> --skip-preflight --message "…"
```

The skip is logged as a warning on the engine, not applied silently:
someone reading a run full of `[unverified]` cites has to be able to
tell "the guard was off" from "the guard passed". It is a cost guard,
not a security boundary — the tool sandbox still confines every read
to the allowed roots either way.

### Cancel and pause actually stop the run

`POST /cancel` (`claude-consultants cancel <sid>`) and `POST /interrupt`
(`pause`) took effect on 2026-08-02. Before that they set a flag on
`runtime_control` that nothing read — and simply teaching a node to read
it would not have worked either, which is the part worth knowing:

> A graph already inside `invoke` carries its channel values in memory
> through the superstep. `update_state` writes a checkpoint the running
> invocation never re-reads. A node consulting
> `runtime_control.cancel_requested` would have seen `False` for the
> whole run.

So the control travels **out-of-band**, on a `RunControl` object on the
SessionState that the node gate reads directly — the same shape as the
adversary ack and the tool-approval broker, the two cross-thread
controls that already worked. The gate is installed at
`build_council_graph`'s single `_wrap` choke point, so every node has it
and a node added later cannot forget it.

| | cancel | pause |
|---|---|---|
| effect | remaining nodes skip; graph drains to END | next node to enter parks |
| granularity | whole run | one node's worker thread — x-tier siblings keep running |
| on timeout | n/a | **resumes** |
| release | — | `resume` (mode `pause_release`) |

**A cancelled run has no synthesized answer.** The synthesizer is a node
like any other, and running it would be spending after you said stop.
Terminal status is `cancelled`, not `completed`, and partial state is
kept unless you pass `--discard-partial`. "Stop and synthesize what you
have" is the other verb, `wrap-up` (below).

### Wrap-up: stop and answer with what you have

`POST /v1/consult/{sid}/wrap-up` (`claude-consultants wrap-up <sid>`)
is the graceful stop (plan D9). It rides the same out-of-band
`RunControl` (`request_wrap_up()`), and nothing raises:

- a researcher, tool_executor or coder loop already running asks
  `LoopConfig.wrap_up_check` before each turn and ends on one tool-less
  report (`WRAP_UP_FINAL`, `_stop_reason = wrap_up`); a coder starts no
  fallback model;
- the gate skips work not yet started (`wrap_up_skips()`: planner,
  critic, meta-critic, escalator, adversary, tool_executor and coder
  lanes, and any researcher that is not a REPORT re-entry holding its
  round's tool results); each skip is a `node_wrap_up_skipped` event;
- the routers send the run straight to the synthesizer, which is told
  its research is partial (`WRAP_UP_SYNTHESIS_NOTE`);
- the result carries `partial` (`reason`, `requested_by`,
  `requested_at`, `skipped_roles`) and `summary.md` says
  `partial: wrap_up`.

It is refused (409) on a cancelled run and a no-op on one not running.
Cancel arriving after a wrap-up still wins. A wrap-up survives an engine
restart: the route writes it into the run's in-flight record (`wrap_up`:
reason and time), and the next engine resumes the council already
wrapping up — its result still says who asked and when.

### retry-lanes: run the failed lanes again

`POST /v1/consult/{sid}/retry-lanes` (`claude-consultants retry-lanes
<sid> [--lanes 1,3]`) is the other half of plan D9. A lane whose
first-round exit (D7) failed with `infra`, `model_missing` or
`context_overflow` failed for a reason the question did not cause;
`consultants/engine/retry_lanes.py` finds them (`failed_lanes`), rebuilds
what each was asked the way the planner fan-out did (lane `i` is plan
group `i // n_models` on model `i % n_models`, `retry_specs`), and the
route starts a child session through the follow-up machinery with
`runner_input["retry_lanes"]`. `build_follow_up_graph(retry_lanes=)`
fans those lanes out from START; the researcher state is seeded with the
parent's surviving reports (`surviving_reports` drops the tombstones),
and the synthesizer answers the parent's question afresh, not as a
follow-up turn. The retry is a consultancy child but does not count
against `max_followups`; it survives an engine restart (the in-flight
record carries `retry_lanes`).

Limits: only first-round lanes (a critic re-route's lane was asked the
critic's gaps, which are not stored); the groups and models are rebuilt
from today's `FANOUT_MAX_LANES` and config, so a change between the run
and the retry moves lanes — the response lists exactly what it runs.

**xauto does it on its own, once.** On an xauto run
(`[runtime] xauto_retry_infra_lanes`, default on;
`claude-consultants config set-xauto-retry on|off`) a `lane_retry` node
sits between the first research round and the critic. It reads this
session's D7 rows (the recorder commits each), so it picks lanes by the
same rule — but only `infra`: a missing model or an overflow would fail
the same way again inside the same run. The lanes are rebuilt by the
same `retry_specs` and sent with the same `Send` as the child above
(`graph._retry_lane_send`), come back through the node, and the run goes
on to the critic with their reports beside the tombstones. Once per run:
a lane that fails again stays failed. A retry is not a research round —
the node takes back the rounds the retried lanes add, so the critic's
re-route budget is unchanged. Not done when the run is wrapping up,
cancelled or past its deadline, and never on another tier (the node is
not wired). Each retry is a `lane_retry` row in `runtime_events`. Not
with `tool_executor` lanes, where the researcher routes itself.

**Per-lane model escalation.** With `[escalation] expert_model` set
(`claude-consultants config set-escalation --model <tag|@endpoint/model>
[--max N]`; empty, the default, is off and leaves the graph unchanged),
the same node also hands a first-round lane to the expert model when a
guard ended it (`struggle`, `loop_guard`, `mistake_limit`,
`reasoning_loop`) or it failed on its task (`task_error`,
`context_overflow`, `tool_call_unparsable`, `model_missing`) — never for
`infra`, which the same model on a working server fixes. The rerun gets
the lane's plan item led by a brief (`retry_lanes.attempt_brief`): why
the attempt ended and its last calls, failed ones marked, read from this
session's `tool_call` rows — never its transcript. At most
`max_per_council` lanes (default 2), once each, a lane already on the
expert skipped; any tier, as the harness decides. Each pass is a
`lane_escalation` row in `runtime_events` naming the lane, both models
and the reason. The researcher's client gets the expert added to its
models so an `@endpoint` expert routes.

**Routers must not loop on a stopped run.** A skipped node writes
nothing, so a router that reads its last verdict (a critic's "needs more
research", an unconsumed tool plan) would send the run back round the
same skipped nodes. Before D9 this is what a cancel during a critic
asking for more research did: about 2 s of spinning to LangGraph's
recursion limit, then `graph crashed` instead of `cancelled`. The
critic, tool and coder routers now go to the synthesizer whenever the
run is wrapping up or cancelled (`_stopping()` in
`consultants/engine/graph.py`).

**Cancel skips, it never raises.** An exception would abort the stream
mid-superstep and lose exactly the partial state `--keep-partial` exists
to preserve.

**Pause resumes on timeout; a tool approval denies on timeout.** The
opposite defaults are deliberate. An unanswered spend approval must not
authorize spend. An unanswered pause has already spent everything up to
that point, and abandoning the run would waste it — so the safe default
is to carry on, after `DEFAULT_PAUSE_TIMEOUT_S` (1800 s).

`resume` picks its mode server-side from what is actually parked:
`pause_release`, `adversary_ack`, both (`pause_release+adversary_ack`),
or `scheduled` for a real LangGraph interrupt. Everything but
`scheduled` avoids re-entering the graph — the runner still owns the
stream, and re-invoking would double-resume a live invocation. A pause
is checked first and both are released when both are set:
`_adversary_checkpoint_active` spans the whole runner-owned window, so
it can still be set long after the checkpoint was acked, and testing it
first swallowed the pause release entirely.

The pause deadline is measured from when the pause was **requested**,
not from when a node reaches the gate — a node can enter minutes later
(the checkpoint above will do it), and restarting the clock at park time
would leave a node blocked past the `pause_deadline_ts` that `status` is
already advertising.

`status` grows `cancel_requested` / `paused` (with `pause_deadline_ts`
and the parked roles) only once something has been requested, so an
untouched run's payload is unchanged.

**`pause_state` says whether anything has actually stopped.** `paused:
true` on its own conflated two situations that could not be more
different to a caller waiting on one:

| `pause_state` | meaning |
|---|---|
| `pending` | the request is registered; the next node to *enter* will take it. Nothing has stopped yet. |
| `parked` | a node is blocked right now — `paused_roles` names it. |

A pause takes effect at a node boundary, so `pending` is normal for a
few seconds while a node finishes its current call. It is *not* normal
for half an hour — and when the runner is sitting in one of its own
waits, no node enters at all. `pause_blocked_by` names that wait rather
than leaving you to infer it:

```json
{"paused": true, "pause_state": "pending",
 "pause_blocked_by": [{"what": "adversary_checkpoint",
                       "deadline_ts": 1785662684.0,
                       "clears_with": "adversary-ack (or resume, which does both)"}],
 "pause_note": "the pause is registered but no node can reach it while adversary_checkpoint is outstanding"}
```

Two waits can hold it: the **adversary checkpoint** (up to 30 minutes
before the synthesizer) and a **parked `ask_human` tool approval**. Both
are reported, with the verb that clears each. `pause_blocked_by: null`
means nothing is holding the runner — a node is simply mid-call and will
hit the gate when it finishes.

The same fields come back from `POST /interrupt` itself, at the moment
the caller is looking, because `{"ok": true}` alone reads as "the run
has stopped" when it has not. `resume` releases the pause and the
checkpoint together and reports `pause_release+adversary_ack`; `cancel`
cuts through either.

### Relative paths reach every root, not just `--cwd`

The file tools resolve a relative path against the primary `--cwd`
first and, only if nothing exists there, against each `--add-dir` root
in configuration order. `glob` fans out the same way. Hits under
`--cwd` render cwd-relative as before; hits under an extra root render
absolute, which is the handle `read_file` needs.

This closes an asymmetry that cost a full run. Before, a relative path
was joined to `--cwd` and nowhere else, so an `--add-dir` root was
reachable only by an absolute path the model didn't have — while the
citation linter, which always searched every root, resolved the same
path fine. A question naming `eval/scorers.py:600` would pass
pre-flight (the file *is* readable under some root), then have every
`read_file` and `glob` come back empty, and the council would
confidently report the file absent. When a relative path is missing
everywhere, the error now names the roots it tried, so "doesn't exist"
and "not under any root I can see" stop reading the same.

Where a relative path exists under more than one root, the primary
`--cwd` wins and extra roots break ties in the order they were passed
— deterministic, and unchanged for the single-root case.

This exists because a council that cannot see its subject does not
fail. It answers confidently from nothing, and the only tell is a wall
of `[unverified — file not found]` annotations at the very end — 55
minutes of cloud inference later, in the case that prompted it.

The same check runs on every follow-up: a follow-up can name files the
original never did, and can add roots of its own.

---

## Follow-ups — the v1.1 headline feature

`/consultants followup` runs a **continuous** consultation that
reuses the parent's per-role LLM message history. The planner /
researcher / critic / synthesizer each pick up exactly where they
left off — the follow-up's answer is continuous with the parent's,
the way turn N+1 of a warm chat would be. This is materially
different from running `/consultants` again with a related
question (which builds a fresh thread from scratch).

How it works:

1. The engine looks up the parent_sid's `_role_messages` — either
   warm in memory (if the engine still has the session loaded) or
   reconstructed from `transcript.db` by `load_role_messages` (if
   closed / evicted).
2. Each role's `prior_messages` is fed in as the context base. The
   follow-up question is appended as the next `user` message.
3. The follow-up runs through a **shortened graph** (researcher +
   synthesizer; critic optional based on the follow-up's effort)
   and emits its own session under
   `.claude-hooks/consultants/<new_sid>/` with `parent_sid` recorded
   in metadata.

Usage:

```
/consultants followup <question>
/consultants followup csl-2026-... <question>
```

Without an explicit sid, the skill defaults to the **most recent
session of any status** in the project. When the most recent is
`failed` (cloud flap mid-synthesizer), the skill surfaces that
explicitly and offers two paths:

- **Chain off the failed sid** *(recommended)* — researcher +
  critic threads inherit from the failed session's `transcript.db`,
  so the synthesizer composes with prior research warm. Cost is
  one synthesizer call, not a council re-run. Pairs with the
  v1.1 synthesizer fallback chain (below) for the cheapest
  recovery.
- **Chain off the failed sid's parent_sid** — start over from the
  known-good consultation upstream of the failure. Use this when
  the failed session's research was thin / wrong and you want a
  fresh angle on the original question.

Chains are fine — a follow-up's sid can be the parent of another
follow-up, and so on. Each link inherits all prior turns from the
same role thread.

---

## Review loop — consultancy status + bounded auto-followup

Mirroring `/get-advice`'s discuss-until-satisfied flow, after a council
answer the skill **reviews** it rather than accepting the first result
blindly. The mechanism is an engine-owned status machine layered above
the per-run `status` (`running | completed | failed`):

- A *council run* is one LangGraph invocation (one sid).
- A *consultancy* is the whole chain rooted at the first `ask`
  (`root_sid`); followups are children. Its **`consultancy_status`**
  advances:

  ```
  in_progress ──(council done)──► ready_to_review ──accept──► accepted (terminal)
       ▲                                │
       └──── followup (under cap) ──────┤
                                        └── followup at cap ──► awaiting_approval
                                               (user yes + --allow-extra) ──► in_progress
  ```

The status is persisted to `consultancy.json` in the **root** session
dir (`.claude-hooks/consultants/<root_sid>/consultancy.json`):

```json
{"root_sid": "csl-…", "status": "ready_to_review", "followup_count": 1,
 "max_followups": 4, "extra_granted": 0, "effective_cap": 4,
 "child_sids": ["csl-…"], "updated_at": 1748352000.0}
```

It is engine-owned, queryable (the `consultancy` block rides every
`status` / `result` / `state` / `follow-up` response), and survives idle
reap, daemon restart, and context compaction — so the skill resumes the
loop correctly after a compact by reading `status <root_sid>` first.

**The loop** (driven by the skill, like `/get-advice`): when the council
finishes (`ready_to_review`), Claude critiques the answer and either

- **accepts** it — `claude-consultants accept <sid>` → `accepted`
  (terminal); or
- **auto-issues a focused follow-up** (with a one-line rationale) and
  loops, **up to `max_followups`** (default 4).

**The cap.** The engine enforces `max_followups` server-side: a follow-up
past the cap is refused with a structured
`{"ok": false, "reason": "followup_limit_reached", …}` (HTTP 200) and the
consultancy flips to `awaiting_approval`. The skill then stops and asks
the user, presenting the remaining concern + why another round helps. On
approval the skill re-issues the follow-up with `--allow-extra N`
(`--force` = the configured default), which raises the cap by `N` for
**this consultancy only** — no persisted config change. `--allow-extra`
is also the escape hatch for non-Claude-Code/scripted callers.

**Configuration** (both flat / effort-independent; skill menu + CLI):

```
claude-consultants config set-max-followups 4   # auto-followup cap (>= 0)
claude-consultants config set-allow-extra 1      # per-approval grant (>= 1)
```

or via `/consultants config` → **Followup limit**. Both surface in
`config show` (`max_followups`, `allow_extra`).

---

## Adversarial review (checkpoint · role · critic dial · verify budget)

Four independent, **default-OFF** mechanisms for hardening a council
answer against the *wrong-but-plausible* failure mode. Each pays off on
high-stakes questions (architecture calls, correctness/security claims)
and adds noise on lookups — so they ship off and you opt in per project
via `/consultants config` → **Adversary / verify budget** (or the
`claude-consultants config set-*` verbs). All four preserve M12 cohort-2
parity when off, and none of them touch the Phase 9/10 researcher
fan-out.

### Adversary checkpoint — an engine pause for an assistant-authored challenge

When `adversary_checkpoint` is ON, the council **pauses just before
synthesis**, emits an `awaiting_adversary` SSE event, and waits for the
assistant to inject a bespoke red-team brief — then resumes. It
auto-proceeds after a timeout (default **600 s**) so a lost SSE / missed
poll never hangs the run.

```
                      ┌───────────── adversary_checkpoint = ON ─────────────┐
   …critic ──► (pre-synthesis boundary)                                     │
                      │  emit awaiting_adversary{deadline_ts, self_confidence}
                      │  record to runtime_events (Last-Event-ID replayable)│
                      ▼                                                      │
              ┌── wait for EITHER ──┐                                        │
              │                     │                                        │
   adversary-ack / resume      deadline passes (≤ timeout)                   │
   (+ optional inject brief)         │                                       │
              │                     │                                        │
              ▼                     ▼                                        │
        resume with brief     auto-resume (today's default behavior)        │
              └─────────► synthesizer ◄──────────┘                          │
                      └──────────────────────────────────────────────────────┘
```

The runner is the **sole resumer** (a deadline-bounded park-poll), so
there's no double-resume race with `POST /resume`. The assistant reacts
by subscribing to `events`, reading `state` (each lane's
`research_previews` and the `critique`), `inject`-ing the brief, and
`adversary-ack`-ing — see the SKILL's **Dynamic adversary** subsection.

An inject binds. Every role is told so in its prompt, and the final answer
is audited against each one (each item of a numbered list counts as one, and
a clean audit is one model's reading, not proof) (`synthesizer:directive-audit`): a violation gets
one re-ask, and what the delivered answer still breaks, or what could not be
checked, is listed under `## Operator directives not met`. A fact stated in
an inject is not thereby verified.

Where a checkpoint brief goes (the inject reply's `routed`):

| brief for | round left | routed | what runs |
|---|---|---|---|
| researcher / critic | yes | `rewound_to_researcher` | one more research pass, the critic after it |
| researcher / critic | no, first such brief | `rewound_extra_round` | the cap is raised by exactly one, once per council, and the run rewinds |
| researcher / critic | no | `best_effort_cap_reached` | nothing re-runs; the synthesizer reads it |
| synthesizer / any | — | `in_place` | the synthesizer reads it |

Every brief also reaches the synthesizer, labelled with the role it
named — the synthesizer is the only node certain to run from the
checkpoint. (Until 2026-10-18 a critic brief there said `in_place` and
reached no prompt, and a researcher brief with the cap spent reached
none either.)

**What a rewind runs.** The run re-enters at the graph's `rewind` node,
not at `START` (which leads to the planner). From there one research
pass runs on the existing plan, with every report so far and the brief.
On an x-tier it fans out one lane per council model (lane ids from 100),
otherwise it is one full-state pass like a critic reroute. Then the
researcher's own edges run, so the critic follows on high/max. A
researcher brief also gets a labelled critic copy when a rewind will
run, so the critic can judge whether the new reports checked it. Every
fan-out `Send` carries `additional_context`; before this, no fanned-out
lane ever saw an injected brief. (Council csl-2026-10-18-1120-95ce
reported `rewound_extra_round`, then re-planned from scratch, and the
brief was in 0 of 226 prompts.)

**The findings ledger** (`claude_hooks/findings/`, plan
[`PLAN-council-memory.md`](PLAN-council-memory.md), M1). Councils
started cold and lost what they found; the ledger is the project's
memory of claims about the code and what was decided about them. One
Markdown file per finding under `<project>/.claude-hooks/findings/`
(ids `<task prefix>f-<n>`, e.g. `chf-3`), with `Claim`, `Reproduce`,
`Evidence` (newest first), `Decision` and `Log`. A new claim that
restates an existing finding (same file within 40 lines and shared
words, or mostly the same words where neither names a place) adds
evidence to it instead of a new file. Statuses: `candidate` (a council
said so), then `confirmed` / `refuted` / `by_design` / `fixed`, set
**only** by `--by user` or `--by assistant`, always with a reason, and
`fixed` with the commit; `reopen` returns one to `candidate` the same
way. Nothing the council runs can settle. Tools: `finding-list`,
`-show`, `-record`, `-settle`, `-reopen`, `-note` on both memory
servers (off with `hooks.findings.enabled: false`), and
`claude-consultants findings list|show|settle|reopen|note`.

The council uses it (M2, `consultants/engine/memory.py`). The planner,
critic, meta-critic and synthesizer get **KNOWN FINDINGS**: the ledger
entries relevant to the question (shared place first, then shared
words, up to 12), each with its decision and what that role should do —
the planner re-verifies a confirmed one with its reproduction instead of
spending a lane rediscovering it, the critic may challenge a `by_design`
one only with a run that contradicts the recorded reason, the
synthesizer tags each ranked item `(known: <id>)` or `(new)`. With no
ledger the prompts are byte-identical. On a run with the shell, the
final answer's ranked items and matrix rows that cite a run that reached
the code are recorded as candidates (or as evidence on the finding they
restate, the council id added). The `/consultants` review loop lists
the new candidates and asks the user to settle them.

**The evidence bar** (`consultants/engine/evidence.py`). Prompts were not
enough, so on a run with the shell:

- A critic or meta-critic `ready` is held at `needs_more_research`, with
  a `[harness]` note, when it says the tests were not run, **or** when
  the record shows no command the lanes ran that reached the code (run
  4: ready was read off reports none of whose runs had loaded). An
  unreadable `transcript.db` decides nothing. The round caps still
  bound the loop.
- The synthesizer, the critic and the meta-critic get **COMMANDS THE
  LANES RAN**, built from `transcript.db`. Only these were executed,
  whatever the reports say. Each command has an id (`C1`, `C2`, …).
  Each distinct test or probe run (a test runner, or code run with
  `node` / `bun` / `python` …) that **reached the code** is shown with
  what the test printed and the runner's summary. Run 3's best finding
  sat in the log lines of an "11 passed" run, below a tail that kept
  only the count. A run that never got to the code (a config that does
  not load, a missing module, a bad `cd`) is listed on one line with
  its first error. It is not evidence. Other commands are one line each.
  The critic is told to check every "verified" claim against that
  lane's own runs.
- The synthesizer's answer is audited in code (`audit_answer()`). Three
  things are checked:
  - **A ranked defect must cite a run that shows it** (`(C41)`). Items
    are table rows and top-level list items under a defect / finding /
    issue heading. A defect that was only read goes under `## Read, not
    run` and is never ranked.
  - **Every run that reached the code must be cited somewhere**, or
    listed under `## Dropped` with a reason. Ranges count (`C3–C9`).
  - **There must be an `Unverified` section**, even an empty one. This
    also applies when a checkpoint brief exists.

  An answer that fails gets one re-ask naming exactly what is owed
  (`revision_note()`). Whatever the revision still owes is enforced by
  `enforce()`:
  - unbacked ranked items move to `Unverified` with a harness note;
  - runs the answer never mentions are listed under `## Dropped by
    omission`;
  - an answer with no section gets the stub.

  Then **the claim audit** (`_claim_audit()`, calls recorded as
  `synthesizer:audit`, thinking off). Citing a run is not the run
  showing it: run 4's #2 cited a run that reached the code and passed
  the audit above, but its output did not show the defect. The auditor
  gets a fresh conversation with only `CLAIM_AUDIT_SYSTEM`: RUN OUTPUTS,
  each cited run once with its **whole** output (`commands_ran()` keeps
  it as `output`; the shell already bounds it at 20,000 characters),
  then each ranked item (up to 12) and matrix cell (up to 40) naming
  the runs it cites (up to 6). Run 6 rendered a run under every claim
  citing it and cut each copy at 1,500 characters. When the outputs do
  not fit one call — `AUDIT_WINDOW_SHARE` (0.6) of the window
  `resolve_window()` gives — `claim_audit_batches()` splits the items
  over several calls, each holding the runs its items cite; a run is
  never cut. It answers `A<k>: SHOWN | NOT SHOWN | CONTRADICTED |
  PARTLY — <line>`. Code moves
  every `NOT SHOWN` / `CONTRADICTED` item to `Unverified` with the
  auditor's reason (`apply_claim_audit()`). An item with no verdict, an
  unreadable reply or a failed call leaves the answer as it is.

  **The matrix too** (run 5: "Multibyte ✓" was wrong and cited a line
  read, not a run). A table row outside the ranked and unranked sections
  that marks a case ✓ / ⚠ / ✗ (`matrix_rows()`) must cite a run that
  reached the code, or its mark becomes `not tested (read, not run)` /
  `not tested (no run cited)` (`mark_untested_cells()`, in code, before
  and whatever the audit call does) — every mark in the row, not only
  the first (run 6: the Restore / Scan / Bash columns kept their ✓ on
  the same missing run). A row that cites one is audited cell by cell
  (up to 40 cells), each against the runs it cites or else its row's,
  and a `not shown` / `contradicted` verdict becomes `not tested
  (audit: … by C<n>)` in that cell only. The synthesizer is told the
  rule in `EVIDENCE_RULES`. The critic is told to check the label a
  report gives each case (BLIND, refused, ✓ …) against what the run
  printed.

  **Every clause** (run 6: ranked #2 said apply_patch launders *and*
  clobbers concurrent writers; C372 showed the first). The auditor
  answers `PARTLY` for a claim its runs show only part of; the item
  stays ranked with what is not shown noted on it, and that part is
  listed under `Unverified`.

  **Dropped needs a reason** (run 6: "General test run", "Not needed for
  final result" for ~25 runs). A reason that names no other run and no
  rerun / setup / harness cause in under 8 words, or one reason copied
  to 5 runs or more, is thin (`thin_dropped()`); with 3 or more the
  re-ask lists them, and what is still thin afterwards is marked on its
  line.

  **Held patches** (write mode; run 6, mail #1648). Patches are frozen
  only after the answer, so the synthesizer used to write without
  seeing them: a comment claimed a lock its hunk did not add, nobody
  said which ranked defects a patch fixed, and two lanes rewrote one
  function differently with nobody choosing. Now, before it writes,
  `held_patches.held_changes()` reads every live view's diff
  (`preview()` on both view kinds, writing nothing) and the synthesizer
  gets HELD CHANGES: each lane's source hunks, and OVERLAPS computed in
  code. The answer owes `## Held patches`, one entry per lane that
  changed source (test-only lanes owe none): `fixes #n (C<k>)` only
  when C<k> is a green run of that lane, else `addresses #n, not
  verified`; `does not fix #m` for what it leaves; an overlap chosen
  with a reason or written `conflict: <lane> vs <lane>`. The same
  re-ask carries what is missing, and `held_patches.enforce()` writes
  in what is still owed (a lane not assessed, an overlap not
  adjudicated, a fix with no green run). Then one more auditor call
  (`synthesizer:patch-audit`, thinking off) puts every comment a patch
  adds (8 words or more, every patched file reached before any gets a
  second, up to 24) beside all the code its hunk adds and removes, never
  cut, batched like the claim audit (`comment_audit_batches()`); a comment claiming
  code the diff does not contain is noted under `## Held patches`.

  A coder lane's report reaches the synthesizer whole: run 6 cut it at
  600 characters and lost coder-0's `showTaskWithId` finding at
  character 875.

  **Run 8** (mail #1672) was the best answer of the eight, but the
  checks around the patches let it down:
  - **The patch audit judges a comment against the whole file.** All
    four ⚠ in run 8 were false: the auditor saw each hunk alone and
    called a default parameter "unreachable", and a join and two calls
    "missing" that sat in other hunks of the same patch. Each item now
    comes with FILES: the lane's every hunk to that file and the file
    as patched (read from the live view, up to 400,000 characters),
    each given once per call.
  - **A lane's sub-heading is its entry.** `` **lane `coder-0`** `` under
    `### Held Patches` was read as a heading of its own, so the answer's
    assessment was not found and the harness wrote "not assessed".
    Sub-sections that name a lane now belong to the held section, and
    `fixes #csf-1` counts like `fixes #1`.
  - **Known findings a patch touches.** Every known finding within 40
    lines of a lane's source hunk is listed under that lane. The entry
    must say, by id, whether the patch fixes it, leaves it as it is, or
    widens it. Run 8's coder widened csf-8 and the answer counted the
    patch as fixing csf-7.
  - **Options no caller passes.** An option a hunk adds (a TypeScript
    `name?:` member, a Python keyword parameter) that no other source
    file the patch changes mentions is listed with where the tree
    already names it. The entry must name the caller that passes it, or
    say the fix is not wired. Run 8's csf-6 fix added `forgetReads` to
    the controller; `session-protocol.ts:383` builds it without, so the
    green test proved nothing about the product.
  - **A second look before a claim moves.** A ranked item the audit
    finds not shown, which names a ledger finding, is checked again
    against the other runs that name that finding (tests first). If one
    shows it, the item stays, noted `shown by C<k>, not by the cited
    C<j>`. Run 8 moved csf-2 to Unverified on C419 while the coder's
    C280 ran it red to green.
  - **The ledger takes defect cells only, one per cell**, titled `<row>
    — <column>: <meaning>`. ✓ cells and cells marked `not tested` are
    never recorded: run 8 recorded two matrix rows titled by their
    "not tested" cells. A run is never recorded twice as evidence, and
    "seen again" is logged once per council.
  - **Settled findings are not listed again.** When the ledger holds
    by_design or refuted findings relevant to the question, one auditor
    call (`synthesizer:settled-audit`) names every item of the answer,
    in any section but Unverified, Dropped, Held patches and Sandbox,
    that restates one. The item is kept, with the recorded reason noted
    on it. Run 8 ranked by_design csf-12 first among the improvements.
  - **A brief's findings are owed.** A finding an injected brief names,
    which no run after the brief that reached the code mentions, is
    listed under Unverified as not re-verified. Run 8's brief asked for
    csf-8 on the patched tree and nothing ran it.
  - **A drop superseded by a dropped run is thin.** "C49: superseded by
    C49" and "C64, C65: superseded by C64" now count.
  - **The confidence cap names the critic's own rating** ("capped at 0.6
    by the evidence bar (the critic rated it 0.95)"). The cap did work
    in run 8, but the CONFIDENCE line is stripped from the critique and
    the raw reply still said 0.95.

  Who settles a finding: the user, or any assistant session (`by:
  assistant`), including the one driving the council. The engine only
  records candidates.

  **Run 7** (mail #1659): the research was the best yet and the answer
  lost it. What changed:
  - COMMANDS THE LANES RAN is sized by the reader's window
    (`COMMANDS_WINDOW_SHARE` 0.35 of `resolve_window()`, at least
    24,000 characters) for the synthesizer, critic and meta-critic. A
    fixed 24,000 hid 53 runs, the coder's decisive ones among them, from
    a synthesizer whose window held all 104,000.
  - A matrix cell goes to the auditor as `<tool> on <case>: <what the
    mark means>` with the row's note: the answer's own legend when it
    gives one (it is asked to), else ✓ = handled correctly, ⚠ = partly
    wrong or a risk, ✗ = a defect. Bare "the column says ✓" came back
    "no such table printed" for every cell.
  - A doubled heading (`### ## Unverified`) is read as its section; the
    harness had added "no Unverified section" beside the one given, and
    the thin-Dropped check never saw `### ## Dropped`.
  - Dropped: a run "superseded by" something that is not a run (a file,
    "static analysis"), or one run said to supersede 5 or more, is thin.
  - A held test's "last run failed" counts only the part of a command
    that runs tests (`test_reruns._test_segments`): a `sed` reading the
    file into a copy is not a run of it.
  - The ledger reads an item's id tag (`(known: csf-7)`, an ID cell
    `**csf-7**`) as the match (`Ledger.record(known=)`), takes a new
    finding's title from the defect column, and does not add a bare
    name of a path it has.
  - The planner's coder tasks carry what the question asks of coder
    lanes (the failing test AND the fix) over the whole set in scope,
    and the coder sees the question as applying to it, not "context
    only".
  - A critic `ready` is held when more than half of the round's lanes
    (`round_lanes()`: researcher exits after the last critic exit) ran
    nothing that reached the code; with fewer, it stands but names them
    and its confidence is capped at 0.6.

  A claim taken from a checkpoint brief must be marked `(from the
  checkpoint brief, not re-verified)` unless a report checks it.
- A lane that is about to report with a test file it wrote that never
  ran green is asked once to run it (`claude_hooks/test_reruns.py`,
  `unrun_tests()` over its own `write_file` / `run_command` calls; a
  `guard` event `unrun_tests`). The lane is told to fix the test, not
  the code under test, when the test does not load. Only loops that have
  `run_command` are asked. The test-file match follows a file copied
  into place (`cp` / `mv` / `install`), and a run whose own output shows
  failing tests counts as failed even when a pipe (`| tail`) made it
  exit 0.
- A researcher on a shell run that is about to report when **none of
  its own runs reached the code** (or it ran nothing) is asked once to
  run the test or probe for its top finding, or to say why it cannot
  (`LoopConfig.report_check` = `evidence.no_run_report_check`; a
  `guard` event `report_check`). The loop owns "once"; the engine owns
  the rule.
- In write mode, **Sandbox changes** flags a held test file that was
  never run after its last write, or whose last run failed
  (`held_test_notes()`), so a held patch of broken tests is not mistaken
  for evidence.

Without the shell or a brief, none of this runs and prompts are
unchanged.
Toggle + timeout:

```
claude-consultants config set-adversary-checkpoint on --timeout 600
```

### Adversary role — an automated post-synthesis refuter

When `roles.adversary.enabled`, a singleton node runs **once after the
synthesizer** (`synthesizer → adversary → END`) and tries to refute the
answer's load-bearing claims, emitting `REFUTATION: none` (answer stands)
or a `REFUTATION:` block the engine appends inline as `⚠️ Adversarial
review:`. It never asks for more research. As a post-barrier singleton
with no per-lane `Send`, it leaves x-tier fan-out untouched. Full
contract in [`docs/consultants-roles.md`](consultants-roles.md#adversary).

```
claude-consultants config set-role adversary --enabled true
claude-consultants config set-adversary-strictness strict   # soft|normal|strict
```

`adversary_strictness` is shared: it tunes the role **and** seeds the M4
critic dial below.

### Critic dial — a live strictness knob (M4)

`runtime_control.critic_strictness` (`lax` / `normal` / `strict` /
`adversarial`) threads a directive into the next **critic and
meta-critic** prompt; `adversarial` makes the critic hunt to break the
evidence and pairs with a free-text `adversarial_focus` attack brief.
Live, mid-flight:

```
claude-consultants control <sid> --strictness adversarial \
  --adversarial-focus "attack the claim that the cache is write-through"
```

Boot-time it's seeded from `adversary_strictness`; `adversarial` is
reachable only via `POST /control`. Default `normal` + empty focus
appends nothing (byte-identical to the pre-M4 critic).

### Cross-examination (`[critic] cross_examination`, on for shell runs)

```
claude-consultants config set-cross-examination shell   # default; or on / off
```

`shell` turns it on for a run that has the sandboxed shell, where a
challenged lane can answer with a run. Council run 10b (2026-10-26, the
ac1ee35c56 baseline) graded it: after the adversary brief a lane
answered with 12 runs, one claim narrowed and one fell, for 4% of the
run's prompt tokens. `on` forces it for every run, `off` for none.
In a follow-up only the follow-up's own lanes answer: a challenge to a
report carried over from the earlier run stays open and goes back as
the ordinary reroute, since that lane's conversation and shell view
ended with the earlier run.

A critic not convinced by a claim challenges it instead of sending the
whole round back:

```
CHALLENGE report=3: the edit of line 5 is called blind, but C58 shows
line 5 read and unchanged. Settle with: a run that edits a read line.
```

The lane that wrote report 3 resumes its own conversation, on its own
model and in its own shell view, told which tools it has, and answers
`ANSWER report=N: settled | narrowed | conceded` (one exchange, 12
turns; challenged lanes run in parallel, at most 4). The critic then
rules on each claim: `stands` (the answer shows it), `narrowed` (part
of it stands, restated), `falls` (conceded, or not shown) or `open`; a
claim the lane conceded falls and one it narrowed is at most narrowed,
whatever the critic wrote. Each ruling is kept for the synthesis
audits: an item close to a settled finding that was cross-examined
against it carries the ruling instead of a demand for a run. An open challenge falls
back to the ordinary reroute, and the rerouted researcher sees the
rulings in the critic's verdict. With nothing open the critic's own
DECISION line decides. The exchanges and rulings are appended to the
critique the synthesizer reads. Once per round. With the setting off,
nothing is added to the graph.

### PolyKV placement (`[polykv]`, off by default)

```
claude-consultants config set-polykv on [--mode auto|affinity|pooled|assured|off] [--layout shared|as-built]
```

On an opencoti endpoint (`[endpoints.X] backend = "opencoti"`), or an
xOllama model with client-pool seats (`/api/show`
`xollama.session.client_pools` ≥ 2, not a council model), a run's
manager (`consultants/engine/polykv.py`) places every role call:
- **`affinity`:** each conversation gets its own engine session.
  The session id is `<sid>~<role>~<hash>`, and the hash covers role,
  model, the system turns and the first user turn, so a tool loop's
  turns land on their warm slot.
- **`pooled`:** also makes the leading system run (grounding, role
  prompt, tools) a shared root pool. It is rendered the way the
  inference path renders it (`PolykvClient.render_chat()`: the engine's
  `/apply-template` direct, xOllama's own `/api/chat`
  `_debug_render_only` behind xOllama, whose template trims each turn —
  an engine render shared 1,050 of 16,557 tokens there), cut at a
  sentinel turn, and byte-prefix-checked against the full render. Every
  lane with the same head attaches to it, so the grounding is prefilled
  once rather than once per lane. The layer is pinned while the run uses
  it (the engine sweeps an unpinned, unreferenced pool during any pause).
  A call that attaches it states a private window (`num_ctx` = its
  prompt past the layer, estimated at the layer's chars per cell × 1.3,
  plus its `num_predict`), so the engine charges only private tokens;
  with no window it charged the whole prompt again on top of the pool.
- **`auto`:** pools where the engine advertises pools and shared
  roots, and falls back to affinity elsewhere.
- **`assured`:** one owner window per run and root, on engines with
  owned pools (`polykv_subpools_v1`). The first pooled call opens the
  owner with a 1-token request booking `num_ctx` for the layer plus 4
  lanes and `num_ctx_min` for the layer plus one, both capped by what
  `/kv` admits now; the layer is created inside it, and every lane is a
  worker (its own session, `pool_id`, no `num_ctx`), charged only its
  private part against the owner. A worker refused as its owner is full
  (429 `worker of …`) grows the owner when the engine has room, else
  waits for a sibling lane to end, then is resent. The owner is touched
  every 60 s while idle (the engine's idle TTL is 300 s). An owner that
  does not fit, or an engine without owned pools, runs as `pooled`.

Cloud and plain Ollama calls in the same council are never touched.

**Shared layout** (`--layout shared`, the default; plan F4). Every role
opens with its own system prompt, so on an engine that shares prefixes
the critic, meta-critic, synthesizer and adversary each prefilled the
same question, plan and reports behind a different first turn. Under
`pooled` / `assured` the manager sends each council role's conversation
as `consultants/engine/prompt_layout.py:role_last()` lays it out:
- the system turn is the council preamble every role prompt opens with
  (plus one line saying where the role's job is written), then the
  grounding turns as they were;
- the role's own text, and the `# Output Budget` section wherever it was
  appended, go to the end of the first user turn, under `# Your role in
  the council`. Nothing else moves, so a tool loop keeps one prefix.

A conversation whose system turn does not open with the preamble
(compaction steps, audits, tool_executor, coder) is sent as built, and
so is everything under `affinity` / `off` / `--layout as-built`. The
layout is applied at the wire: the recorder, compaction and every reader
see the messages as the roles built them.

The first user turn then gets a **layer per shared block**, each a fork
(`/polykv/pools/{id}/fork`) of the one before, and a call attaches the
deepest: after the question, after the plan and before the last report,
from the headers the builders write (`block_cuts()`), and the end of the
longest prefix two calls of the run share, snapped to a paragraph end —
that is how the last report's end is found, since reports hold blank
lines of their own. A block under 1,024 characters joins the next one.
A refused fork shares what the chain already has, and the next block
forks from the last layer that exists. In the tests a critic
makes the layer up to its last report, the synthesizer forks it through
that report and attaches it. A call's private window leaves out what
its layer covers. Settle releases forks before their parents (the engine
refuses a parent with children).

Lanes of one run queue on each other for room. Before a call that states
a window, the manager reads `/kv`; if the engine has fewer free cells
than the window, it closes the run's idle sessions (a finished lane keeps
its window booked), and if that is not enough while sibling lanes are
mid-call it waits for one to end, up to 240 s (below the 300 s stall
threshold). A 429 for room gets the same treatment and one resend.

Failures never fail a call; the call is sent with less sharing:
- A layer the engine refuses is skipped.
- A head that is not a byte prefix of the full render is never pooled.
- A pool the engine lost is rebuilt up to 3 times, including one found
  lost by a refusal for size that names no share (the engine charges an
  attach to a missing pool in full rather than refusing it).
- A changed `boot_id` drops every pool.

Every stated window is capped at the engine's `session_ctx_max` (`/props`
`opencoti.kv`): a cold model's budget sized from its trained context asked
a 96k output of a 32k engine, a 429 that never clears.

A session with a live booking keeps it: the engine ignores a different
`num_ctx` on its later calls, so a lane whose history outgrew its first
booking is refused as `request (N tokens, S of them shareable …) exceeds
the available context size (W private tokens)`. The manager reads the
engine's own count from that refusal, resizes the booking (or, where `W`
is what was asked, widens its estimate and learns the gap for the root's
later calls: code read into a transcript takes more cells per character
than the prose layer the ratio comes from) and resends once.

**Compaction can continue the lane** (`[compaction] continuation`: `off`
by default, `auto` = under `pooled` / `assured` only, `on` for any
backend). Off by default since compaction-v7-cont2 (2026-10-24, qwen3.6
27B 128k, one trial per arm): the continuing writer's replays were ~30%
shorter, the lane re-read 7 modules instead of 113 because it trusted
them, and of the module rows only the fold could supply it got 26% right
(28/108) against 97% (36/37) as text — the answer's table 71/151 against
150/151, both fixed. When on:
the writer and the half-critics (or the reduced flow's reviewer) are sent
as the lane's next turn — its own messages, tools and `num_ctx`, with the
instruction on the content of its last tool result — so the engine reads
the lane's stream from its slot instead of a transcript pasted as text.
Never as a new user turn: a Qwen-style template renders every assistant
turn after the last user query with its `<think></think>` block, so a new
query re-renders the whole loop and the share stops right after the
question (render on eleven2go). A call the model answers with a tool call
is answered as not run and asked again once, still as a continuation
(Ollama has no `tool_choice: "none"`, and dropping the tools would change
the head). The retrospective and the synthesizer stay requests of their
own; after the critics the lane's slot is given back with
`close(keep_running)` (its cells hold the transcript the replay replaces,
and the layer covers its next call's head). It falls back to the text path
when the lane's prompt plus the instruction and the summary do not fit the
window, in overflow recovery, and when the continuing writer writes
nothing. Smoke: `benchmarks/consultants/compaction_continuation_smoke.py
--xollama URL --model M [--files N]`. On eleven2go (32k, one live slot,
2026-10-24) the continuing writer read 19,624 of 22,340 tokens from cache
where the text writer read none; over a whole fold the saving depends on
the transcript dwarfing the instruction (3 reads: 8,231 vs 12,940 tokens
prefilled, 22 vs 56 s; 4 reads: 17,158 vs 12,362, because the synthesizer
evicted the single slot between folds). Replay quality is not yet benched
(one sample: the continuing writer cited no `[#N]` and stated line numbers
it was never shown). The fork's concurrent critics on a frozen P′ need
`continue_pool` on xOllama's `/api/chat` and are not built.

**Follow-ups reuse what the run built.** A completed run whose consultancy
is still open (not accepted) is *held* instead of released: its lane
sessions close, its owner, pinned layers and keepalive stay, for
`polykv.HOLD_S` (15 min). A follow-up in the same mode adopts it (no new
owner, no new layer; 2026-10-24 on eleven2go: 6/6 calls shared across the
two runs, both modes). `accept` or the deadline releases it. Holds are
listed in `~/.claude/consultants-polykv-held.json`
(`CONSULTANTS_POLYKV_HELD`); an engine start releases any a previous
process left, since their pins outlive it.

When the run ends, every session it used is closed; every layer it made
is released if nobody attached it (the engine never sweeps those) and
unpinned otherwise. The engines are then audited for anything carrying the
run's prefix and for its own layers still pinned or never attached, each
candidate confirmed by id (the engine's pool list keeps pools it dropped). The report (sessions
closed, leaks, per-role shared and cached tokens) goes to
`.claude-hooks/consultants/<sid>/polykv.json`. A suspended run releases
nothing: it writes its snapshot there and takes it back on resume. Attached
roots are left to the engine's ephemeral sweep, because another council
may be attached. Live gate for the client: `scripts/polykv_probe.py`; for
the manager on the council's prompt path,
`benchmarks/consultants/polykv_smoke.py --xollama URL --model M
[--lanes 3] [--sequential]` (2026-10-24 on eleven2go: 3/3 lanes pooled,
49,809 of 49,997 prompt tokens shared, nothing leaked, concurrent and
sequential).

### Verify budget — the skeptic-panel cap

`verify_budget` (`minimal` = 2 claims / 1 round, `bounded` = 3 default,
`generous` = 5 up to the followup cap) sizes the skeptic panel the
**Workflow driver** runs against surviving claims. It only affects the
driver / review loop, never the bare council.

```
claude-consultants config set-verify-budget bounded
```

### Driving it from a Workflow

The committed
[`.claude/workflows/consult-with-adversarial-review.mjs`](../.claude/workflows/consult-with-adversarial-review.mjs)
pipelines the whole loop — `consult --wait` → review agent → a `parallel`
skeptic panel (sized by `verify_budget`) → `accept` or a `composeChallenge`
follow-up. Run it (when you've opted into orchestration) with the
Workflow tool: `Workflow(name="consult-with-adversarial-review",
args={question, cwd, effort, verifyBudget, maxRounds})`. The SKILL's
**Driving the council from a Workflow** section has the recipe + the
four mandatory disciplines.

### Worked examples — configure + invoke

Three concrete recipes. Note the scope split: **`config` and `consult`
take `--cwd`** (they resolve a project); the **control verbs
(`events` / `inject` / `adversary-ack` / `control`) do not** — they act
on a running `sid` through the engine endpoint.

**1 · Checkpoint review — you author the red-team brief.** Turn the
checkpoint on (per-project, so it applies only to this repo), then ask a
high-stakes question. The run pauses at the pre-synthesis boundary and
Claude — via the skill's **Dynamic adversary** flow — writes a bespoke
challenge, injects it, and acks so synthesis proceeds with the challenge
folded in:

```bash
# configure once, per project (writes .claude-hooks/consultants.toml)
claude-consultants config set-adversary-checkpoint on --timeout 600 \
  --project --cwd "$(pwd)"
```

```text
# then, in Claude Code:
/consultants ask is the new write-through cache coherent across the 3 md arrays?
```

When the run emits `awaiting_adversary`, Claude reacts (you don't type
these — the skill does):

```bash
claude-consultants events <sid> --since 0      # watch for awaiting_adversary
claude-consultants inject <sid> --role critic \
  -m "Attack the coherence claim: what happens on a bcache writeback race?"
claude-consultants adversary-ack <sid>         # resume into synthesis
```

Inject at `critic` to re-run the fanned critics against the brief, or at
`synthesizer` to just sharpen the final answer. If nobody acks, the run
auto-resumes at the `--timeout` deadline.

**2 · Always-on adversary role — automatic refutation, no pause.** The
answer comes back with a `⚠️ Adversarial review:` block appended (or a
silent `REFUTATION: none` when it stands):

```bash
claude-consultants config set-role adversary --enabled true \
  --project --cwd "$(pwd)"
claude-consultants config set-adversary-strictness strict \
  --project --cwd "$(pwd)"   # soft | normal | strict — also seeds the critic dial
```

```text
/consultants ask review the lock ordering in consultants/server/runner.py
```

Prefer the menu? `/consultants config` → **Adversary / verify budget**
(Subflow G) drives the same knobs interactively. To sharpen a *single*
run mid-flight instead of enabling the role globally, escalate the critic
dial live (no `--cwd`):

```bash
claude-consultants control <sid> --strictness adversarial \
  --adversarial-focus "attack the claim that the cache is write-through"
```

**3 · Workflow-driven council — orchestrated review loop.** When you've
opted into orchestration, drive the whole *ask → review → skeptic-panel
→ accept|follow-up* loop with the committed Workflow (Claude runs this
via the Workflow tool):

```js
Workflow(name="consult-with-adversarial-review", args={
  question: "Is the M14 distillation reaper safe under a cohort-expiry storm?",
  cwd: "/srv/dev-disk-by-label-opt/dev/claude-hooks",  // absolute, required
  effort: "xhigh",            // optional — overrides the configured tier
  verifyBudget: "generous",   // minimal=2 / bounded=3 / generous=5 skeptics
  maxRounds: 4,               // optional — follow-up cap (default 4)
})
```

It runs `consult --wait`, critiques the answer for wrong assumptions +
gaps, fans a `verify_budget`-sized skeptic panel at the load-bearing
claims, then `accept`s or turns surviving refutations into a focused
follow-up and loops (bounded by `maxRounds`). See the SKILL's **Driving
the council from a Workflow** section for the four mandatory disciplines.

---

## Recovery from cloud flaps

Three layers of recovery, all v1.1, all automatic:

### 1. ChatClient retry budget — 15 attempts, ~15 min ceiling

Every LLM call (every role) goes through `ChatClient.chat` which
retries on `{408, 429, 500, 502, 503, 504}` plus known transient
4xx body shapes. Default budget at v1.1 is **15 attempts** with
exponential backoff capped at 90 s — worst-case ~905 s ≈ 15.1 min
total. This absorbs every Ollama Cloud flap shorter than the
budget. The motivating session
(`csl-2026-05-07-2158-7c75`, xhigh effort, audit-followup) burned
the pre-bump 8-attempt / 136 s budget on a 2+ minute flap; the new
budget would have absorbed it cleanly.

You can still tune this per-call:

```python
from claude_hooks.get_advice.chat_client import ChatClient
c = ChatClient(url, max_retries=8, retry_max_delay_s=30.0)
```

Default applies to both `/consultants` and `/get-advice`. Trade-off:
a real permanent outage takes ~15 min to surface as a user-visible
error.

### 2. Synthesizer fallback model chain

When the synthesizer's primary model exhausts its retry budget,
the engine walks `synthesizer.extra_models` in order before giving
up. **Same chat_client** (so the same proxy + connection pool);
only the `model` field of the payload changes per attempt. First
success wins. Each attempt records an `llm_call` event in
`transcript.db` with the actual model used, so post-hoc audit via
`/consultants show <sid> --raw` reveals which model produced the
final answer.

Configure:

```
claude-consultants config set-role synthesizer --add-model glm-5.1:cloud
```

`synthesizer.extra_models` is **NOT a fan-out** — the synthesizer
never fans out, even at xmax. It's strictly a serial failure
chain. Active at every effort tier (not gated by the x-prefix —
cloud flaps don't care about effort).

### 3. Degraded-answer composer

When every model in the fallback chain fails, the engine writes a
`summary.md` whose `final_answer` field surfaces:

- the researcher's full reports (often 3-5k tokens of analysis at
  xhigh effort)
- the critic's verdict (usually 1k of structured decision text)
- a banner explaining it's a degraded answer (not a synthesized
  one)
- a recovery hint pointing at:

  ```
  claude-consultants follow-up <THIS_SID> --message "compose a
  final answer from the prior research and critic"
  ```

The next attempt inherits research + critic threads warm from
`transcript.db` and only pays one synthesizer call. So the worst
case (cloud down for >15 min, every fallback model also down) still
gives you the raw expensive work — uncombined but readable.

---

## Truncated output — detection, continuation, and honest status

A council answer that stops mid-sentence used to be indistinguishable
from one that finished. Session `csl-2026-08-12-0831-905a` — 43
minutes, 113 LLM calls, 2.86M prompt tokens — returned a
655-character final answer ending `...count the **presence** of
$\text{`, wrote it to `summary.md`, and recorded `status: completed,
error: null`. The pipeline had no opinion about it because nothing in
the pipeline was looking.

**What went wrong.** Ollama reports the terminal condition in
`done_reason`: `stop` for a natural end, `length` when generation hit
its output limit. The translator every consultants role goes through
computed `finish_reason = "tool_calls" if tool_calls else "stop"` —
discarding the field. On top of that, no role sent `num_predict`, so
the actual output ceiling was whatever the provider defaulted to. The
prompt used 168k of a 262k window, so nothing but an unseen output cap
could have stopped it.

**What happens now**, in order:

1. **The budget is explicit.** Before each call the engine probes the
   model's real context window (`/api/show` →
   `model_info["<arch>.context_length"]`, cached per model) and sends
   a `num_predict` sized to fit it. An unknown window still gets an
   explicit budget — the point is to override a default we cannot see,
   and not knowing the window doesn't change that. It is never
   *guessed*: assuming 4096 for a model with a 1M window would compact
   away most of a council's evidence.

2. **An over-full history is compacted.** When the prompt no longer
   leaves room to answer, the middle of the history is elided behind a
   visible marker; the system prompt, the original question, and the
   most recent exchanges survive. The marker is deliberate — a model
   that knows its history was abridged reasons about the gap
   differently from one that believes it has the whole record.

3. **A cut answer is continued.** The partial is fed back with a
   resume-from-here instruction and the halves are concatenated
   verbatim. Bounded at 2 continuations. Tool-call turns are never
   continued: half-written arguments are a different problem, already
   handled by the arg-parse guard.

4. **What is left is reported.** Every truncation is tallied per role
   into `metadata.json`'s `truncations_by_role` and a `truncated:`
   line in `summary.md`'s front matter. If the *deliverable* is still
   short after continuation, the run is `failed` with an explanatory
   error — never `completed`.

A truncation the continuation loop rescued shows up in the tally but
does **not** fail the run. Both facts matter: the count says the
budget was tight, and the pass says the answer is whole.

### Reading it

```bash
jq '.truncations_by_role' .claude-hooks/consultants/<sid>/metadata.json
# {}                      -> nothing was cut
# {"synthesizer": 1}      -> cut once; check status to see if it recovered
```

```sql
-- transcript.db: the per-call detail, including the tail that was cut
SELECT ts, role, payload FROM runtime_events WHERE kind = 'truncation';
```

If you see repeated truncations on one role, the question is too broad
for that model's output budget, not too hard — narrow the ask or move
the role to a model with a larger window (`/consultants config`).

### How the budget is sized

The numbers behind steps 1 and 2 are ported from the Cline fork
(`mann1x/cline`), where each was derived from a live failure rather than
chosen. Three things are worth knowing when reading a log line:

**Token counts are measured, not assumed.** Prompt text and reasoning
text do not tokenize alike — serialized JSON and tool output run 3.8–4.4
characters per token, reasoning prose runs near 2.7 — so they are
counted separately, and both ratios calibrate against the provider's own
`prompt_eval_count` after the first call. Measured on this host: a
council-shaped prompt that the old flat ratio put at 1,747 tokens
actually cost 2,167, a 19% *under*count, which is the direction that
lets a request be built too large. One call brought it to 2,168.
Calibration is per model — x-tier fanout runs several at once, and a
blended ratio would describe none of them.

**A cap is attributed, not just noticed.** `window_bound` says whether
the ceiling came from the context window or from our own `num_predict`.
Only the first is something compaction can fix; compacting for the
second spends the history and leaves the retry facing the same ceiling
with less to work from.

**Reservations follow what turns cost.** `num_predict` is a ceiling, not
a forecast. Before a run has turns to measure, a quarter of the window
is held back; after two, the reservation follows their high-water mark
×1.5, never more than the model's declared room — its published output
ceiling, else a quarter of the window — and never the per-turn cap
(0.75 × window), which is the most a turn may spend, not what it is
expected to. This is why the same model can show a different trigger
point on two different questions.

### Thinking is condensed, not discarded

A role that reasons past its budget used to lose that reasoning
entirely — the agent loop stripped every `thinking` block before
resending the message, so the next iteration started the same reasoning
from scratch. It now leaves itself a short first-person note of what it
settled and what it ruled out, which goes back into the reasoning
channel in its place.

You will see this in the log as:

```
capped thinking on iter 2 (cap-proximity): 4,180 reasoning tok of a
4,096 budget — condensing rather than discarding
```

`cap-proximity` means measured thinking tokens reached 90% of the
budget; `budget-message` means the model declared its own out-of-budget
message via `/api/show` and it appeared at the end of the think, which
is direct evidence and needs no threshold.

The note is dropped rather than used if it degenerates into repetition —
it lands as the model's own reasoning, so thirty near-identical lines
read as thirty things it thought, and no note simply returns the
pre-existing behaviour of re-deriving. Set
`LoopConfig.capped_thinking_enabled = False` to disable it entirely.

### Compaction — how a long lane keeps working

When a role's history reaches the trigger (the smaller of 0.9 of the
usable input — itself 0.9 of the window — and the window less the reply
reserve; Cerebriline's rule), the span between the question and the recent tail is
folded into one message. Everything about that fold is in
`consultants/engine/compaction.py`; the cut is planned by
`budget.plan_cut()`.

**Who writes it.** Every compaction call runs on the lane's own client
and model — there is no parameter that could name another, and a test
asserts it — one call after another on one connection, with thinking
off. The calls are recorded as `<role>:compaction` rows and carry
`phase: "compaction"` for the stall monitor, which gives them their own
thresholds (`compaction_stall_threshold_s` / `compaction_hard_s` on
`POST /control` override them). A refused call (429/503, or a refusal
fault) is waited out: without bound for the writer, three times on a
2–30 s backoff for the rest.

**Three flows**, chosen per role (and per model) under `[compaction]`:

| flow | calls | what it is for |
|---|---|---|
| `auto` (default) | `full` from a 64k window up, `reduced` below (`resolve_flow()`, `SMALL_WINDOW_TOKENS`) | every role, every model (2026-10-26, ch-25) |
| `full` | writer (with a `<<<HALFWAY>>>` mark) → retrospective → critic, first half → critic, second half → synthesizer | the default from 64k up since 2026-10-24 (compaction-v7-g2) |
| `reduced` | writer → retrospective → reviewer | the default below 64k: about half the folding time; it lost the fix on compaction-v7-g2 at 128k / 256k, where folds are rare |
| `basic` | none | the deterministic elision note only |

**Below a 64k window** (ch-25) a fold is also sized for the window: the
tail it keeps verbatim gets what the digest leaves of the compaction target
(`tail_keep_tokens()`: target − the generation's summary + retrospective
budget, never below the recency floor), the fork's overflow-recovery bar on
every fold. At 32k the fork's sizing landed a fold ~4k under the trigger,
so a researcher folded every 2–3 calls and compaction took 772 of 981 s of
LLM time (csl-2026-10-25-1312-4ea5). Replayed on its 27 folds
(`benchmarks/consultants/fold_cadence_replay.py`): 24 folds, tail 5.2k →
4.2k. A forced fold that then finds nothing left to fold with a tail folds
the tail too, the typed prompt pinned. From 64k up nothing changes.

The **writer** is the fork's present-tense replay prompt, verbatim: a
replay written in the past tense reads as history, which the model feels
free to doubt. It gets three attempts; an over-long draft is re-asked
with the measured overrun. Its output is cut where it starts echoing the
transcript (`Conversation:`, `[Tool result]:` outside a code fence) and
long fences are trimmed. The **retrospective** is the assessment of
method — the discarded reasoning paired with what each stretch produced
— and has no guaranteed floor: the summary writes first. The **reviewer**
(or, in `full`, the two critics and the synthesizer) fixes tense and
keeps citations; a revision under half the original is rejected.

**What the writer is given.** The task first: the head's question is
never folded, so the writer would not see it otherwise, and a writer
with no task took one from the prompt's examples ("I am fixing the
collision") and wrote the work up against it (compaction bench,
2026-10-19). Then every typed request, the previous digest, the numbered
key, and the folded span sized from the window — the transcript the
largest compaction request carries, with its reply, must fit the
window — not a fixed share of the target. The key lists **every call of
the span**, plus the carried calls evicted to budget: a key that dropped
the span's oldest calls and renumbered the rest made the writer narrate
calls it never made. The ledger budget bounds only what is carried to
the next fold. Each fold's generation is the previous one's plus one;
the output-budget ladder keys on it.

**What the fold message carries**, in this order:

1. every typed user request, verbatim — follow-ups included, within a
   15% share, middle-elided if long, never dropped;
2. the retrospective;
3. `Context summary:` — the replay;
4. the tool ledger entries the summary did not cite (the summary cites
   `[#N]`; the entries are spliced in after the review, so the critics
   move four-token citations instead of 400-character entries);
5. the elision note.

`placement` decides whether that message is a mid-history `system`
marker or a `user` turn (the fork's and xOllama's order).

**Sizing.** The target is 25% of the free input (0.9 × window less
system prompt and tool schemas), always below the trigger. At 32k / 128k
/ 256k the cold-start trigger is 24,576 / 98,304 / 196,608. The reply reserve is
measured from the transcript: the largest of the newest three turns, or
the second-largest once there are four samples, never below
`output_room_min` (8,000). The cut never folds the question, the newest
typed prompt (a follow-up is pinned instead), or less than a quarter of
the messages, and walks back to a safe boundary so a tool call is never
separated from its result. If the result is still over the trigger, the
fold is re-run without a tail and the smaller result kept; a fold that
does not shrink the history is discarded. One fold at a time per lane.

**Before sizing**, the history is tidied (`consultants/engine/history.py`):
tool results over 32,000 characters (file reads 50,000) are cut in the
middle with a marker that says the harness made the gap and the file is
complete; and once the history fills 40% of the window, every read
superseded by a later read of the same range becomes
`[outdated - see the latest file content]` — all at once, because each
rewrite breaks the server's prefix cache.

**Overflow.** A provider that refuses the request as too long gets one
forced compaction (the deterministic fold as the floor; the model's
digest only if it is smaller still and within the trigger) and one
resend; a second refusal raises `ContextOverflowUnrecovered`. Ollama
does not refuse, it truncates: a prompt count at the window's edge that
falls 15% short of our estimate is treated the same way, and that count
is never used for calibration. A reply cap squeezed below the output
room by the window forces one compaction per descent.

**Thinking.** `reasoning_replay` (`none` | `all` | `inline`) decides what
a past turn's reasoning looks like on the wire. `all` is probed once per
server and model and falls back to `inline` (`<think>` in the content)
when the template drops the field. Inside a compaction, reasoning enters
the writer's input cut to 2,000 characters a block. A turn that ran out
of thinking budget and is thrown away — a continued answer, a forced
retry, a `_single_shot` re-ask — leaves a condensed note, framed as
reasoning the model can no longer see so it does not distrust the notice
quoting it.

**After a fold**, the loop forgets its duplicate-call stubs: a repeat of
a call whose result was folded away runs again instead of being told to
"use the prior result". Stubs are keyed on canonical arguments, cleared
by any write, and the real result is re-served every fourth repeat.

```bash
claude-consultants config set-compaction --flow full --role researcher
claude-consultants config set-compaction --placement user
claude-consultants config set-budget --trigger-ratio 0.85 --output-room-min 6000
claude-consultants config set-compaction --clear flow --role researcher
```

Each run's folds are `compaction` events in `transcript.db` with the
flow, placement, reason (`trigger` / `overflow` / `silent-truncation` /
`starved-cap`), tokens before / target / after, and whether the no-tail
rescue ran. The bench behind the defaults is
`benchmarks/consultants/compaction_bench.py`.

### Decision models — Jev and `/v1/systemone`

A decision model writes no text: it reads a state and answers typed
questions — *is this true?* (noul), *which option?* (choice), *which
level?* (score) — with probabilities. The council can ask one at four
places, each switched on in `[decision] seams` and each a no-op when off
or when the call fails:

| seam | where | what changes |
|---|---|---|
| `review` | after the synthesizer | an accept / followup / research recommendation on the answer, in `show` as `decision` (and `metadata.json`) for the review loop |
| `confidence` | critic, meta-critic, synthesizer | advice, never an override (owner, 2026-10-15/19): before the role rates, its prompt gets a `DECISION-MODEL ADVICE` block with the raw p that the research suffices, labelled with what that server's scores were measured to mean (`decision.SCORE_MEANINGS`, from H6: Jev ranks well but its accepted answers averaged 0.46; the local models barely rank). The role's own `CONFIDENCE:` stays on the channel the xauto escalator, the low-confidence interrupt and the adversary checkpoint read. The finished answer's score goes to `result` as `decision.answer_confidence` for the reviewer |
| `struggle` | researcher loop | every 6 tool results, *is this lane repeating itself?*; a confident yes (high-stakes floor) adds one harness nudge per lane |
| `citations` | after the CitationLinter | *does the cited code show what the sentence claims?*; a confident no annotates the cite `[unsupported — the cited code does not show this]` |

Two servers speak the API. **TypeSafe's Jev** (`jev-latest`, about 270
ms a call) needs a key; `key_file` names the file holding it — the key
is never written into the config or a run's checkpoint. **Ollama ≥ 0.35 /
xOllama** serves local decision models at `<root>/v1/systemone` with no
key; `claude-consultants decision-models --url <root>` lists the ones it
has. The client handles Ollama's limits itself: a body over 64 KiB or a
state over the model's loaded window is cut (the state only, never the
questions), retried, and the size that fitted is remembered.

```bash
# Jev (TypeSafe), every seam
claude-consultants config set-decision --enabled on \
    --key-file ~/jev.key --model jev-latest \
    --seams review,confidence,struggle,citations
# a local decision model instead
claude-consultants config set-decision --url http://localhost:11434 --model tev1:latest
claude-consultants decision-models
# shadow: ask and record, never act (collect live scores first)
claude-consultants config set-decision --enabled on --key-file ~/jev.key \
    --seams '' --shadow confidence
claude-consultants config set-decision --enabled off
```

**Shadow.** A seam in `[decision] shadow` is asked and recorded exactly
as an acting one, and its answer is then dropped: no advice block in the
prompt, no `answer_confidence`, no recommendation in `result`, no struggle nudge, no
citation note. Shadow wins over `seams`. The recorded `decision` events
carry `shadow`, and `benchmarks/consultants/mine_decision_cases.py`
pairs each answer's live scores with what the reviewer did next (a
follow-up, or `accept`), which is how a per-server mapping is measured
before a seam acts (plan H6).

Each call is a `decision` event in `transcript.db` (seam, model,
latency, answers, or the error). What Jev sees is the question and the
answer, the critic's evidence, a lane's recent call lines, or a cite with
its code — bounded per part. Zero data retention at TypeSafe is
enterprise-only. Measured on 25 council-shaped cases:
[`benchmarks/consultants/results/2026-10-14/decision/report.md`](../benchmarks/consultants/results/2026-10-14/decision/report.md).

---

## Configuration

`/consultants config` walks you through every config knob via
AskUserQuestion. No file editing. The on-disk source of truth is
`~/.claude/consultants-config.toml` (user-global) or
`<project>/.claude-hooks/consultants.toml` (per-project override),
hand-editable if you prefer.

### What you can configure

| Knob | Tier | What it does |
|---|---|---|
| Per-role `enabled` | role | Toggle planner / researcher / critic / tool_executor / coder on or off (synthesizer is mandatory). Disabling planner skips decomposition; disabling researcher gives the synthesizer only the bare question (rarely useful); disabling critic skips the verdict step; tool_executor + coder are opt-in (default OFF as of 2026-05-18). |
| Per-role `model` | role | Primary Ollama model for that role. Roles can run different models. |
| Per-role `ctx_max` | role | Pin context length explicitly, or `auto` to probe via `/api/show` on first use. |
| Per-role `extra_models` | role | At x-tier effort: fan-out lanes (researcher, critic, tool_executor). At any tier on synthesizer: failure-fallback chain. |
| Coder language routes | role | Per-language primary + fallback model for the `coder` role. Default map covers c / cpp / csharp / go / python / rust. |
| `effort` | global | Default effort tier — `low`/`medium`/`high`/`max`/`xmedium`/`xhigh`/`xmax`. |
| `service.mode` | global | `always-on` or `smart-start`. |
| `smart_start.idle_timeout_seconds` | global | Idle timeout before reaping the engine in smart-start mode. |
| `topology` | global | Currently only `council`. Future: roundtable, freeform. |
| `store.enabled` | store | Master switch for the cross-session memory adapter. M14 default = `true`. |
| `store.backend` | store | `memory` (no durability) / `sqlite_vec` (default; file at `~/.claude/consultants-store.db`) / `pgvector` (shared Postgres). |
| `store.enable_at_efforts` | store | Effort tiers at which the store wires into the graph. Default `["high", "max", "xmedium", "xhigh", "xmax", "xauto"]` — lower tiers stay zero-cost. |
| `store.recall_limit` | store | Top-K results for the peer-findings recall block. Default 5. |
| `store.sqlite_vec_path` / `pgvector_dsn` / `pgvector_table` | store | Backend-specific endpoints. The pgvector table defaults to `consultants_store` so the M14 reaper never scans the recall pipeline's `memories_<model>` rows. |
| `store.embedder` + `embedder_options` | store | Embedder identifier (e.g. `llamafile`, `ollama`) and its connection options. `install.py` auto-copies these from the matching `providers.<name>` block in `claude-hooks.json`. |
| `store.ttl.enabled` | store | Master TTL switch. M14 default = `true`. |
| `store.ttl.research_days` / `tool_results_hours` / `project_days` / `user_days` | store | Per-namespace TTL. `0` or negative = never expire. Defaults: 30 d / 24 h / never / never. |
| `store.ttl.refresh_on_read` | store | Bump `expires_at` forward on every successful recall hit ("if it's still useful, keep it"). Default `true`. |
| `store.ttl.jitter_pct` | store | #215 cohort spread — at write time `expires_at += ttl * uniform(-jitter, +jitter)`. Stops N sessions from expiring on the same reaper tick. Default 0.1 (±10 %). |
| `store.distillation.enabled` | store | Master switch for Caliber-style summarization at expiry. M14 default = `true`. |
| `store.distillation.model` | store | Primary distiller LLM. Default `gemma4:31b-cloud` (M11c-2 tool_executor winner). |
| `store.distillation.fallback_models` | store | Tried in order on primary failure. Default `["glm-5.3-flash:cloud"]` (glm-5.2 until 2026-10-18). |
| `store.distillation.sweep_interval_seconds` | store | Reaper cadence. Minimum 30 s; default 3600 (1 h). |
| `store.distillation.min_entries_per_distillation` | store | Cost gate — research groups below this delete without an LLM call. Default 3. |
| `store.distillation.max_session_entries` | store | Per-prompt truncation cap. Default 50 (~30 k tokens at `gemma4:31b-cloud`'s 32 k ctx). |
| `store.distillation.max_groups_per_sweep` | store | #215 cap on **successful** distillations per tick. Cost-gate skips + tool_results deletes don't burn the budget. Default 5; `0` = uncapped. |
| `store.distillation.pace_seconds_between_distillations` | store | #215 inter-call sleep (0.5 s sliced for shutdown). Default 5 s. |
| `coder_limits.max_file_bytes` / `max_total_bytes` / `max_files` | role | Sandbox caps for the opt-in `coder` role. Defaults 50 KB / 1 MB / 16. |
| `tools.enabled` | tools | Master switch for the composable tool registry. Default `true`. `false` restores the fixed pre-registry surface. |
| `tools.all_roles` | tools | Give planner / critic / meta_critic / synthesizer / adversary the same tools the researcher has. **Default `true` since 2026-08-01** — measured cheaper *and* more accurate (see below). |
| `tools.git` | tools | Read-only git history tools: `git_history` ("when did this regress?", wraps `git log -L`), `git_log` / `git_blame` / `git_diff` / `git_show`. Default `false` — safe, but five more schemas on every prompt on every lane. |
| `tools.default_level` | tools | Fallback permission rung for a tool no provider or override names: `auto` / `ask_assistant` / `ask_human` / `deny`. Default `auto`. |
| `tools.approval_timeout_s` | tools | Seconds a parked `ask_human` tool call waits before it is **denied**. Default `600`, **minimum `180`**. `ask_assistant` never parks, and a call covered by a standing grant never parks either. |
| `tools.permissions` | tools | Per-tool rung overrides, `[tools.permissions]`. |

### Tool surface — why `all_roles` is on

Until 2026-08-01 only the **researcher** could call tools. Every other
role reasoned about the researcher's text without any way to check it —
which is why the CitationLinter had to exist at all.

`all_roles` landed **off**, gated on a measurement, on the theory that
it changed cost and not correctness. Both halves of that theory were
wrong. The record is in
[`benchmarks/consultants/results/2026-08-01/`](../benchmarks/consultants/results/2026-08-01/).

**It is cheaper.** Three paired trials at `effort=high`, each arm in
its own project, both arms of a trial run concurrently so cloud latency
could not drift between them:

| metric | all_roles off | all_roles on | delta |
|---|---|---|---|
| prompt tokens | 186,309 `[158,794–210,185]` | 129,514 `[102,216–149,424]` | **−30%** |
| completion tokens | 12,160 `[11,664–12,952]` | 10,535 `[9,562–11,365]` | **−13%** |
| LLM calls | 18 | 19 | +8% |
| wall | 1,922 s | 1,938 s | +0.8% |

The ranges **do not overlap** — the off arm's cheapest trial cost more
than the on arm's most expensive. The saving comes from the *planner*,
not the critic: a tooled planner (1.0 → 3.3 calls) grounds its plan in
the code, and the researcher then converges in ~2 fewer iterations
(14.7 → 12.7). A tool loop resends its whole history each iteration, so
the iterations removed are the most expensive ones.

**It is more accurate — when there is something to catch.** Driving the
critic directly against research carrying planted false claims (n=72):
100% caught tooled vs 0% untooled, 100% precision, zero silent
corrections. A separate full-council run with a deliberately stale
design doc found *no* correctness difference, and the reason is worth
knowing: the researcher read the stale doc and cross-checked it against
the code anyway. The researcher has tools in both arms, so a stale doc
next to readable code does not produce wrong research. **The
correctness benefit is real but conditional** — it needs research that
is actually wrong, which a tooled researcher rarely produces.

**Turning it off** is supported and tested:

```bash
claude-consultants config set-tools --all-roles false --cwd "$(pwd)"
```

Worth knowing before you do: the cost argument for turning it off did
not survive measurement.

### The sandboxed shell (`--shell`, plan E)

A council can only read unless a run asks for the shell. With `--shell`
(on `consult` or `follow-up`) the researcher, tool_executor and coder
lanes get `run_command`, and so do the critic and meta-critic, each
bound to a lane of its own (`critic:<n>`, `meta_critic:0`) with a lane's
extra turns (14 / 13), so a judge can run the check itself instead of
sending a lane back for it. The planner, synthesizer and adversary never
do, since a shell's state belongs to a lane.

```bash
claude-consultants consult --message "do the tests in tests/test_x.py pass on dev?" \
  --cwd "$(pwd)" --shell
claude-consultants follow-up <sid> --message "run them and see" --shell
claude-consultants shell-preflight          # can this host do it, layer by layer
claude-consultants config set-shell --default always   # every run gets it
```

**What a command sees** (the default `read` mode): the project and the
other roots read-only at their real paths, a private writable
`/scratch` (one per lane, kept between its commands, under
`<cwd>/.claude-hooks/consultants/<sid>/lanes/<lane>/`) and `/tmp`, no
network (`lo` only), no host home directory (`$HOME` is an empty
tmpfs), an allowlisted environment (no tokens, keys, `OLLAMA_*`,
`SSH_AUTH_SOCK`), and per-command limits: 120 s by default (a call may
ask up to 600 s), 4 GiB memory, 256 processes, 400% CPU, 4096 open
files, 1 GiB per file. Output is capped at 20,000 characters, head and
tail kept, with the harness's truncation marker.

**How it is built** (Linux, `claude_hooks/sandbox/linux_bwrap.py`; the
static launcher below replaces the middle three) — programs that each
set one layer and `exec` the next:

```
systemd-run --scope -p MemoryMax= -p TasksMax= -p CPUQuota=   cgroup
  prlimit --core=0 --nofile= --fsize=                         rlimits
    setpriv --reuid=65534 ... --nnp --bounding-set=-all       nobody, no caps
      bwrap --unshare-all ... --seccomp FD                    namespaces, fresh root
        <command>
```

Two orders in it were measured on solidpc and are not stylistic. Root
running `bwrap --uid 65534` maps the inside uid back to the caller's,
so a file written inside belonged to host uid 0: the engine drops to
nobody *before* bwrap. And `/root/.claude.json` is world-readable on
that host, so being nobody does not protect it — not mounting it does,
which is why the root is a fresh tmpfs (remounted read-only once set
up) rather than a read-only bind of `/`. The seccomp program
(`claude_hooks/sandbox/seccomp.py`, generated in Python and read by
bwrap from an fd) refuses `mount`, `unshare`/`setns`, `clone` with any
`CLONE_NEW*` flag, `ptrace`, `bpf`, `io_uring`, `kexec`, keyrings,
module loading, `TIOCSTI` and raw sockets with `EPERM`, and kills a
foreign-architecture or x32 call. Landlock is optional and absent on
solidpc.

**A missing layer means no shell, never a weaker one.** A run asking
for the shell on a host that cannot sandbox it is refused before it
starts (HTTP 409 naming the layer); `shell-preflight` lists every layer.
Windows (AppContainer + Job Object) and macOS (Seatbelt) are plan E7
and not built: those hosts report the shell unavailable.

**Permissions.** `run_command` goes through the ladder per call, by a
cost/reach table (`claude_hooks/sandbox/classify.py`), because the jail
— not the table — is the safety boundary: reading and test runners
(`ls`, `git log`, `pytest`, `cargo test`, ...) are `auto`; interpreters,
builds and anything unknown are `ask_assistant`; a command that can
spend money (`aws`, `kubectl`, `runpod`, `curl`, ...) is `ask_human`
except that with no network it cannot, so it is `ask_assistant`; a call
asking more than 120 s is `ask_assistant`. `[tools.permissions]` and
`POST /control` still win over the table.

**Inheritance.** A follow-up that turns the shell on banks it on the
consultancy: later follow-ups keep it until one sends `--no-shell`.
Every answer of a run with the shell ends with
`shell: enabled since <the ask | follow-up #k | config> (read, net none)`,
so an inherited shell is never invisible.

**Restarts.** A council suspended mid-command resumes with its shell.
The command itself died with the engine (`--die-with-parent` and the
scope), and is never re-run — commands are not idempotent. The lane's
next result opens with a note naming the interrupted command; its
partial writes stay in `/scratch`.

**Disk.** A lane refuses to run when the disk holding its scratch is
below max(20 GiB, 10%) free, or its `/scratch` is over 2 GiB
(`--lane-disk-gib`). Scratch dirs go with the session's other files.

**The session store is masked.** `<root>/.claude-hooks/consultants/` is
an empty tmpfs inside every command, so a lane never sees another lane's
scratch or view, nor the session's transcripts and checkpoints.

#### Write mode (`--shell write`): a private worktree per lane

On a git root, `--shell write` gives each research lane its own **git
worktree**, bound at the repo's real path, so it can edit, build, run
the tests and commit — try a fix, not just describe it. The user's tree
is never written. (`claude_hooks/sandbox/views.py`.)

- **Base.** One snapshot of the user's tree per session — HEAD plus
  uncommitted and untracked, non-ignored files — written as a commit
  under `refs/claude-hooks/council/<sid>/base` (never `refs/stash`). A
  repo with more than 256 MiB of untracked files is refused (the base
  would hash them all into the object store).
- **View.** Created on the lane's first command (about 0.7 s on a small
  repo). Ignored entries (`.env`, `node_modules`, ...) are mounted
  read-only from the original, except caches a command recreates
  (`__pycache__`, `.pytest_cache`, ...) and anything holding the session
  store. Inside, git works against the view: the common git dir is
  mounted read-only at `/council/git`, the worktree's admin dir writable
  inside it, and new objects go to a lane-private directory — so `git
  commit` inside cannot touch the user's refs or object store. The
  lane's file tools (`read_file`, `grep`, ...) read its view too, with
  paths mapped back to the real ones in their answers.
- **When the council ends** every view is frozen: its changes against
  the base are captured to `lanes/<lane>/changes.patch` and the worktree
  is removed. Nothing big outlives a council, and nothing is ever
  mounted in the host namespace (the view is bound only inside each
  command's own mount namespace). The answer gains a **"Sandbox
  changes"** section listing each lane's files and patch.
- **Then:**

  ```bash
  claude-consultants changes <sid> [--lane L] [--diff]
  claude-consultants apply <sid> --lane L [--dry-run] [--3way]
  claude-consultants discard <sid> --lane L | --all
  claude-consultants sandbox ls                 # every live or held view on this host
  claude-consultants sandbox gc [--dry-run]
  ```

  `apply` checks first (`git apply --check`) and refuses a patch that no
  longer fits the tree as it is now; it never touches the index unless
  `--3way` is given. A held patch not applied or discarded within
  `[tools.shell] held_ttl_days` (7) moves to `<sid>/expired/` — kept,
  never silently deleted.
- **Crashes.** A host registry (`~/.claude/consultants-sandbox-views.json`)
  lists every live or held view. At engine start, before councils resume,
  and hourly from the idle reaper, views of councils that are not running
  are frozen to patches (a view cut short while being created is
  removed); resuming councils keep theirs. A `kill -9` of the engine in
  the middle of a command leaves no process, unit, mount or worktree
  behind (`tests/test_council_shell_escape.py`).

- **The coder** (when the role is on) gets a view of its own, lane
  `coder:<n>`: `write_file` lands in it (paths from the repo root) and
  it has `run_command` there, so it runs the tests it writes; its files
  are in the "Sandbox changes" patch like a lane's, and the synthesizer
  is told which commands ran (`RUN: …`) or that nothing did — then the
  code is unverified. Without `--shell write` it writes to `coder-out/`
  as before.
- **Room.** Researcher loop caps (iterations / tools stripped after) are
  low 6/4, medium 8/6, high and xhigh 40/32, max 80/72. A lane with
  `run_command` gets `max(10, iters // 2)` more of both (xhigh: 60 / 52)
  — writing, running and fixing takes turns of its own. Runs 3 and 4
  (xhigh, 16 turns with the shell) had most lanes cut by the cap while
  still reading; run 5 (45 with the shell) still capped a
  deepseek-v4.1-flash lane that was writing and running probes. The coder's own loop is 12 turns, 60 with its write-mode
  workspace. Near the end (turn 54, or 6) it loses every tool **but
  `write_file`**, and while it has written nothing it is reminded every
  12 (or 4) turns, more firmly each time. In run 8 a coder lost
  `write_file` at turn 54 with nothing written, after a single ignored
  reminder at turn 12. A planner task that names more than two ledger
  findings is split into lanes of two, at most four lanes in all,
  because run 8's one task covered six findings.
  A probe in `/scratch` whose relative import (`./sdk/…`) missed gets a
  hint naming the absolute path to import. Imports resolve from the
  script's own directory, not from the cwd.

#### Write scopes (`--write-scope PATH`): a reflink clone per lane

A tree that is not a git repo, or a huge one, gets a writable view of
**only the directories you name** (`claude_hooks/sandbox/clone_views.py`):

```bash
claude-consultants ask "fix the quantize script and run its self-test" \
  --cwd "$(pwd)" --shell write --write-scope scripts [--write-scope conf]
```

- **View.** Each lane's first command clones every scope with
  `cp --reflink` into the session store, and the clone is bound
  read-write at the scope's real path; the rest of the root and the
  other roots stay read-only. On XFS / btrfs a clone shares the
  original's data extents, so it costs metadata only. Measured on
  backup_models (`scripts/`, 4,745 entries / 136 GiB,
  `scripts/bench_clone_views.py`): 0.5–1.4 s and up to 4 MiB per lane,
  the first lane of a cold cache included. A clone against a cold cache
  reads every file's extent map from disk (13–18 s for that first lane),
  so the run starts reading them when it is submitted
  (`clone_views.prewarm()`, a FIEMAP count per file, 10–14 s here) and
  the first lane waits for that read rather than repeating it; councils
  recorded 13–29 s before their first command, and at 13 s the first
  lane took 0.57 s (`--prewarm-lead`). The very first clone of a scope
  ever also costs the filesystem a one-time ~270 MiB of shared-extent
  metadata, which later clones do not pay again. A filesystem that cannot reflink falls back to a plain copy
  only while the scope is under `[tools.shell] lane_disk_gib`; a bigger
  scope is refused, as is one over 250,000 entries. The session store is
  never cloned. With a scope, write mode uses clones even on a git root,
  which is the way to give a big repo a cheap view of one part.
- **When the council ends**, each clone is checked against the manifest
  taken when it was made. Size, mtime and ctime are compared, so a
  `touch -d` that restores mtime is still caught. The changed files are
  moved into `lanes/<lane>/held/` and the clone is removed. A review
  diff goes to `changes.patch`.
- **apply** copies the held files back, deletes what the lane deleted,
  and gives each file its original owner. It refuses as a whole when any
  of those files changed in your tree since the clone. A deleted
  directory you have since added files to is kept, and `apply` names it.
  There is no `--3way`, because the held changes are files, not a git
  patch. `changes`, `discard`, `sandbox ls|gc` and the TTL work as for
  worktrees.
- The lane's file tools read its clone for paths under a scope, given
  as relative or absolute paths, and the paths are mapped back in their
  answers. The coder gets a workspace only when a scope is the whole
  root.

**Toolchains** (`claude_hooks/sandbox/toolchains.py`). The host's own
`node`, `bun`, `deno` and `go` come first on the jail's PATH, found as
the engine's user would find them: its PATH, then `~/.bun/bin` and the
other usual per-user install dirs. A binary the sandbox user can reach
is bound in place; for `node` and `go` that is the install prefix, so
`npm` finds its `lib`. One under a directory it cannot traverse, such
as a mode-700 home, is mirrored once into
`/var/cache/claude-hooks-sandbox/toolchains/<tool>-<key>`, which is
root-owned and world-readable (`CLAUDE_HOOKS_SANDBOX_TOOLCHAINS`
overrides the location). Before this, the jail ran `/usr/bin/node`
v12 and had no bun. The tool text names what was found, and for JS
gives the vitest recipe: `--configLoader runner`. Without it, vite
writes its bundled config beside the config file, into the read-only
tree, and fails with EROFS.

**The launcher.** Where the static `council-sandbox` binary is installed
and verifies, the default `backend = "auto"` runs commands through it
instead of `prlimit → setpriv → bwrap`: one binary, no dependencies,
built from `native/council-sandbox` (Rust, musl, static — the fork's
launcher needed glibc 2.34 and never started on bullseye). It reads the
same mount plan as bwrap, with `--drop-to` and `--rlimit`; the escape
suite runs every test through both. `scripts/deploy.py` installs it to
`~/.claude/claude-hooks-sandbox/council-sandbox` only as the pinned
build (`claude_hooks/sandbox/launcher_pin.json`: the host's own
reproducible build when it hashes to the pin, else the release asset
`council-sandbox-v<version>`, checked against the same hash), and the
engine refuses a copy that does not match, is not static, or that
anyone but its owner could replace. `verify_deploy.py` runs escape
attempts through the backend councils will use. Rebuild and re-pin
after a source change with `scripts/build_council_sandbox.py --pin`.

Not yet: views of non-git trees (reflink / overlay), Windows and macOS
(`docs/PLAN-council-cerebriline.md` §5).

### CLI

If you don't want the AskUserQuestion walk-through (e.g. scripting,
ssh, CI), every change has a direct CLI:

```bash
# Inspect
claude-consultants config show

# Roles
claude-consultants config set-role planner --model gemma4:31b-cloud
claude-consultants config set-role researcher --enabled true
claude-consultants config set-role critic --ctx 32768
claude-consultants config set-role researcher --add-model glm-5.1:cloud
claude-consultants config set-role researcher --remove-model glm-5.1:cloud
claude-consultants config set-role researcher --clear-extras
claude-consultants config set-role synthesizer --add-model glm-5.1:cloud  # failure fallback

# Globals
claude-consultants config set-effort xhigh
claude-consultants config set-service-mode always-on
claude-consultants config set-idle-timeout 1800

# Review loop (consultancy followup cap + per-approval grant size)
claude-consultants config set-max-followups 4   # auto-followup cap (>= 0)
claude-consultants config set-allow-extra 1      # grant per approval (>= 1)

# Cross-session memory store (M8 + M14)
claude-consultants config set-store --enabled true --backend sqlite_vec
claude-consultants config set-store --recall-limit 7
claude-consultants config set-store --add-effort medium     # enable at the medium tier too
claude-consultants config set-store --pgvector-dsn 'postgresql://u:p@host:5432/db' \
    --pgvector-table consultants_store

# TTL knobs (per namespace; 0 / negative = never expire)
claude-consultants config set-store-ttl --enabled true
claude-consultants config set-store-ttl --research-days 14 --tool-results-hours 6
claude-consultants config set-store-ttl --project-days 0     # explicit "never"
claude-consultants config set-store-ttl --refresh-on-read false --jitter-pct 0.0

# Distillation knobs (M14 sweep + #215 pacing)
claude-consultants config set-store-distillation --enabled true \
    --model gemma4:31b-cloud --add-fallback-model glm-5.3-flash:cloud
claude-consultants config set-store-distillation --sweep-interval-seconds 1800 \
    --min-entries-per-distillation 5
claude-consultants config set-store-distillation --max-groups-per-sweep 3 \
    --pace-seconds-between-distillations 10

# Coder language routes (opt-in coder role; M11b skill-eval)
claude-consultants config coder set python --primary glm-5.1:cloud \
    --fallback kimi-k2.6:cloud
claude-consultants config coder set-default --primary glm-5.1:cloud

# Tool surface (registry / uniform role access / git history / rungs)
claude-consultants config set-tools --all-roles false   # researcher-only
claude-consultants config set-tools --git true          # git history tools
claude-consultants config set-tools --default-level auto
claude-consultants config set-tools --permission write_file ask_assistant
```

**The approval channel (M-A, wired 2026-08-02).** The two `ask_*`
rungs behave differently on purpose:

| rung | behaviour |
|---|---|
| `ask_assistant` | **auto-approves and never stalls.** Records a `tool_approval_auto` event so the call is visible and the rung can be tightened afterwards. A round-trip per write per lane would burn tokens for a verdict that is yes by construction. |
| `ask_human` | **parks the lane** — the only rung that can stall, which is why it is reserved for spend. Blocks inside the tool executor, so N×M x-tier siblings keep running. |

A parked call surfaces two ways: `status <sid>` grows a
`pending_tool_approvals` array (present **only** while parked), and the
event stream emits `awaiting_tool_approval` (kept by `--milestones`).
Each carries `request_id`, `tool`, `arguments`, `cwd`, `reason` and
`deadline_ts` — the plan's rule that "an approver cannot judge
`sh -c "..."` on its own".

Answer it:

```
claude-consultants tool-ack <sid> --allow
claude-consultants tool-ack <sid> --deny --reason "not worth the spend"
claude-consultants tool-ack <sid> --allow --request-id tap-3
```

`--allow` / `--deny` is required — there is no default verdict.
`--request-id` is optional and answers the oldest pending request when
omitted.

**Answer the class, not the call.** A per-call verdict does not survive
council scale. The first live run parked four `read_file` requests in
90 seconds — three of them the same file, from three x-tier researcher
lanes — and what nobody answers is *denied* at the deadline, so a queue
you can't keep up with is a run that quietly degrades. Two mechanisms:

*Coalescing* is automatic. Concurrent lanes asking the identical
question join one request; `waiters: 3` on the entry says how many
lanes one answer releases. Authorization is per **council**, so it does
not matter which role asked.

*Standing grants* are the answer's scope:

```
claude-consultants tool-ack <sid> --allow --all-of-tool
claude-consultants tool-ack <sid> --allow --all-matching 'src/**'
claude-consultants tool-ack <sid> --deny  --all-matching '*.env'
```

`--all-of-tool` covers every future call to that tool; `--all-matching`
covers calls whose target matches the glob (matched against `path` /
`file` / `file_path` / `root` / `dir` / `pattern`, whichever the call
carries — a call with no establishable target never matches a glob
rule). Installing a rule also **releases the already-parked requests it
matches**, so siblings don't sit out the deadline for a decision that
has been made. Active rules appear in `status` under
`tool_approval_grants`; a later rule overrides an earlier one, so a
blanket allow can be narrowed by a specific deny mid-run. A standing
*deny* is worth having on its own: it stops a model that keeps retrying
a forbidden path from parking a lane on every attempt.

If a run needs standing grants to stay tolerable, the rung is usually
wrong. `ask_human` is for spend and irreversibility; reads, greps and
sandboxed writes belong on `auto` or `ask_assistant`, which give the
audit trail without the stall.

**Timeout denies**, after `tools.approval_timeout_s` (default 600 s,
minimum 180 s, `set-tools --approval-timeout`). The floor is there
because a shorter deadline is un-answerable rather than strict: the
request has to be polled, relayed to a person and decided, and Claude
Code's own turn latency eats most of a minute before anyone has read
the tool name. A deadline nobody can meet is `deny` that also costs the
wall-clock — and against a council that runs 30–60 minutes, three
minutes is not a meaningful delay. `set-tools` rejects a lower value;
a hand-edited TOML is raised to the floor with a warning rather than
taking the council down over it. The lane gets `error: tool 'X' was not
approved`, the model reroutes, and the council finishes degraded with
the denial recorded. This is the plan's decision-table row 7: absence
of an approver never authorizes spend. A denial is always a tool-result
string, never an exception — a refused tool teaches the model to try
another route rather than crashing the lane.

None of this is reachable on a default config: every built-in and git
tool declares `auto`, `default_level` is `auto`, and nothing is pinned,
so the gate stays a dict lookup that never touches the channel.

**Not yet implemented:** the plan's "keep it resumable" refinement — a
late approval re-running *that lane* from a durable checkpoint. Today a
timed-out lane reroutes and the run finishes degraded.

```
claude-consultants config set-tools --clear-permission write_file
claude-consultants config set-tools --enabled false     # pre-registry surface

# Discover what's available
claude-consultants config list-models
```

`config list-models` calls Ollama's `/api/tags` and filters to
tools-capable models — what the council can actually use as a role
model.

### Config scope — user-global vs per-project

Two on-disk files back the config, layered defaults < user-global <
per-project:

- **user-global** — `~/.claude/consultants-config.toml`.
- **per-project override** — `<cwd>/.claude-hooks/consultants.toml`.
  When present and active it shadows user-global key-by-key (deep
  merge), and the **engine reads it on every consult** from that cwd.

Whether the per-project file is active is governed by a per-project-
scoped directive that lives *only in that file*:

```toml
# .claude-hooks/consultants.toml
override_user_global = true   # this file is the active config (default)
                              # false → ignored everywhere; fall back to user-global
```

The flag is **on** by default when a new per-project file is created,
and a legacy file missing the key is treated as on (preserves the
historical "project wins" behavior). It is **not** a user-global
setting — it has no meaning outside a per-project file.

**Bootstrap a per-project config.** The repo ships
[`.claude-hooks/consultants.example.toml`](../.claude-hooks/consultants.example.toml)
— a committed, placeholder-only snapshot of the full schema (secrets
like the pgvector DSN are commented out, and `override_user_global` is
shown set to `true`). Start a per-project config either way:

```bash
# Option A — copy the committed template, then edit models / effort / store
cp .claude-hooks/consultants.example.toml .claude-hooks/consultants.toml

# Option B — let the CLI create it (a full snapshot of your effective config)
claude-consultants config set-override-user-global on --cwd "$(pwd)"
# …or any project-scoped set-*, which also creates the file:
claude-consultants config set-effort xhigh --project --cwd "$(pwd)"
```

The real `<project>/.claude-hooks/consultants.toml` is **gitignored**
(it carries host-specific secrets); only the `.example.toml` template is
committed, mirroring the `config/claude-hooks.{json,example.json}`
convention.

**Write scope is automatic.** With no flags, a `config set-*` writes:

- the **per-project** file when one exists *and* its flag is on
  (the active scope), else
- **user-global**.

Override the auto-resolution explicitly:

| Flag | Effect |
|---|---|
| `--project` | Force the per-project file (created as a full snapshot if absent). |
| `--user` | Force user-global, ignoring any active per-project file. |
| `--cwd <dir>` | Project root to resolve against (default: current directory). |

`config show` (and `config coder list`) default to the active scope at
the current directory; pass `--user` to force the user-global view.
Every config command emits an `active_config` block in its JSON
(`scope`, `override_user_global`, `project_config_path`,
`project_file_exists`) and prints a one-line scope notice on **stderr**
whenever a per-project file is in play, so you always know which file a
write landed in.

Flip the directive with the dedicated verb (inherently project-scoped —
no `--user`/`--project`):

```bash
# Make the per-project file the active config (creates it if absent)
claude-consultants config set-override-user-global on  --cwd "$(pwd)"

# Dormant: engine + every config command ignore the file, use user-global.
# The file's own content is preserved, so flipping back on restores it.
claude-consultants config set-override-user-global off --cwd "$(pwd)"
```

Per-project files are **full snapshots** (not sparse diffs): the first
project-scoped write captures the entire effective config, so
user-global no longer "shows through" for those keys afterward — the
stderr notice makes this visible. `set-idle-timeout` is the one
exception — it writes `config/claude-hooks.json`, not the consultants
TOML, so it has no scope flags.

Both files are hand-editable if you prefer; the CLI is a typed wrapper
around the same dataclass + TOML round-trip.

### Interactive installer

`install.py` calls `_setup_consultants_store()` after the engine is
wired. The default flow auto-detects an embedder from the main
recall pipeline's `providers.pgvector` or `providers.sqlite_vec`
block in `claude-hooks.json` and copies it into the consultants
config — no questions asked, M14 defaults stand. If you want to
tune TTL / distillation knobs at install time instead of discovering
the CLI afterwards, answer **yes** to the
"Customize TTL + distillation knobs now?" prompt and it walks
through every knob with the current default as the fallback.

---

## Cross-session memory (M8 store + M14 distillation)

The optional `[store]` block wires a LangGraph
[`BaseStore`](https://langchain-ai.github.io/langgraph/concepts/persistence/#stores)
into every researcher + synthesizer turn. Two questions it answers
across sessions: *"did anyone in the same project already research
this?"* (peer-findings recall before researcher draft) and *"what
durable knowledge can we keep when the per-session transcript
expires?"* (distillation on TTL).

### The four namespaces

| Namespace                  | Lifetime         | Default TTL | Written by                              | Read by                                                                       |
|----------------------------|------------------|-------------|-----------------------------------------|-------------------------------------------------------------------------------|
| `(sid, "research")`        | per-session lane | 30 days     | researcher REPORT (verified citations)  | sibling researcher lanes via `peer_findings`; reaper as the distillation source |
| `(sid, "tool_results")`    | per-session tool | 24 hours    | tool_executor (when role enabled)       | researcher REPORT prompt (#216 stable per-lane key)                            |
| `("project", project_id)`  | per-project     | never       | M14 reaper at distillation              | future sessions in the same project (`project_id` = `sha256(cwd)[:12]`)        |
| `("user", user_id)`        | user-global      | never       | (no writer yet — reserved for future)   | (no reader yet — reserved for future)                                          |

The store is **effort-gated** via `enable_at_efforts`. The default
`["high", "max", "xmedium", "xhigh", "xmax", "xauto"]` keeps the
lower tiers (`low`, `medium`) on the zero-cost no-store path. M12
parity stays green because `medium` (the default effort) is not in
the gate.

### Episodic → semantic via M14 distillation

Per-session research is **episodic** memory — high-detail, tied to
the session, expires fast. Cross-project knowledge is **semantic**
memory — distilled, durable, useful across sessions. M14 wires the
consolidation between them:

```
                            ┌─ daemon thread sleeps in 0.5 s slices ─┐
                            │     (interval default = 3600 s)        │
sweep tick ─────────────────┴────────────────────────────────────────┘
   │
   ▼
provider.expire_before(before_iso=now - 5 min, limit=1000)
   │
   ├─ Group rows by (sid, kind):
   │
   ├─ For "research" group with N ≥ min_entries_per_distillation:
   │    1. Build distillation prompt from rows (≤ max_session_entries)
   │    2. Call distiller LLM: primary → fallback chain
   │    3. project_id = sha256(cwd_from_meta)[:12]
   │    4. Write summary → ("project", project_id) with provenance
   │    5. provider.delete_by_hashes(originals)
   │
   └─ For "tool_results" group: delete unconditionally (no distillation)
```

**Critical invariant**: research originals are deleted **only after
a successful distillation write to the project namespace**. Failed
distillation (every model in the chain raised) keeps the originals
in place — the next sweep tick retries. This survives transient
cloud flaps, OOM kills, and signal-interrupted writes (#212).

`tool_results` is dropped at TTL without distillation — cheap to
recompute and nothing worth keeping beyond the session window.

The distillation prompt is in `consultants/engine/distillation.py`;
borrows the rubric shape from
[`claude_hooks/reflect.py`](../claude_hooks/reflect.py) (retain
citations + decisions, drop process narration / dead ends).

### Recall — what the researcher sees

When the store is wired in, every researcher draft sees a
`## peer_findings` block in its prompt — top-K (default 5) results
from a hybrid recall across the project's research namespace. The
block lands **above** the question so the model treats it as
context, not as a finding to re-derive. Recall results passing the
TTL filter trigger a `refresh_expires_at` UPDATE when
`refresh_on_read = true` — "if it's still useful, keep it".

### #215 reaper pacing

The default-on flip stamped every existing session with the same
30 d expiry within one minute. Without pacing knobs, the reaper
would have fanned a hundred sessions into a single sweep tick and
saturated the embedder. Three knobs space the work out:

- **`store.ttl.jitter_pct`** — spreads cohorts at write time.
  `expires_at = now + ttl * (1 + uniform(-jitter, +jitter))`.
  Default 0.1 (±10 %); set to 0.0 for deterministic expiry
  windows.
- **`store.distillation.max_groups_per_sweep`** — caps
  *successful* distillations per tick. Cost-gated skips and
  tool_results deletes don't count. Default 5; rolls overflow to
  the next sweep with originals intact.
- **`store.distillation.pace_seconds_between_distillations`** —
  inter-call sleep within one tick, sliced 0.5 s for shutdown
  responsiveness. Default 5 s.

### Backend choice

- **`sqlite_vec` (default)** — single file at
  `~/.claude/consultants-store.db`, no daemon dependency, FTS5 +
  vec extension for hybrid recall. Lowest-friction.
- **`pgvector`** — shares the Postgres your main recall pipeline
  already uses. Dedicated table (default `consultants_store`)
  keeps consultants writes separate from `memories_<model>`.
  Higher throughput, KG relations available.
- **`memory`** — LangGraph's bundled in-process store. No
  durability, no cross-session memory. M14 reaper short-circuits
  on this backend (nothing to sweep). Use it for debugging.

### Operational knobs at a glance

| Verb                      | Question it answers                                                        |
|---------------------------|----------------------------------------------------------------------------|
| `set-store`               | Should the store run? What backend? At which effort tiers? Which embedder? |
| `set-store-ttl`           | How long does each namespace's data live? Refresh on hit? Cohort spread?  |
| `set-store-distillation`  | When is the reaper sweep? Which model distills? How much load per tick?    |

All three are also exposed via the `/consultants config` skill
walkthrough — `claude-consultants config show` dumps the current
state so the skill knows what to default each prompt to.

---

## Reading a session

Each session lives at `<project>/.claude-hooks/consultants/<sid>/`:

```
csl-2026-05-08-1520-3f9a/
├── summary.md          ← synthesizer's final answer + YAML front-matter
├── transcript.md       ← full role transcript with tool calls inline
├── metadata.json       ← per-role token + timing + retry data
└── transcript.db       ← SQLite sidecar (LLM message threads)
```

`summary.md` is what `/consultants show <sid>` prints. It's
markdown with YAML front-matter; tools that already parse YAML
(Caliber's `score-refine.ts`, OpenWolf's `cerebrum.md` parsers,
etc.) round-trip it cleanly.

`transcript.db` is **not** committed by default — `.gitignore`
covers `.claude-hooks/consultants/` because the db carries full
LLM payloads (system prompts, tool results, intermediate model
reasoning) that are sensitive to the project. The
`docs/benchmarks/<label>/` exception is opt-in committed as
public-audit data; per-session live artifacts under
`.claude-hooks/` are not.

To inspect the events table directly:

```
claude-consultants show <sid> --raw
```

Dumps each `llm_call` / `node_enter` / `node_exit` / `tool_call`
event as one JSON object per line. Schema:
[`docs/consultants-transcript-db-schema.md`](consultants-transcript-db-schema.md).

### The dashboard

The engine serves a read-only dashboard at
`http://127.0.0.1:38095/dashboard`. To reach it from the LAN, run
`claude-consultants config set-dashboard-host 0.0.0.0` (or this host's
LAN address; `off` undoes it) and restart the engine. The engine then
also listens there. A client that is not on loopback gets only the
dashboard routes (`/dashboard`, `GET /v1/dashboard/councils[/<sid>]`,
`GET /v1/consult/<sid>/events`, `/v1/health`) and a 403 for everything
else, so the LAN can watch councils but never start, steer or cancel
one. It lists
every council on the host, running and past, with status, project,
effort and duration, and filters by status or by text in the question or
sid. Selecting a council shows:

- per-role progress (live councils);
- the lanes table: model, LLM calls, tool calls, commands, tokens, time,
  and how the lane ended (D7);
- the commands that ran;
- the answer;
- the timeline of runtime events (node boundaries, injects, rewinds,
  guard trips). A running council's timeline follows its SSE stream;
- **Messages**: what the roles handed each other, in order. The
  planner's plan goes to the researchers, each lane's report to the
  critic and synthesizer, the critic's verdict to the next round or to
  synthesis, and the answer to the user. Each card names its sender and
  recipients, the verdict and confidence, how the lane ended, the
  tokens, and any typed record (`[protocol] typed`) as labelled fields.
  The control signals between the cards (injects, rewinds, the
  adversary checkpoint, decision scores, guard trips) are one line of
  plain words each. "What it was given" shows the start of the role's
  opening request. Any of its LLM calls opens in full: system prompt,
  every message, tool calls with their arguments, tool results, harness
  notes, thinking, and the answer. A call can be linked as
  `#<sid>/messages/call=<id>`.

Questions, answers and messages are rendered as markdown. JSON in a
message, such as typed records, tool arguments or event payloads, is
shown as labelled fields, with the raw JSON one click away. A decision
seam in `[decision] shadow` is never shown: its scores are recorded to
be compared later with what the reviewer did without seeing them. `/`
redirects to `/dashboard`. The proxy dashboard (:38081) links here from
its header when `hooks.consultants.engine_url` is set, on the host the
browser used.

`/v1/sessions` covers one project at a time, so the list comes from a
host-wide index at `~/.claude/consultants-councils.db`
(`CONSULTANTS_COUNCIL_INDEX` overrides it). Every in-flight registration
writes a row and every settled run updates it. On engine start, a
background backfill indexes older councils from the projects the host
already knows: `~/.claude.json` projects, in-flight cwds and sandbox
registry repos. A council that ran with `--cwd` somewhere else is found by:

```
curl -X POST 127.0.0.1:38095/v1/dashboard/index/backfill \
     -d '{"scan": ["/srv", "/shared"], "max_depth": 5}'
```

The index only points at the project's own files and is never the record
itself. A row whose session directory is gone shows as `missing`. A row
indexed as running that no engine runs and no in-flight record will
resume shows as `lost`. JSON: `GET /v1/dashboard/councils?limit=&status=&q=`,
`GET /v1/dashboard/councils/{sid}?since=&full=1` (`full` keeps the
per-call events), `GET /v1/dashboard/councils/{sid}/messages`,
`GET /v1/dashboard/councils/{sid}/calls/{event_id}`.

---

## Picking models

Empirical model evaluation lives in:

- [`docs/benchmarks/index.md`](benchmarks/index.md) — the **benchmark
  index** (start here): links to every family + a metric glossary.
- [`docs/benchmarks/EVALUATION.md`](benchmarks/EVALUATION.md) —
  the council-role protocol (run + grade + compare across models)
- [`docs/benchmarks/council-role-sweeps.md`](benchmarks/council-role-sweeps.md)
  — the per-model results.
  Seven labels as of 2026-05-07: `kimi-k2.6-cloud`,
  `gemma4-31b-cloud`, `glm-5-1-cloud`, `qwen3-5-cloud`,
  `qwen3-5-397b-cloud`, `minimax-m2-7-cloud`, plus the
  `kimi-k2.6-cloud-pre-harden` retroactive baseline. Each label
  carries `smoke`, `audit-medium`, and `audit-high` runs with
  `summary.md` + `transcript.md` + `metadata.json` + `results.md`.
- [`docs/consultants-benchmarks.md`](consultants-benchmarks.md) —
  the canonical query set (3 locked queries) used by the
  benchmark runner.

The two configurations recommended on the dev hosts as of v1.1.0:

```toml
# Mixed config (used as the v1.1 default after 2026-05-07 audits)
[roles.planner]      model = "gemma4:31b-cloud"
[roles.researcher]   model = "gemma4:31b-cloud"
                     extra_models = ["glm-5.1:cloud"]   # x-tier fan-out
[roles.critic]       model = "glm-5.1:cloud"
                     extra_models = ["gemma4:31b-cloud"] # xmax fan-out
[roles.synthesizer]  model = "gemma4:31b-cloud"
                     extra_models = ["glm-5.1:cloud"]   # failure fallback

# Homogeneous kimi config (used in the original v1.1 baseline)
[roles.planner]      model = "kimi-k2.6:cloud"
[roles.researcher]   model = "kimi-k2.6:cloud"
[roles.critic]       model = "kimi-k2.6:cloud"
[roles.synthesizer]  model = "kimi-k2.6:cloud"
```

---

## Lifecycle commands

Most of the time you don't think about session lifecycle — the
engine warms automatically on each consult, reaps on smart-start
idle timeout, and reopens transparently from disk on follow-up.
But when you do need to manage it:

```bash
claude-consultants list-open       # warm sessions in engine memory
claude-consultants reopen <sid>    # restore a closed/evicted session
claude-consultants close <sid>     # release engine memory (reversible — next follow-up auto-reopens)
```

`close` is **not** a "lock the session" — closed sessions auto-
reopen on the next follow-up. It's purely a memory-pressure tool.

An evicted session (about an hour after its last poll) is reopened from
disk by `status`, `result`, `reopen` and `follow-up` alike, with no
`--cwd`: the host-wide council index (`council_index.get()`) records the
project of every run, and `status` / `result` also send the caller's
directory (`?cwd=`) for a council the index never saw. Until 2026-12-04
both read routes' disk fallbacks were stubs, so they answered 404 for
every evicted session while `follow-up --cwd` still worked.

---

## Troubleshooting

### "claude-consultants: command not found"

Same root cause as `/get-advice` — the wrapper isn't on PATH for
Claude Code's bash subprocess. See the [troubleshooting section
in get-advice.md](get-advice.md#claude-advisor-command-not-found)
for the fix; replace `claude-advisor` with `claude-consultants`
throughout.

### Engine endpoint unreachable

```
curl http://127.0.0.1:38095/v1/health
```

If this 200's, the engine's up. If it doesn't:

- **Always-on mode**: check the service unit
  (`systemctl --user status claude-hooks-consultants` on Linux,
  `launchctl list | grep consultants` on macOS,
  `schtasks /query /TN claude-hooks-consultants` on Windows).
- **Smart-start mode**: check the daemon
  (`claude-hooks-daemon-ctl status`); the engine spawns lazily on
  the first request and won't be running until then.

If the service is supposedly up but the health check 503's, look
at the engine log:
`~/.claude/claude-hooks-consultants.log` (rotated by the existing
log_rotator).

### "synthesizer failed: ollama chat HTTP 500"

Three possibilities, in order of likelihood:

1. **Cloud flap on the upstream** — the most common cause. v1.1's
   retry budget absorbs flaps up to ~15 min; if the budget is
   exhausted, the synthesizer fallback chain kicks in. If both
   primary and fallback exhaust their budgets, you get a degraded
   answer with researcher + critic content surfaced. To recover:

   ```
   /consultants followup csl-... compose a final answer from
   the prior research and critic
   ```

   This re-runs only the synthesizer with researcher + critic
   threads warm from `transcript.db`.

2. **Model context overflow** — the synthesizer payload at xhigh
   effort can be 50 KB+ (researcher reports + critic verdict +
   prior history). If the model's `ctx_max` is too small, Ollama
   may 400 / 500. Bump the model's pin via
   `set-role synthesizer --ctx 65536` or switch to a larger model.

3. **Genuine upstream outage** — Ollama Cloud actually down. Check
   the upstream's status page; switch to a different model
   provider via the synthesizer fallback chain or
   `set-role synthesizer --model <other>`.

### Researcher tool-spinning

If the researcher fires many tool calls but never produces a
report (waterfall.txt shows researcher round running to its
iter cap), the question's grounding hint isn't tight enough.
Either:

- re-fire with a tighter `<query>` that names specific path:line
  pointers
- bump effort to `high` so the researcher gets more iters per
  round
- check if the project's pgvector is indexed — `recall_memory`
  with no useful hits leaves the researcher only with grep / read

### Follow-up doesn't carry forward the previous follow-up's question

This is **correct behavior, by design**. Each follow-up has
exactly one `parent_sid`. The follow-up inherits **only that
parent's** role threads — it does NOT inherit any sibling
follow-up's. To chain off a sibling follow-up, point at it
explicitly:

```
/consultants followup csl-<sibling_sid> <next question>
```

The `/consultants followup` skill picks the most recent session
of any status by default, which usually does the right thing.

### Store calls failing with `EmbedderError` / `NullEmbedder`

The store needs an embedder to vectorize content at write + recall
time. The M14 defaults turn the store on without forcing one to be
configured — if the install detected one, it was copied over from
`providers.pgvector` / `providers.sqlite_vec`. If you see
`EmbedderError: NullEmbedder cannot embed` in the engine log:

```bash
# Confirm what's wired
claude-consultants config show | jq '.store'

# Wire one explicitly
claude-consultants config set-store --embedder ollama
# then hand-edit ~/.claude/consultants-config.toml's
# [store.embedder_options] block (url / model / timeout)
```

Or re-run `install.py` and let it auto-detect again from
`config/claude-hooks.json`. The store stays effort-gated, so
disabling it via `set-store --enabled false` is also a valid
escape hatch.

### Distillation backlog never drains

Symptoms: `expire_before` returns the same rows tick after tick,
`max_groups_per_sweep` is doing its job (5 / tick), but a 200-
group backlog will still take 40 ticks (≈ 40 hours) at the
default cadence. To accelerate:

```bash
# Drain faster (shorter cadence, more groups per tick)
claude-consultants config set-store-distillation \
    --sweep-interval-seconds 600 \
    --max-groups-per-sweep 20 \
    --pace-seconds-between-distillations 2
```

Restore the defaults once the backlog clears. If the originals
are *not* worth distilling (e.g. a forgotten benchmark dump from
months ago), set `distillation.enabled = false` for a single
sweep cycle and the reaper deletes them straight away.

### Engine log shows `current transaction is aborted` after store hit

This is the **#218 read-only transaction leak** symptom. Pre-#218,
`PgvectorProvider.expire_before` / `count` / search would leave
the psycopg3 implicit transaction open, blocking concurrent
`ALTER TABLE` from another connection. Upgrade to a build that
includes #218 (commit `40eef61` and later); every read-only
happy-path exit now calls `_read_only_finish()`. Manual recovery:
restart `claude-hooks-consultants.service`.

---

## Implementation pointers

If you want to read the code:

- Skill: [`.claude/skills/consultants/SKILL.md`](../.claude/skills/consultants/SKILL.md) — orchestration logic
- Engine: `consultants/engine/council.py` — graph nodes and
  per-role logic (planner, researcher, critic, meta-critic,
  synthesizer)
- Engine: `consultants/engine/graph.py` — LangGraph state machine
  wiring (Send fan-out, conditional edges, barrier nodes,
  M11c-3 `parent_lane_idx`-routed `_fanout_after_tool_executor`)
- Engine: `consultants/engine/tool_executor.py` — opt-in
  PLAN-REPORT role (default OFF since 2026-05-18; see
  [`docs/consultants-roles.md`](consultants-roles.md))
- Engine: `consultants/engine/tool_executor_defaults.py` —
  `RECOMMENDED_DEFAULT_ON` + flip-history comment block
- Engine: `consultants/engine/coder.py` — opt-in sandboxed
  `write_file` role
- Engine: `consultants/engine/citation_linter.py` — three-layer
  `path:line` verifier (#204 / #205 / #207) with `code_graph`
  fast path
- Engine: `consultants/engine/store.py` — M8 BaseStore adapter
  (researcher peer_findings recall + record)
- Engine: `consultants/engine/distillation.py` — M14 Caliber-style
  distillation; primary + fallback chain
- Engine: `consultants/engine/store_reaper.py` — M14 daemon-side
  hourly sweep (TTL expiry → distill → delete)
- Engine: `consultants/engine/recorder.py` — `transcript.db`
  writer and `load_role_messages` reader
- Engine: `consultants/engine/storage.py` — `summary.md` /
  `transcript.md` / `metadata.json` writers
- Server: `consultants/server/runner.py` — primary + follow-up
  session runners
- Server: `consultants/server/app.py` — FastAPI HTTP surface
- CLI: `consultants/cli.py`
- Config: `consultants/config.py`
- Code-graph query: `claude_hooks/code_graph/enclosing.py` —
  process-global mtime-cached `enclosing_symbol_at` used by the
  CitationLinter
- Tests: `tests/test_consultants_*.py` + `tests/test_citation_linter.py`
  + `tests/test_code_graph_enclosing.py` + `tests/test_tool_executor_defaults.py`
  (~1200 collected; full sweep target stays green)

---

## See also

- [`docs/consultants-roles.md`](consultants-roles.md) — **the
  role-by-role reference** (read first when considering enabling
  `tool_executor` or `coder`)
- [`docs/get-advice.md`](get-advice.md) — when one model is plenty
- [`docs/benchmarks/EVALUATION.md`](benchmarks/EVALUATION.md) —
  evaluation protocol (run + grade + compare)
- [`docs/benchmarks/index.md`](benchmarks/index.md) — the benchmark
  index (all families + metric glossary); council-role per-label sweeps
  live in [`council-role-sweeps.md`](benchmarks/council-role-sweeps.md)
- [`docs/consultants-benchmarks.md`](consultants-benchmarks.md) —
  canonical query set
- [`docs/consultants-skill-eval-protocol.md`](consultants-skill-eval-protocol.md)
  — Consultancy Skill-Eval Protocol v1.0 (coder + stall +
  tool_executor sub-protocols)
- [`docs/consultants-skill-eval-baselines.md`](consultants-skill-eval-baselines.md)
  — model-pick evidence ledger (M11b coder, M11c tool_executor)
- [`benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md`](../benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md)
  — the A/B record behind the 2026-05-18 `tool_executor`
  default-flip back to OFF
- [`docs/consultants-transcript-db-schema.md`](consultants-transcript-db-schema.md)
  — `transcript.db` schema + privacy posture
- [`docs/PLAN-consultants-v1.1-message-history.md`](PLAN-consultants-v1.1-message-history.md)
  — the v1.1 design doc (reference, not a runbook)
- [`docs/caliber-proxy.md`](caliber-proxy.md) — the agent-loop
  runner that backs both `/consultants` and `/get-advice`
- [`docs/RELEASING.md`](RELEASING.md) — when to expect changes to
  `/consultants`
- [`docs/whats-new.md`](whats-new.md) — latest release
  highlights (v1.4); prior releases archived alongside
