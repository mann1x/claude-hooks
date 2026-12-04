# Resource claims

One place where every session on every host says what machine time it is
using: hosts, GPUs, pods, build lanes, the Ollama Cloud account. A session
claims before it uses, waits in a queue when something is busy, and is
woken the moment it is free. Nobody mails anybody "before" and "after".

Code: `claude_hooks/resources/`. CLI: `claude-hooks-res`. MCP tools:
`resource-*` on both memory servers. Tests: `tests/test_resources.py`,
`tests/test_resources_hooks.py`.

## Names

Resources are `/`-separated names; the first segment is the root, which for
a machine is its host name (as `CLAUDE_HOOKS_HOST` / the mailbox spells it):

| name | meaning |
|---|---|
| `solidpc` | the host as a whole (CPU, disks, RAM) |
| `solidpc/gpu0` | the 3090 on solidpc |
| `bs2/gpu0`, `bs2/gpu1`, `bs2/build` | bs2's GPUs, its build lane |
| `eleven2go`, `eleven2go/gpu0` | the Windows bench box |
| `ollama-cloud` | the Ollama Pro account (capacity 2: three connections, the hooks keep one) |
| `pod/<name>` | a rented pod |

Nothing has to be declared. `claude-hooks-res define NAME --capacity N -d
TEXT` adds a capacity (for shared units) and a description.

## Modes

| mode | grants | blocks |
|---|---|---|
| `shared` (`s`) | use alongside others, up to the capacity in units | `exclusive` / `quiet` on the same resource, `exclusive` above it |
| `exclusive` (`x`, default) | sole use of the resource and everything under it | any other claim on it, under it, or `exclusive` above it |
| `quiet` (`q`) | sole use of the resource's whole host | every other claim on that host |

So: `solidpc/gpu0` exclusive leaves `solidpc/gpu1` and a shared `solidpc`
free; `solidpc/gpu0:quiet` is "the GPU, and nobody else does anything on
this host while I measure". A quiet host also stops background work —
the claudemem reindex skips its turn — and every other session that runs
a command there is told so (below).

### Does timing matter? (`--perf` / `--no-perf`)

Every claim can say whether timing matters to it, and should:

| statement | meaning | others |
|---|---|---|
| `--perf` / `perf: true` | a measurement (a benchmark, a latency run) | keep load off the host: no big copies, builds, reindexes |
| `--no-perf` / `perf: false` | a rebuild, a long job, a test run | may copy files, use the network, do light work beside it |
| not stated | nobody knows | `status` shows `perf not stated`; others have to guess |

A `quiet` claim is a measurement by definition, and `--no-perf` on one is
refused. `status`, the MCP tools, the session block and the PreToolUse
note show the statement on every claim (`[perf-sensitive]`,
`[not perf-sensitive]`, `[perf not stated]`). Background work checks
`api.perf_holder()` instead of only quiet claims, so a GPU benchmark
claimed `--perf` also holds back the Stop hook's claudemem reindex, and a
script can ask the same question: `claude-hooks-res perf-check [HOST]`
exits 1 while another session measures there.

Why: on 2026-11-27 opencoti held off copying a model over the network
because a shared GPU claim for an episodic index rebuild did not say it
was not a measurement. `--no-perf` on that claim would have said so.

The statement is the `perf` column of `resource_claims` (1 / 0 / NULL),
added by a migration on the first locked write; older code names its
columns and leaves it NULL.

Several resources in one command are **one claim**, granted all at once
or not at all (`claude-hooks-res wait solidpc/gpu0 solidpc:quiet`): no
half-held claims, and no two sessions each holding what the other needs.

The queue is first come, first served: a claim is granted only when it
conflicts neither with what is held nor with an earlier claim still
waiting, so a stream of small shared claims cannot starve an exclusive one.

**Backfill.** The one exception never delays anyone in the queue. A later
claim goes ahead of an earlier waiter when that waiter cannot start yet
anyway and the later claim will be gone before it could. Each waiter's
*reservation* is the earliest moment it could start: the latest end among
the holders it conflicts with, when enough capacity frees up, and no
earlier than any earlier waiter in its way. A holder with no TTL never
ends. A claim that conflicts with nothing held and whose TTL, counted from
now, ends by the reservation of every earlier waiter it would be in the
way of is granted at once. So **give claims a `--ttl`**: without one a
claim never backfills. The case behind it (2026-11-30): a 2-minute
`solidpc:shared` build sat behind xOllama's queued `solidpc:quiet`, which
was itself waiting for RomulusAI's `solidpc:shared` to end hours later.
The waiting line says how short a TTL would get in:

