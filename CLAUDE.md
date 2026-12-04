# OpenWolf

@.wolf/OPENWOLF.md

This project uses OpenWolf for context management. Read and follow .wolf/OPENWOLF.md every session. Check .wolf/cerebrum.md before generating code. Check .wolf/anatomy.md before reading files.

# claude-hooks

A small, cross-platform (Linux + Windows) hook framework for Claude Code that
auto-injects relevant prior knowledge from **Qdrant** (semantic memory) and the
**Memory KG** (knowledge graph) into every conversation, and writes new
findings back at the end of the turn.

The hooks are pluggable: each memory backend is a *provider*, so adding a new
store (Postgres pgvector, Weaviate, sqlite-vec, …) is one file under
`claude_hooks/providers/`, no changes elsewhere.

> Status: **v2.2.0** — ~9.1k tests pass (run `pytest --collect-only -q | tail -1`
> for the current count). Installer is functional and idempotent. v0.5+ ships
> a transparent `api.anthropic.com` proxy with SQLite rollups, a read-only
> dashboard (port 38081), and the in-stream `stop_phrase_guard` behavior canary.
> v0.6+ adds an in-process AST code-graph + MCP server. v0.7+ adds the LSP
> engine (per-project session-scoped daemon, Windows parity, sub-ms IPC,
> opt-in compile-aware diagnostics) and the PostToolUse ruff hook. v1.1
> adds the `/get-advice` LLM-to-LLM advisor, the shared
> `agent_loop.runner` that backs both caliber and the advisor, the
> stop_guard stall-after-commitment check, a pgvector backup +
> validity canary stack, and the v1.1 of the `/consultants` agentic
> engine — full per-role message-history persistence so a session
> closed and reopened from disk produces follow-up answers
> indistinguishable from a warm one. v1.2 ports the consultants
> engine's cloud-resilience layer to the caliber-grounding-proxy
> (15-attempt HTTP/network + 5-attempt empty-content retry budgets,
> `FlapCounters` exposed at `/health.upstream_flaps`), generalizes
> tool-call passthrough so provider extras like Gemini's
> `thought_signature` round-trip cleanly, and publishes the first
> in-repo caliber-eval cohort at
> [`docs/caliber-eval-results/`](docs/caliber-eval-results/) (six
> labels graded against the `claude-cli` reference; verdict:
> `claude-cli` stays default for caliber init, `glm-5.1:cloud` is
> the recommended non-claude-cli fallback). v1.3 collapses the
> per-verb slash-command skills into two **dispatcher skills** —
> `/get-advice <verb>` (verbs: `ask`/`model`/`effort`/`tools`) and
> `/consultants <verb>` (verbs: `ask`/`followup`/`list`/`show`/
> `config`) with implicit `ask` default — replacing the 9 v1.2
> skills (4 `/get-advice--*` + 5 `/consultants--*`) and cutting the
> upfront slash-command menu cost. `install.py` removes the legacy
> `~/.claude/skills/<variant>` dirs idempotently on upgrade. Schema
> for the consultants transcript.db sidecar at
> [`docs/consultants-transcript-db-schema.md`](docs/consultants-transcript-db-schema.md).
> v1.4 adds **mozilla-ai/llamafile@0.10.1** as a fallback-capable
> embedding engine for the `pgvector` + `sqlite_vec` providers,
> supervised by the existing `claude-hooks-daemon` (spawn-on-demand,
> 5-minute idle reap to match Ollama's `OLLAMA_KEEP_ALIVE=5m`,
> SIGTERM → 10 s → SIGKILL ladder). The composite
> `qwen3-embedding-0.6b-16k.llamafile` (1.5 GB, dim 1024, mean cosine
> 0.99963 vs Ollama in parity bench) ships as a GitHub Release asset
> and is fetched by `install.py` only on hosts that enable the
> engine. `CompositeEmbedder` tries Ollama (or an OpenAI-compatible
> primary) first and falls back to llamafile on `EmbedderError`,
> with a dim-mismatch guard so the vector space stays stable across
> failover. Installer dialog rounds out three long-standing gaps —
> interactive HyDE / reflect / consolidate prompts
> (`_setup_ollama_chat`), embedder dialog for `sqlite_vec`
> (`_setup_sqlite_vec_mcp`, previously absent), and validate-only
> connectivity reports for the server-side-embedding MCPs
> (`_validate_qdrant_embedding` / `_validate_memory_kg_embedding`).
> See [`docs/llamafile-integration.md`](docs/llamafile-integration.md)
> for the architecture + installer flow + ops runbook.
> v1.5 extends the llamafile integration to the **chat-completion
> side**: HyDE / reflect / consolidate / get-advice / consultants
> / caliber-grounding-proxy can now route to a daemon-supervised
> local llamafile via a new `llamafile://<label>` model identifier
> prefix. A host-state registry at `~/.claude/llamafile-models.json`
> (schema v1) maps labels to GGUF paths + ports + ctx + mode;
> `claude-hooks-models` is the management CLI (list/add/remove/
> rename/copy/show/path/probe/gc). The daemon's new
> `ChatModelManager` is a multi-instance variant of v1.4's
> `EmbeddingManager`: dict-of-ProcessHandle keyed by label, LRU
> eviction at `max_concurrent_loaded`, per-label idle reap (default
> 600 s), per-label sticky CPU fallback on GPU spawn failure. Three
> new daemon RPC ops (`_chat_model_ensure / _chat_model_status /
> _chat_model_shutdown / _chat_model_gc`); typed wrappers in
> `daemon_client`. caliber-grounding-proxy gains an OpenAI-shape
> passthrough mode for llamafile / vLLM / LM-Studio upstreams via
> `CALIBER_GROUNDING_UPSTREAM_BACKEND=openai_compat`. Bare-Ollama
> identifiers and `:cloud` suffix continue to route to Ollama
> unchanged; v1.4 configs upgrade in place. See
> [`docs/llamafile-chat-models.md`](docs/llamafile-chat-models.md)
> for the chat-side architecture + CLI reference + ops runbook,
> and [`docs/whats-new.md`](docs/whats-new.md) for the v1.5
> highlights.
> v1.7 brings the `sqlite_vec` provider to **full pgvector parity**:
> hybrid recall (RRF over vector cosine + BM25 via FTS5),
> idempotent `store` on whitespace-normalised `content_hash`, and
> a complete knowledge-graph surface
> (`kg_create_entities / kg_add_observations / kg_create_relations
> / kg_search_nodes`) with FTS5 trigram name fuzzy + observation
> hybrid + observation fill. The bundled `sqlite-vec-mcp` launcher
> grows from 3 to 8 tools (full pgvector-mcp parity); both servers
> render byte-identical output via the new
> `claude_hooks/mcp_format.py`. A one-shot lazy schema migration
> (`claude_hooks/providers/sqlite_vec_schema.py`) carries existing
> v1.6.x `.db` files to v1 in place (idempotent, non-destructive,
> resumable). Schema version bookkeeping lives in a new
> `claude_hooks_schema` table; `claude_hooks/providers/_content_hash.py`
> is the single shared hash function used by both pgvector and
> sqlite_vec so cross-store migration tools collide on the same
> key. See [`docs/sqlite-vec-runbook.md`](docs/sqlite-vec-runbook.md)
> for the schema + migration walkthrough, RRF tuning, and KG usage
> examples.
>
> v1.8 ships the **/consultants v2 engine** in its mature form: two
> new roles (`tool_executor` PLAN-REPORT lane and sandboxed `coder`
> with per-language model routing, both default OFF as of 2026-05-18
> after the live A/B benchmark showed `tool_executor` lost on grep-
> shaped questions); a three-layer **CitationLinter** that verifies
> every `path:line` claim at the researcher boundary against a
> mtime-cached `code_graph` (`#204`/`#205`/`#207`); the **M14
> cross-session store** wired by default — an effort-gated LangGraph
> BaseStore with four canonical namespaces, per-namespace TTL
> (`research`=30 d / `tool_results`=24 h / `project`+`user`=never),
> and an hourly Caliber-style **distillation reaper** that
> summarizes expiring research into the durable `("project", pid)`
> namespace before deleting originals (`gemma4:31b-cloud` primary,
> `glm-5.1:cloud` fallback; research originals only deleted after a
> successful project-namespace write); **#215 reaper pacing** knobs
> (jitter, `max_groups_per_sweep`, `pace_seconds_between_distillations`)
> to keep the embedder un-saturated when a cohort all expires on
> the same tick; the **#220 store CLI surface** — three new verbs
> (`set-store`, `set-store-ttl`, `set-store-distillation`) under
> `claude-consultants config` plus an optional install.py
> walkthrough for TTL + distillation knobs. The Stop hook's
> **PreCompact**-companion (`#217`) preserves AskUserQuestion Q&A
> across the compaction boundary via the new `wrapup` skill, and
> the **stop_guard** gains 5 new commitment-stall patterns from
> live observation (`#219`). Plus the May-18 hardening pass:
> `#212` (silent durable-write hole), `#216` (tool_executor write
> amplification), `#218` (pgvector read-only transaction leak
> blocking concurrent DDL). See
> [`docs/consultants.md`](docs/consultants.md) for the runbook,
> [`docs/consultants-roles.md`](docs/consultants-roles.md) for the
> role-by-role reference, and
> [`benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md`](benchmarks/consultants/results/2026-05-18/tool-executor-ab/report.md)
> for the A/B record behind the default flip.
>
> v1.9 closes the **LSP-engine wiring gap**: the
> `claude_hooks/lsp_engine/` daemon (Tier 3.8, shipped in v0.7
> with full unit-test coverage) is now actually called by three
> hook handlers — SessionStart spawns it via `connect_or_spawn`,
> PostToolUse fires `did_change` + `diagnostics` for every edit
> and folds the markdown block in next to ruff's, SessionEnd
> detaches. Diagnostics from pyright / gopls / rust-analyzer /
> clangd / typescript-language-server / bash-language-server land
> in the same `additionalContext` the model already reads after
> a tool call. New `claude_hooks/lsp_integration.py` houses the
> three soft-fail helpers (`spawn_engine_safely`,
> `open_client_safely`, `format_diagnostics_block`) so the hooks
> stay thin. `install.py` grows an `--- LSP engine (v1.9+) ---`
> section that detects installed language servers, **offers to
> install missing Tier-1 servers** via the host's native package
> manager (npm / go / rustup / apt / dnf / brew / scoop;
> `claude_hooks/lang_servers.py` has the matrix), drops a starter
> `cclsp.json`, and toggles `hooks.lsp_engine.enabled`. The
> integration is opt-in by default (every v1.8 hook stays
> byte-identical when the flag is off), and the destructive
> install loop is gated on interactive mode per the
> `feedback_install_destructive_noninteractive` rule. See
> [`docs/lsp-engine.md`](docs/lsp-engine.md) for the runbook and
> [`docs/lsp-mcp.md`](docs/lsp-mcp.md) for the "when to use the
> built-in engine vs the external cclsp MCP" guidance.
>
> v1.12 adds the **`/consultants` auto-followup review loop**: after a
> council answers, Claude critiques the result and either marks the
> consultancy `accepted` (new `claude-consultants accept` verb +
> `POST /v1/consult/{sid}/accept`) or auto-issues a focused follow-up and
> loops — mirroring `/get-advice`'s discuss-until-satisfied flow. An
> engine-owned consultancy status machine
> (`in_progress → ready_to_review → accepted`, or `awaiting_approval` at
> the cap) sits above the per-run status, persisted to `consultancy.json`
> so it survives idle reap, daemon restart, and compaction. The loop is
> bounded by a flat, effort-independent **`max_followups`** cap (default
> **4**, enforced server-side); past the cap the engine refuses with
> `followup_limit_reached` and the skill asks the user, who approves
> conversationally (carried as `--allow-extra N`, one-off, no persisted
> config change). Two config knobs (`max_followups`, `allow_extra`) are
> settable from both the `/consultants config` menu and
> `claude-consultants config`. v1.12 also allow-lists the memory/KG MCP
> servers in `install.py` so memory writes stop being gated by the
> auto-mode permission classifier, and raises the HyDE recall hook caps
> (`UserPromptSubmit`/`SessionStart` → 65 s) so the local fallback gets
> its full cold-start window when the cloud primary stalls. See
> [`docs/consultants.md`](docs/consultants.md) "Review loop" for the
> runbook and [`docs/hyde.md`](docs/hyde.md) "Hook cap must cover the
> whole chain".
> v1.13 ships three opt-in subsystems. (1) The **API-proxy
> throttle-aware retry layer** stops the proxy *amplifying* Anthropic's
> edge throttle: a pure decision module
> (`claude_hooks/proxy/retry.py`) drives a rewritten `forward()` loop
> with full-jitter exponential backoff + `Retry-After` honoring, a 90 s
> wall-clock **deadline** as the primary bound (`max_attempts=15` is
> only a safety cap so the deadline binds first), **per-connection
> httpx eviction** instead of the old whole-pool nuke that closed
> sibling sessions' HTTP/2 connections, and a **cross-session circuit
> breaker** — all surfaced live at the new `GET /health` flap-counter
> snapshot. Validated under a real multi-hour Anthropic clamp on
> 2026-06-02: the deadline binds, the breaker engages, and moderate
> throttle is fully masked from Claude Code (only a hard *sustained*
> brownout leaks 502s through). One known edge remains — an
> accept-then-hung attempt overruns the deadline because it bounds
> *between*-attempt time, not in-attempt latency; the fix is a
> time-to-first-byte / first-byte-committed bound, not a read-timeout
> cut (which would truncate healthy long streams). (2) The
> **`/consultants` dynamic adversarial review** (M0–M8) adds an
> engine-initiated adversary checkpoint (pause + SSE + auto-resume), a
> post-synthesis refuter role (singleton, x-tier-safe), a revived
> `critic_strictness` / `adversarial_focus` dial, the blocking
> `consult --wait` convenience path, and a committed Workflow driver
> (`consult-with-adversarial-review.mjs`) that drives the council
> ask → review → skeptic panel → accept|follow-up loop. (3)
> **Per-project config** becomes a first-class, consistently-applied
> scope: an `override_user_global` directive promotes
> `.claude-hooks/consultants.toml` to the active config across every
> `config` command and the engine, with auto write-scope
> (`--user`/`--project`/`--cwd`). See
> [`docs/proxy.md`](docs/proxy.md) "Retry / throttle resilience" and
> [`docs/consultants.md`](docs/consultants.md).
>
> v1.14 is a **store-path reliability release**, and its theme is that
> every bug it fixes rendered a failure as a plausible-looking success.
> (1) A Postgres restart used to brick every long-lived process
> permanently: `_ensure_ready` rebuilt the connection only `if
> self._conn is None`, and a killed connection is not None — it is an
> object whose server is gone. Recall returned `[]` and `count()`
> returned `0` **with no log**, so "backend unreachable" was
> indistinguishable from "nothing stored", and only short-lived hook
> processes (fresh connection each time) appeared healthy. Both
> `pgvector` and `sqlite_vec` now detect a dead handle and reconnect;
> for sqlite that includes a **replaced database file**, which raises no
> error at all because the old handle keeps serving the old inode.
> (2) The **single-embed store path** — the dedup search and the write
> now share one vector via `Provider.embed_for_store()` /
> `recall_vec()` / `store(vec=)`, which also widens dedup from a
> 500-character prefix to the full text. Negotiation is zero-config in
> both directions: a provider opts in by *returning* a vector, and one
> that doesn't never sees the `vec` keyword at all. (3) `LlamafileEmbedder`
> shrinks and retries instead of losing a memory when dense content
> (base64 at 1.35 chars/token) overflows the context window, bounded by
> a token budget as well as the window because fitting the window but
> not the clock only trades a fast 400 for a slow timeout. (4)
> `hnsw.ef_search` 40 → 100, per connection. (5) `CompileRunner`
> published its completion signal before the diagnostics it implies.
> (6) New **`scripts/verify_deploy.py`** post-deploy check — it resolves
> config through the real loader, prints *which* file it read, and then
> *uses* the backend, because "configured" and "working" are different
> claims. Note the store block lives in
> `~/.claude/consultants-config.toml` (user) or
> `.claude-hooks/consultants.toml` (project), **never** in
> `claude-hooks.json`. See
> [`docs/deployment.md`](docs/deployment.md) "Verify".
>
> v1.15 is an **administrability release**, and the common thread is
> that a store you can only write to is a store you cannot correct.
> (1) Both MCP catalogs go **9 → 18 tools**: `delete` / `list` /
> `replace` / `expiring` / `refresh-ttl` on the memory side, and
> `kg-delete-entities` / `-observations` / `-relations` /
> `kg-read-graph` / `kg-open-nodes` on the graph side. The audit
> behind it found the same shape at every layer — the read side and
> the write side disagreed about what was reachable: search found KG
> entities nothing could remove, recall spanned tables delete did not,
> and `count` reported 9 380 memories nothing could page through.
> Entity deletion reports its **blast radius**, because on pgvector
> `kg_entities` is shared across every embedding namespace, so one
> delete reaches a corpus being kept for rollback. (2) `sqlite_vec`
> **schema v3**: deletes used to leave their embeddings behind — vec0
> virtual tables have no foreign keys and nothing cascades into them,
> and SQLite re-issues freed rowids, so a later insert collided with a
> stale vector (`UNIQUE constraint failed`). A migration adds the
> missing `AFTER DELETE` trigger and sweeps existing orphans. The same
> pass turned **foreign keys on**, a connection-scoped pragma that
> defaults off — every `ON DELETE CASCADE` in the schema was inert.
> (3) `consolidate.py` **did the work it reported**: `merged` counted
> pairs it had found, not pairs it had merged, and compression stored
> a summary without deleting what it summarized, so a "compressed"
> store grew. (4) The **daemon publishes its bound port** to
> `~/.claude/claude-hooks-daemon.port`, falling back to an OS-assigned
> one — `DEFAULT_PORT` 47018 sits inside a Windows reserved range on
> pandorum, where the daemon had therefore never started at all. (5)
> The **embedder gets 3 slots** (`--parallel`, with `--ctx-size`
> scaled by slot count since it is a *total* KV budget), ending the
> head-of-line blocking where a background store stalled an
> interactive recall for tens of seconds. (6) **Deploy restores what
> deploy takes down** — restarting the daemon kills its managed
> llamafile, which a LAN consumer cannot respawn — and
> `verify_deploy.py` now **performs a real embed** rather than reading
> a manager's state, under the interpreter the hooks actually use.
> See [`docs/pgvector-runbook.md`](docs/pgvector-runbook.md),
> [`docs/sqlite-vec-runbook.md`](docs/sqlite-vec-runbook.md) and
> [`docs/daemon.md`](docs/daemon.md) "Which port".
>
> v1.16 is an **LSP-engine release**, and every bug in it produced the
> same artefact: an empty diagnostic list, which is what a clean file
> also produces. (1) On Windows the engine could not start **any**
> npm-installed server — `Popen` means `CreateProcess`, which appends
> `.exe` and never reads `PATHEXT`, so the `.CMD` shims for
> pyright, typescript-language-server and bash-language-server were
> invisible while sitting on `PATH`. Go/Rust/C++ worked, because those
> ship real `.exe`s, which is how a dead TypeScript LSP hid behind a
> visibly-healthy engine. (2) With that fixed pyright answered in under
> a second and the engine still returned nothing: it keys diagnostics by
> URI, and `Path.as_uri()` spells one `file:///C:/x/a.py` while
> vscode-uri-based servers publish `file:///c%3A/x/a.py`. Results were
> filed under the server's spelling and every lookup used ours.
> `uri_key()` normalises the key only; the wire URI is untouched.
> (3) **`shellcheck` is a dependency and nothing modelled dependencies**
> — bash-language-server shells out to it for every diagnostic, so
> without it the server starts, handshakes, advertises a full capability
> list and emits nothing. It was missing on both hosts, so bash had
> never worked anywhere. `LangServerSpec.requires` + `TOOL_SPECS` +
> `detect_tools()` now cover that. (4) **Nothing drained the server's
> stderr** — the one channel a degraded server has, and an undrained
> pipe is also a ~64 KB deadlock. (5) Routing took the *first* matching
> server, so an `.html` belonged to whoever was listed first;
> `resolve_servers_for_path()` returns every claimant and merges their
> diagnostics. (6) `install.py` now **asks** apt/dnf whether a package
> exists instead of assuming, falls back to upstream releases under
> `CLAUDE_HOOKS_LSP_PREFIX` for what no manager carries, and prefers
> winget over scoop on Windows. `scripts/sync_cclsp.py` reconciles
> `cclsp.json` with the servers actually installed — it drifts, and an
> unmapped extension means no server is ever launched. Both hosts now
> run all nine servers with TypeScript, Python and bash verified live.
> See [`docs/lsp-engine.md`](docs/lsp-engine.md).
>
> v1.17 takes over the `lsp` MCP surface and re-keys the engine. The
> twelve `lsp` tools now run on **our** server
> (`claude_hooks/lsp_mcp/`) instead of `node /usr/local/bin/cclsp`,
> with a 12/12 conformance suite: cclsp cached its config at startup,
> so `restart_server` relaunched the language server with the command
> it had cached and reported success, and a config change could not
> take effect without restarting the MCP client. Here the file's mtime
> is checked per request. The engine gains a full **navigation
> surface** (definition / references / implementation / hover / call
> hierarchy / symbols / rename) whose answers carry provenance —
> `consulted`, `failures`, `not_running`, `scan_truncated_at` and a
> `trustworthy` flag — so a search that stopped at a package boundary
> says so rather than returning a short list that looks complete —
> and stays quiet when `lsp_engine/package_exports.py` proves the
> symbol is unreachable from the package's published entry points.
> The daemon is re-keyed to the **repository** boundary
> (`.claude-hooks/lsp-root` > `.git` > narrow root) holding a bounded
> pool of narrowly-rooted engines: language servers must stay narrow
> (tsserver rooted at a 6.1 GB monorepo measured 0 references in
> 81.7 s) but keying the *daemon* there too had produced 30 daemons
> for one checkout of cline and 37 for one of opencoti. Also new: the
> **session mailbox** (inter-session messaging, 8 MCP tools,
> daemon-owned sweep, verified solidpc↔pandorum) and **daemon
> supervision** — `lsp list|reload|stop|reap`, an idle reaper, and a
> named `wedged` state for a daemon whose process is up, socket down
> and lock still held. `scripts/deploy.py` now stops the lsp_engine
> daemons, which are the artifact class it exists for: nothing else
> ever replaced one, so a deploy shipped new code and every daemon
> kept serving the old indefinitely. See
> [`docs/lsp-engine.md`](docs/lsp-engine.md) and
> [`docs/lsp-mcp.md`](docs/lsp-mcp.md).
>
> v1.18 **vendors episodic-memory** (`episodic-memory/`, a git subtree of
> obra/episodic-memory) and repairs it: a dead CLI no longer reports
> healthy (`/health` probes it, failures return 502/503), `compact` drops
> the unread tool inputs that were 6.5 GB of an 8.0 GB index, and
> transcripts idle for `episodic.compress_after_days` (default 7) are
> stored as `.jsonl.zst`, read transparently (5.06 → 0.71 GB).
> `scripts/deploy.py` builds, links and verifies it;
> `scripts/episodic_doctor.py` rebuilds the native module for the running
> Node. The **mailbox** stops fanning one send out per stale registration
> and refuses duplicates, and **Stop nudges the session to read new mail
> once** (block once per batch, never on a continuation, ids tracked per
> session). The **status line** (`scripts/statusline_compose.py`) reads
> usage from Claude Code's own `rate_limits` and shows a `📬 N` unread
> badge that refreshes while idle; its proxy path and
> `/api/ratelimit.json` are removed. Also: per-model sampling templates
> (`config/model-sampling.json`), account-wide Ollama connection slots, a
> 2-lane council default, coder routes on deepseek-v4.1-flash /
> glm-5.3-flash, and liveness-aware reindex locks. See
> [`docs/episodic-server.md`](docs/episodic-server.md),
> [`docs/mailbox.md`](docs/mailbox.md) and
> [`docs/statusline.md`](docs/statusline.md).
>
> v1.19 adds the **process guard**, a PreToolUse check on by default:
> it denies a command that would kill or wait on itself — `pkill -f` /
> `pgrep -f` patterns that match the Bash tool's own `bash -c` or the
> remote `bash -c` of an `ssh` — and a background waiter or Monitor
> filter that can only notice success. It parses the command
> (`claude_hooks/shell_ast.py`), follows every `ssh` / `bash -c` /
> heredoc it spawns, and knows which command lines are alive, from rules
> measured on bs2; the denial says what and how to fix and never asks
> the user. Calibrated on 22k recorded commands. Also: mailbox listings
> are pages with keyword / sender / date filters, hooks no longer run in
> spawned `claude -p` runs, a session's mailbox alias belongs to its
> session id, and `claude-consultants follow-up --wait`. See
> [`docs/process-guard.md`](docs/process-guard.md).
>
> v1.20 adds **persistent task tracking**, on by default on every OS:
> one Markdown file per task under `<project>/.claude-hooks/tasks/` is
> the record (project-prefixed ids such as `bm-42`, closed tasks in
> `archive/`, a generated `TASKS.md` board), indexed on the host's store
> for cross-project listing and recall. Eleven `task-*` MCP tools on both
> memory servers and a `claude-hooks-tasks` CLI write it; the hooks show
> open tasks at every SessionStart (compaction included), inject named
> and similar tasks on each prompt, and nudge once at Stop when a turn
> edits files with an active task untouched. An importer replays Claude
> Code's own `TaskCreate` / `TaskUpdate` history from a transcript — that
> list is off by default on current models and garbage-collected. Also:
> the **cloud mailbox relay** (a cloud session uses the mailbox through a
> linked local folder as `<alias>@cloud`, behind a semaphore protocol),
> councils that survive an engine restart, harness-started turns no
> longer recalled as user prompts, ack notes in the status-line mail
> badge, and a deploy that covers PATH wrappers and hook matchers (which
> it only ever widens). See [`docs/tasks.md`](docs/tasks.md) and
> [`docs/mailbox.md`](docs/mailbox.md) "Cloud sessions".
> v1.20.1 makes a session's **mailbox alias its name**: the `/rename`
> title (or the last `/rename` in `history.jsonl` when Claude Code never
> saved it), re-checked on every mailbox operation, so a rename takes
> effect at the next one and moves the mail received under the old
> alias. A name is never taken from a live session — liveness is the
> Claude Code process, pid + start time — so a second session in the
> same folder becomes `<alias>-2` instead of evicting the first and
> reading its mail. See [`docs/mailbox.md`](docs/mailbox.md) "Two
> sessions in one directory".
> v1.20.2 stops per-turn hooks reading **whole transcripts**: the Stop
> hook and the task nudge parsed a 5 GB transcript on every turn, which
> held the hook daemon at a 20.9 GB high-water mark (glibc keeps freed
> pages); `claude_hooks/transcript_tail.py` reads back only to the turn's
> opening prompt (43 ms, 41 MB). Per-host task state moves to
> `~/.claude/claude-hooks-tasks/`, the only place the sandboxed daemon
> may write.
>
> v2.0.0 is major for one default: `[cloud] route = "direct"` sends a
> council's Ollama Cloud models to ollama.com, so a host with no API key
> fails verify until it adds one or sets the route to `local`. It also
> ships the sandboxed shell, PolyKV placement, the findings ledger and
> cross-examination, resource claims, durable mailbox aliases, the commit
> secret gate, and the rebuilt compaction. An inject now binds the final
> answer. Tested on Linux only. See [`CHANGELOG.md`](CHANGELOG.md).
> v2.0.1 stops the directive audit losing verdicts: each item of a
> numbered inject is one directive, a stray violation is kept, a cut
> audit is stated as incomplete, and the audit has its own 32k cap.
> It also takes `vitest` to 4.1.12 in `episodic-memory`.
> v2.0.2 clears `npm audit` in `episodic-memory`: runtime dependencies
> are raised, `overrides` set floors for transitive ones, and the
> `dist/mcp-server.js` bundle is rebuilt, since it holds the SDK and `zod`.
> v2.1.0 moves the embedder onto a GPU that claude-hooks chooses: the
> opencoti c14 r19 llamafile (qwen3-embedding-0.6b, release
> `embedder-c14-r19`: CPU + Vulkan, and CPU + Vulkan + CUDA per OS) runs on
> `cpu` / `vulkan` / `cuda` as `embedding.mode` says, with every GPU start
> probe-checked against a CPU reference (Mesa 20 RADV returned cosine 0.38
> with no error). The backend switches at runtime, waiting until the
> embedder is idle — `claude-hooks-daemon-ctl embedder switch|reset` or HTTP
> on `127.0.0.1:38091` — so a GPU benchmark can borrow the iGPU and give it
> back. Also: a council wakes the session that started it, resource claims
> say whether timing matters (`--perf`), the cross-project task graph with
> gates, and episodic search repaired (dead 26 days) and ranked by keyword.
> claudemem auto-reindex is off by default: 2 queries in 8 months against
> continuous GPU embedding and Opus enrichment. See
> [`docs/llamafile-integration.md`](docs/llamafile-integration.md) and
> [`CHANGELOG.md`](CHANGELOG.md).
> v2.2.0 loosens the resource queue without losing its order. Backfill:
> a claim queued only behind another waiter is granted when its TTL ends
> before that waiter could start (strict FIFO had a 2-minute shared build
> wait hours behind a quiet claim that was itself waiting), and the
> waiting line names the TTL that gets in. `--jump` (MCP `jump: true`,
> TTL required, operator-authorized only) goes ahead of the queue and
> postpones it; every postponed claim's background waiter prints
> `POSTPONED` and exits 4, booking kept. See
> [`docs/resources.md`](docs/resources.md).