```
waiting: solidpc:shared conflicts with solidpc:quiet queued before you by
xollama@solidpc — …; a claim with --ttl 176m or less would be granted now
without delaying it
```

`claude-hooks-res check` (and MCP `resource-check`) print the same. A
claim granted this way cannot be extended past that reservation:
`extend` caps it there and says so (`REFUSED … capped at …` when there is
nothing left to add). A waiter can still start later than its reservation
when a holder leaves early and a backfilled claim is still running, but
never later than the reservation itself.

A reservation assumes every claim holds its full TTL: holders until their
end, an earlier waiter from its own reservation for its TTL (an earlier
waiter with no TTL is never done). `status` shows it on every waiting
line as `expected start`.

**Jump (operator-authorized).** When the work cannot wait — a build that
needs 30 minutes beyond the shared holder's end, with a quiet measurement
queued behind — pass `--jump` (MCP `jump: true`) **only when the operator
authorized it**:

```bash
claude-hooks-res acquire solidpc:shared --ttl 90m --no-perf --jump -r "cline build (owner OK)"
#   GRANTED …
#     POSTPONED f1420fd1e4ac: solidpc:quiet of xollama@solidpc — expected start
#     2026-11-30 15:52 UTC (was 15:22 UTC); its waiter is told
```

A jump is granted as soon as it conflicts with nothing held — it never
overrides a holder — and postpones the queued claims it is in the way of.
It needs a `--ttl`, which bounds the postponement. `extend --jump` (MCP
`resource-extend` `jump`) extends past a queued claim's expected start the
same way, lifting the backfill cap.

**Postponed waiters are told.** Each postponed claim gets a `postponed`
event naming who moved it and its new expected start (`claude-hooks-res
events`). Its background waiter — the `claude-hooks-res wait` every queued
claim runs — prints

```
POSTPONED f1420fd1e4ac: expected start now 2026-11-30 15:52 UTC (was 15:22 UTC)
— by ollama@solidpc (solidpc:shared, jumped the queue — cline build (owner OK)) …;
booking kept at position 1
```

and exits 4 with the booking kept, the same wake-up as an extension of
the claim ahead, so the session hears it at once and re-arms the waiter
(`wait --claim <id>`), or keeps waiting through moves with `--no-wake`. An
ordinary extension that moves a waiter's expected start logs the same
event.
Asking again for what the session already holds is not a second claim:
`acquire` answers `ALREADY HELD` with the existing one (exit 0). A second
*job* of the same session — a `run` wrapper or a `--follow-pid` claim,
which follows its own process — is a separate claim, and conflicts with
the session's first like anyone else's (one job per resource), so it
queues behind it. A claim blocked by its own session's same process says
so: that one is never granted until the first is released.

## Using it from a session

```bash
claude-hooks-res status                                   # who holds what, who waits
claude-hooks-res acquire bs2/gpu0 -r "op-101 gate" --ttl 3h  # now, or exit 1 naming the holder
claude-hooks-res wait solidpc/gpu0 -r "KLD run"           # book, block until granted
claude-hooks-res book solidpc/gpu0 -r "KLD run"           # book and return (= acquire --queue)
claude-hooks-res extend solidpc/gpu0 --by 1h              # push a held claim's end (or --ttl 3h)
claude-hooks-res run solidpc/gpu0 -r ppl -- ./llama-perplexity …   # hold exactly for the command
claude-hooks-res release solidpc/gpu0                     # or --claim ID, or --all
```

**Waiting** is a background command: run `claude-hooks-res wait …` with
`run_in_background`; it exits with `GRANTED <id>` the moment the claim is
granted, and that exit is the session's notification. It prints `QUEUED`
with the position and the holder first. Interrupted or timed out
(`--timeout 2h`), it cancels its booking unless `--keep`. When the claim
it waits behind is **extended**, it exits 4 (`EXTENDED`, booking kept,
with the `wait --claim <id>` command to resume): the end it was waiting
for moved, and the session decides whether to keep waiting. `--no-wake`
waits through extensions.

**Extending** (`extend SPEC… | --claim ID | --all`, `--ttl D` = end at
least D from now, `--by D` = D past the current end; `renew --ttl/--by`
is the same) moves `expires_at` in place: the claim keeps its id and
the queue keeps its order. It only ever lengthens, a claim with no end
is left alone, and a queued claim gets the longer TTL for when it is
granted. Another session's claim needs `--force`.

The MCP tools do the same without a shell: `resource-acquire` (with
`queue: true` it books and returns the `wait --claim <id>` command),
`resource-extend`, `resource-release`, `resource-status`,
`resource-check`, `resource-define`, `resource-events`. They take the
list keys (`resources`, `claims`) as a list, a single string, or the
singular key (`resource`, `claim`): models sent `{"resource": "x"}` and
`{"claims": "id"}`, and a refusal there left a session with no booking.