---

## Why this exists

`~/.claude/CLAUDE.md` already tells Claude *"search Qdrant before diving in,
store findings after"*, but that's a hint — not a guarantee. In practice the
recall step gets skipped when the model decides it isn't relevant, and
storage gets skipped when the turn ends quickly. The result is a memory
system that depends on the model remembering to use itself.

Hooks fix that by making the same calls **deterministically**, on every
turn, before the model even sees the prompt. The model still sees a
"recalled context" block in the prompt and decides what to do with it — but
it can't *forget* to look. Same on the way out: every turn that touched
something noteworthy gets a chance to write back, again deterministically.

This mirrors what `openwolf` does for project anatomy / token tracking
(<https://github.com/cytostack/openwolf>) — same hook pattern, different
payload.

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│ Claude Code                                                      │
│                                                                  │
│   user prompt ──► [UserPromptSubmit hook] ──► claude-hooks       │
│                          │                         │             │
│                          │                  ┌──────┴──────┐      │
│                          │                  │ providers/  │      │
│                          │                  │  qdrant     │ ──► Qdrant MCP
│                          │                  │  memory_kg  │ ──► Memory KG MCP
│                          │                  └──────┬──────┘      │
│                          ▼                         │             │
│                  additionalContext ◄───────────────┘             │
│                  (injected into the prompt)                      │
│                                                                  │
│   assistant turn ends ──► [Stop hook] ──► claude-hooks           │
│                                  │                               │
│                                  ▼                               │
│                          providers.store(...)                    │
└──────────────────────────────────────────────────────────────────┘
```

### Components

1. **`bin/claude-hook`** (and `bin/claude-hook.cmd` for Windows) — the single
   entry point invoked from Claude Code's `settings.json`. It receives the
   hook event name as `argv[1]`, reads the event JSON from stdin, and
   dispatches to the matching handler under `claude_hooks/hooks/`.

2. **`claude_hooks/dispatcher.py`** — picks the handler for the event,
   loads enabled providers from config, calls `recall()` or `store()`, and
   writes the appropriate JSON response on stdout.

3. **`claude_hooks/providers/`** — one file per memory backend. Each provider
   implements:

   ```python
   class Provider:
       name: str

       @classmethod
       def detect(cls, claude_config: dict) -> list[ServerCandidate]:
           """Scan ~/.claude.json for MCP servers that look like this provider."""

       @classmethod
       def verify(cls, server: ServerCandidate) -> bool:
           """Probe the server, confirm it has the expected tools."""

       def __init__(self, server: ServerCandidate, options: dict): ...

       def recall(self, query: str, k: int) -> list[str]:
           """Return up to k snippets relevant to the query."""

       def store(self, content: str, metadata: dict) -> None:
           """Persist a new memory."""
   ```

4. **`claude_hooks/mcp_client.py`** — minimal Streamable-HTTP MCP client. Does
   `initialize` → `notifications/initialized` → `tools/call` over HTTP. No
   external dependencies; uses `urllib.request` from the stdlib so the whole
   thing runs on a stock Python install.

5. **`claude_hooks/detect.py`** — reads `~/.claude.json` (Linux) or
   `%USERPROFILE%\.claude.json` (Windows), iterates over `mcpServers` (and
   per-project overrides), and asks each provider to identify candidates.
   The installer uses this to wire up the right server URLs without the user
   having to type them.

6. **`install.py`** — cross-platform installer. Detects MCP servers, asks
   the user to confirm matches, verifies them, writes
   `config/claude-hooks.json` with the chosen URLs, and merges hook entries
   into `~/.claude/settings.json`.

---

## Key directories

- `bin/` — POSIX + Windows entry-point shims:
  - Hook dispatcher: `claude-hook`
  - Daemon: `claude-hooks-daemon`, `claude-hooks-daemon-ctl`
  - Proxy stack: `claude-hooks-proxy`, `claude-hooks-dashboard`, `claude-hooks-rollup`
  - Caliber: `caliber-grounding-proxy`, `caliber-smart`
  - System-wide MCP: `claude-hook-pgvector-mcp`
  - Internal: `_resolve_python.sh` (sourced by every shim to find the right Python)
- `claude_hooks/hooks/` — one handler per event (`session_start`, `user_prompt_submit`, `pre_tool_use`, `post_tool_use`, `stop`, `session_end`)
- `claude_hooks/providers/` — one file per memory backend (`qdrant`, `memory_kg`, `pgvector`, `sqlite_vec`)
- `claude_hooks/` — shared recall + memory modules:
  - **Recall pipeline**: `recall.py`, `hyde.py`, `hyde_cache.py`, `decay.py`, `dedup.py`
  - **Stop pipeline**: `instincts.py`, `reflect.py`, `consolidate.py`, `store_async.py` (Tier 1.3 detached store)
  - **Daemon stack**: `daemon.py`, `daemon_client.py`, `daemon_ctl.py` (Tier 3.8 long-lived hook executor; v1.4+ also hosts the `EmbeddingManager`)
  - **Concurrency / utility**: `_parallel.py` (provider fan-out), `mcp_client.py`, `embedders.py` (incl. v1.4 `LlamafileEmbedder` + `CompositeEmbedder`)
  - **Embedding engine (v1.4+)**: `embedding_manager.py` (daemon-side llamafile lifecycle: spawn-on-demand, 5-min idle reap, PID-file re-adoption), `gpu_probe.py` (nvidia/amd/vulkan detection chain)
  - **Chat engine (v1.5+)**: `chat_model_registry.py` (host-state `~/.claude/llamafile-models.json` schema v1), `chat_model_manager.py` (multi-llamafile daemon-side lifecycle: dict-of-ProcessHandle, LRU evict, per-label idle reap + CPU fallback), `chat_backend.py` (shared client + `llamafile://` prefix dispatch for hyde/reflect/consolidate), `models_cli.py` (subcommand dispatcher for `claude-hooks-models`); `get_advice/chat_client.py` adds `LlamafileAgentChatClient` + `make_agent_chat_client` factory for the agent-loop callers
  - **Companion integrations**: `openwolf.py`, `axon_integration.py`, `gitnexus_integration.py`, `companion_integration.py`
  - **Opt-in advisory**: `stop_guard.py`, `safety_scan.py` + `safety_patterns.py`, `rtk_rewrite.py`
  - **Index management**: `claudemem_reindex.py`
- `claude_hooks/code_graph/` — built-in stdlib `ast`-based code graph (`builder.py`, `impact.py`, `mermaid.py`, `inject.py`, `symbol_lookup.py`, `mcp_server.py`, `clustering.py`, …)
- `claude_hooks/lsp_engine/` — session-scoped LSP daemon (`config.py`, `lsp.py`, `engine.py`, `daemon.py`, `ipc.py`, `locks.py`, `preload.py`, `compile.py`, `git_watch.py`, `client.py`, `package_exports.py`)
- `claude_hooks/proxy/` — opt-in HTTP proxy in front of `api.anthropic.com` (`server.py`, `forwarder.py`, `metadata.py`, `stats_db.py`, `dashboard.py`, `sse.py`, `stop_phrase_guard.py`, `ratelimit_state.py`)
- `claude_hooks/caliber_proxy/` — Caliber grounding proxy (`server.py`, `tools.py`, `prompt.py`, `ollama.py`, `recall.py`)
- `claude_hooks/pgvector_mcp/` — system-wide stdio MCP server exposing pgvector recall + KG ops to any MCP-aware client
- `claude_hooks/sqlite_vec_mcp/` — v1.6+: parity launcher for the sqlite_vec store (stdio + optional HTTP on 32777). Same shape as `pgvector_mcp`, trimmed to 3 memory tools (`sqlite-vec-find` / `-store` / `-count`). Lets Cursor / Codex / OpenWebUI / Claude Desktop share the same `.db` file the hook pipeline reads in-process
- `episodic_server/` — HTTP front-end for [obra/episodic-memory](https://github.com/obra/episodic-memory) (`server.py`, `Dockerfile`, systemd unit)
- `episodic-memory/` — vendored git subtree of [obra/episodic-memory](https://github.com/obra/episodic-memory) (upstream `7e06519`, v1.6.0+2) with our patches on top; `dist/` is committed, so deploy never runs `npm run build`. Built + `npm link`ed on the episodic server host by `scripts/deploy.py` via `install_vendored()` in `scripts/episodic_doctor.py`; subtree workflow in `docs/episodic-server.md`
- `systemd/` — service templates: `claude-hooks-proxy`, `claude-hooks-dashboard`, `claude-hooks-rollup{.service,.timer}`, `claude-hooks-health{.service,.timer}`, `claude-hooks-daemon`, `claude-hooks-pgvector-mcp`, `caliber-grounding-proxy`, `axon-host`
- `config/` — `claude-hooks.json` (gitignored) + `claude-hooks.example.json` + `stop_phrases.yaml` (canary phrases for the in-stream stop_phrase_guard)
- `patches/` — project-specific patches for third-party npm globals (e.g. `apply-caliber-patch.sh`)
- `docs/` — runbooks (`daemon.md`, `proxy.md`, `hyde.md`, `caliber-proxy.md`, `episodic-server.md`, `pgvector-runbook.md`, `deployment.md`, `env-vars.md`, `lsp-engine.md`, `lsp-mcp.md`, `gemma4-tool-use-notes.md`), plans (`PLAN-*.md`), issue drafts (`issue-warmup-token-drain.md`, `cc-xhigh-regression-issue.md`, `openwolf-managedby-issue.md`), and the audit at `doc-audit-2026-05-01.md`
- `scripts/` — operator tooling (`proxy_rollup.py`, `proxy_health_oneliner.py`, `proxy_stats.py`, `bench_recall.py`, `bench_lsp_engine.py`, `migrate_to_pgvector.py`, `episodic_doctor.py`, `weekly_token_usage.py`, `statusline_*.py`, …)
- `tests/` — unittest-based, run with `pytest`

---

## Hook events used

Claude Code currently exposes 28+ hook events. We wire the following:

| Event              | Why                                                              | Default |
|--------------------|------------------------------------------------------------------|---------|
| `SessionStart`     | Inject "you have N memories about this project" status line + code-graph map  | on   |
| `UserPromptSubmit` | Recall from all providers (HyDE-expanded), inject as `additionalContext`      | on   |
| `Stop`             | Summarize the turn, optionally write to providers (auto-noteworthy heuristic) | on   |
| `SessionEnd`       | Final flush of any buffered observations + episodic push                      | on   |
| `PostToolUse`      | After `Edit`/`Write`/`MultiEdit`: run `ruff check` on Python files and inject diagnostics; advise on hand-edited TOMLs (`toml_comment_advisor`) | on |
| `PreToolUse`       | Memory-recall warn on match (`warn_on_tools` / `warn_on_patterns`); opt-in advisory layers below | off (recall) / on (advisory) |

PreToolUse advisory layers (all opt-in via `hooks.pre_tool_use.*`):

| Layer | Config flag | Behavior |
|-------|-------------|----------|
| `safety_scan` | `safety_scan_enabled` | Pattern-scan dangerous Bash commands; logs to `~/.claude/permission-scanner/` |
| `rtk_rewrite` | `rtk_rewrite_enabled` | Shell out to the `rtk` binary to rewrite the command; safety_scan still runs on the rewritten output by default |
| `stop_guard`  | `stop_guard.enabled`  | Block premature stops mid-task by injecting a system reminder |

### What gets injected (UserPromptSubmit)

```json
{
  "hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "## Recalled memory\n\n**qdrant** (3 hits):\n- bcache fix from 2026-01: rebuild superblock with `make-bcache --wipe-bcache`\n- ...\n\n**memory_kg** (2 entities):\n- solidPC (server) — runs the *arr stack, RTX 3090\n- ...\n"
  }
}
```

The additionalContext is a single markdown block per provider. The model
sees it as part of the prompt context and decides whether to use it. We
don't *force* it to do anything with the recall — that would be brittle.

### What gets stored (Stop)

The `stop` handler reads the last assistant message from the transcript
file (path is in the hook input as `transcript_path`), runs a tiny
heuristic to decide whether the turn was *noteworthy* (touched files,
ran a fix, etc. — see `claude_hooks/hooks/stop.py:should_store()`), and
if so, calls `provider.store()` with a one-paragraph summary.

The store is **automatic by default** (`store_mode: "auto"` → stores
silently when the turn is noteworthy). Set to `"off"` to disable.

---

## MCP server auto-detection

`claude_hooks/detect.py` walks the user's Claude Code config and asks each
provider whether any of the configured MCP servers match.

### Detection strategy (per provider)

1. **Name match** — server key contains a known keyword
   (`qdrant` for Qdrant, `memory`/`memorykg`/`mem-kg` for Memory KG).
   If exactly one, accept it.

2. **Tool probe** — for every remaining server, run `tools/list` over MCP
   and look for the provider's signature tool names:
   - Qdrant: `qdrant-find` and `qdrant-store`
   - Memory KG: `search_nodes` and `create_entities`
   If exactly one server exposes the signature, accept it.

3. **Ambiguous / none** — fall back to interactive prompt:
   ```
   No Qdrant MCP server detected in ~/.claude.json.
   Enter URL manually (or empty to disable Qdrant):
   ```

4. **Verify** — once chosen, the installer does a real `tools/call` against
   the cheapest tool (`qdrant-find` with empty query, `read_graph` with
   limit 1) and confirms a 200/valid JSON-RPC response.

### Where the config is read from

- Linux: `~/.claude.json` (root `mcpServers` + per-project `projects[*].mcpServers`)
- Windows: `%USERPROFILE%\.claude.json`
- Claude Desktop fallback: `%APPDATA%\Claude\claude_desktop_config.json`
  (only used if `~/.claude.json` is missing)

The installer prefers the Code config because that's where the user's
HTTP MCP servers actually live; Desktop only has stdio entries via the
`mcp-remote` bridge, which point at the same backend URLs anyway.

---

## Cross-platform strategy

**Language: Python 3.10+** (stdlib only for the core). Justification:

- Already present on most Linux systems (`/usr/bin/python3`) and on every
  modern Windows install (Microsoft Store python or `py` launcher).
- PowerShell is not installed everywhere; Python is. PowerShell-only would
  mean a runtime install on many Linux boxes, which fails the "works
  without ceremony" goal.
- Single source of truth (`.py`) runs identically on both OSes.
- `urllib.request` + `json` + `subprocess` cover everything we need; no
  pip dependencies for the core MCP providers.

### Conda environment

A dedicated conda env (`claude-hooks`) isolates test and optional
dependencies from the system Python:

```bash
conda create -n claude-hooks python=3.11 -y
conda activate claude-hooks
pip install -r requirements-dev.txt   # pytest
```

The `bin/claude-hook` shim automatically prefers the conda env's
Python (`$HOME/anaconda3/envs/claude-hooks/bin/python`) when it
exists, falling back to system `python3` otherwise. This means
hooks run in the conda env without any activation step.

Claude Code runs hooks via `/usr/bin/bash` on **all platforms** including
Windows. This means the extensionless POSIX `bin/claude-hook` shim is used
everywhere, with forward slashes in the path. The `.cmd` shim is kept for
manual invocation from `cmd.exe` / PowerShell but is **not** wired into
`settings.json`.

### settings.json entries written by the installer

Linux:
```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command",
                    "command": "/path/to/claude-hooks/bin/claude-hook UserPromptSubmit",
                    "timeout": 15 }] }
    ],
    "SessionStart": [ ... ],
    "Stop":         [ ... ],
    "SessionEnd":   [ ... ]
  }
}
```

Windows:
```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [{ "type": "command",
                    "command": "C:/Users/you/claude-hooks/bin/claude-hook UserPromptSubmit",
                    "timeout": 15 }] }
    ],
    ...
  }
}
```

The installer **merges** with any existing hooks instead of overwriting,
using a tag (`"_managedBy": "claude-hooks"`) on each entry it owns so a
re-run of the installer cleans up its own old entries without touching
user-authored ones.

---

## Configuration (`config/claude-hooks.json`)

Generated by the installer; safe to edit by hand.

```json
{
  "version": 2,
  "providers": {
    "qdrant": {
      "enabled": true,
      "mcp_url": "http://YOUR-HOST:32775/mcp",
      "collection": "memory",
      "recall_k": 5,
      "store_mode": "auto"
    },
    "memory_kg": {
      "enabled": true,
      "mcp_url": "http://YOUR-HOST:32776/mcp",
      "recall_k": 5,
      "store_mode": "auto"
    }
  },
  "hooks": {
    "user_prompt_submit": { "enabled": true,  "min_prompt_chars": 30 },
    "session_start":      { "enabled": true,  "show_status_line": true },
    "stop":               { "enabled": true,  "store_threshold": "noteworthy" },
    "session_end":        { "enabled": true },
    "pre_tool_use":       { "enabled": false, "warn_on": ["Bash", "Edit"] },
    "stop_guard":         { "enabled": false }
  },
  "logging": {
    "path": "~/.claude/claude-hooks.log",
    "level": "info"
  }
}
```

This file is **gitignored**. Only `claude-hooks.example.json` is committed.

Opt-in PreToolUse extensions live under `hooks.pre_tool_use`:
`safety_scan_enabled` (pattern scanner backed by `claude_hooks/safety_patterns.py`,
logs to `~/.claude/permission-scanner/`) and `rtk_rewrite_enabled`
(shells out to the `rtk` binary >= `rtk_min_version`). When both are on,
`rtk_rewrite` runs first and the safety scanner runs on the rewritten command.
When only `rtk_rewrite_enabled` is on, the safety scanner still runs on
rtk-rewritten commands by default (`rtk_scan_rewrites: true`) to preserve
the settings.json allow-list that rtk's `allow` decision would otherwise
bypass; set `rtk_scan_rewrites: false` to opt out.

---

## Adding a new provider

1. Create `claude_hooks/providers/<name>.py` implementing the `Provider` ABC
   from `base.py`.
2. Add it to `claude_hooks/providers/__init__.py`'s `REGISTRY` dict.
3. Re-run `python3 install.py` — the installer will detect and prompt.
4. Done. No changes to hooks, dispatcher, or settings.json.

The 4 methods a provider must implement (`detect`, `verify`, `recall`,
`store`) are the entire contract.

---

## Safety / failure modes

- **Provider failure ≠ hook failure.** If Qdrant is down, the qdrant
  provider's `recall()` raises, the dispatcher catches, logs to
  `~/.claude/claude-hooks.log`, and continues with the other providers.
  The hook always exits 0 and never blocks the prompt.
- **Network timeout** is bounded per-provider (default 3 s). The hook's
  total budget is `timeout` in settings.json (15 s by default).
- **Bad MCP response** is treated as "no recall" — the hook still emits a
  valid (empty) `additionalContext`.
- **No config file** → all hooks no-op silently. Mirrors openwolf's
  `ensureWolfDir()` pattern.

---

## What this is NOT

- **Not a replacement for `~/.claude/CLAUDE.md` instructions.** Those still
  guide the model on *what to store*. The hooks just guarantee the recall
  call happens and provide a deterministic write path.
- **Not a memory store itself.** Qdrant + Memory KG are the actual stores;
  this is plumbing.
- **Not a token tracker / linter / etc.** That's openwolf's job. If you want
  both, run both — they don't conflict (different hook payloads, both can
  stack under the same event).

---

## Decisions made (post-review)

1. **`store_mode` default**: `auto` for both qdrant and memory_kg. The
   `Stop` hook writes a one-paragraph turn summary to every provider
   whose `store_mode` is `auto`, gated by a "noteworthy" heuristic
   (assistant called Bash/Edit/Write/MultiEdit). Override per-provider
   in config.

2. **Per-project vs user-global**: **user-global**.
   `~/.claude/settings.json` is the install target. Per-project opt-out
   via a `.claude-hooks-disable` marker file in the project root. An
   empty marker disables everything; `keep: memory, mailbox` keeps just
   those parts, routed through the allow-list in
   `claude_hooks/hook_parts.py` so no normal handler runs.

3. **Recall format**: markdown headings + bullet lists, exactly the
   shape that openwolf and CLAUDE.md inject. Models parse it reliably.

4. **`pre_tool_use` enabled by default?** **Off**. It's opt-in via
   `hooks.pre_tool_use.enabled: true` in config. Ships disabled so
   first-run latency stays predictable.

6. **Hooks run only in the interactive session.** `run.py` exits before
   anything else when Claude Code marks the run as spawned —
   `CLAUDE_CODE_SESSION_ATTENDED=0` or an SDK `CLAUDE_CODE_ENTRYPOINT`
   (`sdk-cli` = `claude -p`) — see `claude_hooks/session_kind.py`. Tools
   such as Caliber's pre-commit refresh run `claude -p` in the repo; with
   the hooks on there they recalled into prompts nobody reads, stored
   their turns as the operator's, took the project's mailbox alias and
   read its mail. The check lives in `run.py`, not the dispatcher,
   because the daemon that may serve an event has its own environment.
   `CLAUDE_CODE_CHILD_SESSION` is not a signal (the parent exports it to
   its own tool shells). A background job (a conversation Claude Code
   parked; its session file says `kind: "bg"`) also gives its hooks
   `ATTENDED=0` but keeps them (`session_kind.background_job()`). Opt out with `hooks.run_in_subprocesses: true`.

5. **Experimental DB-backed scaffolds**: `pgvector` and `sqlite_vec`
   providers exist as scaffolds (registered in REGISTRY but disabled
   by default). They depend on optional packages (`psycopg`, `sqlite_vec`)
   imported lazily so the core stays stdlib-only. They also need an
   embedder — see `claude_hooks/embedders.py` for `OllamaEmbedder` and
   `OpenAiCompatibleEmbedder`. Not yet integration-tested against a
   live Postgres or sqlite-vec install. Useful as a starting point if
   you ever want to drop Qdrant or split memory across stores.

---

## Utilities

- **`extract_plugin.py`** — extracts skills/agents/commands from an installed
  Claude Code plugin into standalone `~/.claude/skills/` etc., then disables
  the plugin. Useful when a plugin has useful skills but its hooks consume
  too much context (e.g. `code-analysis@mag-claude-plugins` injects
  `additionalContext` on every `PreToolUse` event). Cross-platform.

  ```bash
  python3 extract_plugin.py   # extracts code-analysis, disables plugin
  ```

  The extracted skills survive plugin updates. Re-run after a plugin version
  bump to pick up new skills.

## Branch & Release Workflow

As of **v1.0.0** (2026-05-01), claude-hooks uses a two-branch model:

- **`main`** — release branch. Every commit shippable. Tags (`vX.Y.Z`)
  live here. Do NOT push experimental work directly to `main`.
- **`dev`** — working branch. All feature work, fixes, refactors,
  doc changes land here first. Push freely.

**For day-to-day work:** check out `dev`, commit there, push to
`origin/dev`. Cut a release only when the work is stable and the
test suite passes.

**Authoritative version sources** — keep these in sync at every cut:
1. `pyproject.toml` → `version = "X.Y.Z"`
2. `CHANGELOG.md` → top entry `## [X.Y.Z] — YYYY-MM-DD`
3. `CLAUDE.md` → status banner near the top of this file

**Full procedure:** see [`docs/RELEASING.md`](docs/RELEASING.md). It
covers SemVer rules, the cut command sequence, hotfix flow, and what
NOT to do (don't tag from `dev`, don't force-push `main`, don't
delete published tags).

**For a new Claude Code session:** if the user asks to add a
feature, fix a bug, or do exploratory work, ensure you are on `dev`
before committing (`git checkout dev` if needed). Use `main` only
during a release cut.

<!-- caliber:managed:pre-commit -->
## Deploying — `scripts/deploy.py`, always

**Deploy is a full deploy.** There is one command:

```bash
python3 scripts/deploy.py            # full deploy, gated on verification
python3 scripts/deploy.py --dry-run  # show every action, change nothing
```

Do **not** hand-roll `pip install -e . && systemctl restart <service>`.
That was the routine until 2026-08-02, and it is why
`~/.claude/skills/consultants/SKILL.md` sat at its **21 May** content for
ten weeks — 791 lines against the repo's 1591. Every session in that
window loaded half a skill (no wait patterns, no review loop, no
`accept` / `tool-ack` verbs) while the engine underneath moved three
releases on. Nothing surfaced it: a stale skill does not error, it just
instructs the model to drive something that no longer exists.

The trap is that "deploy" naturally means "make the running service run
the new code", and the artifacts that drift are the ones **no service
loads**:

| artifact | loaded by | fails how |
|---|---|---|
| package code | services (editable, live) | loudly |
| entry points / deps | shell + services | loudly |
| **`.claude/skills/*/SKILL.md`** | **Claude Code, at session start** | **silently** |
| `episodic-memory/` (vendored Node, native module) | episodic-server + CLI, server host only | silently (a dead CLI looked healthy for 12 days) |
| systemd units | systemd | loudly |
| config mirrors | `install.py` | silently |

`scripts/deploy.py` covers all of them, discovers rather than hardcodes
(envs, units, skills are all globbed), searches **both** systemd scopes
— this host splits them, the consultants engine is a `--user` unit while
daemon/proxy/dashboard are system units — builds and `npm link`s the
vendored `episodic-memory/` on the server host (`episodic.mode ==
"server"`) before restarting services, and finishes by running
`scripts/verify_deploy.py`, which fails when the `episodic-memory` on
PATH is not the vendored copy. A failed step fails the whole deploy; there
is no partial success, because a partial deploy reporting success is the
exact failure it replaces.

`tests/test_deploy_completeness.py` enforces this. Adding a new class of
deployable artifact means adding it there first.

**After deploying a skill change, the session must be restarted** —
Claude Code reads `SKILL.md` at session start, so a running session
keeps the old copy no matter what is on disk.

## Before Committing

**Secret gate:** every commit runs `scripts/secret_scan.py --staged` from
`.git/hooks/pre-commit` (gitleaks with `.gitleaks.toml` plus a search for
this host's own secrets) and is refused on any finding. Remove the secret
from the commit; never allowlist it. See [`docs/secret-scan.md`](docs/secret-scan.md).

**IMPORTANT:** Before every git commit, you MUST ensure Caliber syncs agent configs with the latest code changes.

First, check if the pre-commit hook is already installed:
```bash
grep -q "caliber" .git/hooks/pre-commit 2>/dev/null && echo "hook-active" || echo "no-hook"
```

- If **hook-active**: the hook handles sync automatically — just commit normally. Tell the user: "Caliber will sync your agent configs automatically via the pre-commit hook."
- If **no-hook**: run Caliber manually before committing:
  1. Tell the user: "Caliber: Syncing agent configs with your latest changes..."
  2. Run: `caliber refresh && git add CLAUDE.md .claude/ .cursor/ .cursorrules .github/copilot-instructions.md .github/instructions/ AGENTS.md CALIBER_LEARNINGS.md .agents/ .opencode/ 2>/dev/null`
  3. After it completes, briefly tell the user what Caliber updated. Then proceed with the commit.

If `caliber` is not found, tell the user: "This project uses Caliber for agent config sync. Run /setup-caliber to get set up."
<!-- /caliber:managed:pre-commit -->

<!-- caliber:managed:learnings -->
## Session Learnings

Read `CALIBER_LEARNINGS.md` for patterns and anti-patterns learned from previous sessions.
These are auto-extracted from real tool usage — treat them as project-specific rules.
<!-- /caliber:managed:learnings -->

<!-- caliber:managed:sync -->
## Context Sync

This project uses [Caliber](https://github.com/caliber-ai-org/ai-setup) to keep AI agent configs in sync across Claude Code, Cursor, Copilot, and Codex.
Configs update automatically before each commit via `caliber refresh`.
If the pre-commit hook is not set up, run `/setup-caliber` to configure everything automatically.
<!-- /caliber:managed:sync -->