For scripts: `claude-hooks-res check SPEC…` (exit 0 when grantable now,
books nothing) and `claude-hooks-res quiet-check [HOST]` (exit 1 while
another session keeps the host quiet).

Exit codes: 0 granted / done, 1 busy / timed out / refused, 2 usage,
3 queued (`book`, `acquire --queue`), 4 the blocker was extended (`wait`).

## How long a claim lives

A claim follows a process on its own host:

- from a session (Bash, MCP, hooks) it follows the session's **Claude Code
  process**: released at SessionEnd, or the moment that process is found
  gone;
- under `run`, it follows the wrapper: released when the command exits,
  even if the session ended first.

A claim belongs to that process, not to one session id. `/clear` and resume
start a new session id inside the same process, and an MCP server keeps the
`CLAUDE_CODE_SESSION_ID` it was spawned with through all of them. So "this
session" is read live from `~/.claude/sessions/<pid>.json` (trusted only
when its `procStart` / `startedAt` match the process), a claim following the
caller's Claude Code process can be extended and released under any earlier
id, and it is re-stamped with the live id when that happens or at the next
SessionStart.

A conversation Claude Code **parks into a background job** moves to a new
process: the old window lives on as a view, its session file saying
`parkedJobId: J`, and the job's file says `kind: "bg"`, `jobId: J`. The
job's first hook that sees the link (SessionStart, or the renewal on
UserPromptSubmit / Stop) hands every claim following the window to the job's
process and session id (`ResourceStore.hand_over()`, event `adopted … from
parked process`), once per window and job. Closing the window then releases
nothing; the job's own exit or SessionEnd does (backup_models #2557).

Other hosts cannot see that process, so they trust a **lease**
(`--lease`, default 30 min) that the holder's host renews from its hooks
(once a minute at most), its waiters, `run` wrappers, and the hook
daemon's maintenance thread (every 5 min). A host that goes dark has its
claims dropped when the lease lapses. `--ttl` ends a claim regardless,
counted from its **grant**: a claim queued behind a long job keeps its
whole TTL for the time it actually holds the resource. `extend` moves it
later.

Every grant, release, expiry and holder exit is logged
(`claude-hooks-res events`), 30 days.

## What the hooks do

- **SessionStart**: hand the process's claims to the new session id, then
  one line on how to claim, plus what is held and queued.
- **UserPromptSubmit / Stop**: take over a parked window's claims (above),
  then renew this host's claims (throttled).
- **SessionEnd**: release the session's claims, except `run` jobs. Not on
  `/clear` or resume (reason `clear` / `resume`): the process goes on, and
  its claims with it.
- **PreToolUse (Bash)**: a command that reaches a host or GPU another
  session holds exclusively — named by `ssh`/`scp`/`rsync` or
  `CUDA_VISIBLE_DEVICES` — or any command on a host another session keeps
  quiet gets a note naming the holder, the reason, and the `wait` command.
  Once per claim per session; never a denial.

`hooks.resources.enabled: false` in `config/claude-hooks.json` turns the
hooks and the MCP tools off. In a project with `.claude-hooks-disable`
they run only with `keep: resources`.

## Where it is stored

`resource_claims`, `resource_events` and `resource_defs` in the pgvector
memory database when the host has one — shared by every host on it, so
this is cross-host — else in the sqlite_vec store's file, else
`~/.claude/claude-hooks-resources.db` (this host only).
`$CLAUDE_HOOKS_RESOURCES_DB` (a path or a `postgresql://` DSN) overrides.
Every decision runs in one transaction under a Postgres advisory lock (or
SQLite `BEGIN IMMEDIATE`), and a change sends `NOTIFY
claude_hooks_resources`; waiters `LISTEN` on it, so a release wakes them
within one round trip (measured ~30 ms). Without Postgres, waiters poll
every 0.5 s. `scripts/verify_deploy.py` (`check_resources`) reads the
store and says which kind it is.

`resource_meta` holds the manager's id (`manager_id`, made once), which
the network API reports so a mesh keeps exactly one manager.

## From other machines: the network API

Hosts without claude-hooks (Cerebriline hubs and their unattended agents)
reach the same manager over HTTPS through `claude-hooks-api`: password
pairing, per-hub tokens, a `forecast` that says whether a claim would be
granted now and when it would start, claims that live by a renewed lease,
and a long-poll `wait`. Reference: [`netapi.md`](netapi.md); how agents
should use it: [`agents-api-guide.md`](agents-api-guide.md).
