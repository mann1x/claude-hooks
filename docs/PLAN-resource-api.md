# Plan: claude-hooks over the network, for unattended agents (resources + mail)

Status: **approved by the owner 2026-12-02** (API frozen, served from
solidpc; the Cerebriline side after its current messaging work). Reviewed
with the Cerebriline side (`ollama@solidpc`, `/shared/dev/cline`, mail
#2477 / #2478). Nothing here is built yet. Task: ch-34 (claude-hooks),
ol-204 (Cerebriline).

## The goal (owner, 2026-12-02)

Agents built on Cerebriline run unattended on the hosts of the network, on
demand or from the hub's scheduler.

- **Resources.** Before they load a machine they claim it on claude-hooks'
  resource manager, exactly as Claude sessions do, so an agent and a session
  never measure on top of each other. Being unattended, an agent cannot ask
  anyone: it must learn whether it has to wait and for how long, and decide
  on its own to queue, reschedule or skip. **The agent decides** (owner):
  it estimates the size of its work and evaluates the answer; the API gives
  it the facts and a clear explanation of how to use them, not a policy
  engine in the hub.
- **Mail.** Agents use the mailbox like sessions do: send to a session and
  receive from one ("there are new issues on this GitHub repo for you to
  handle").
- **Pairing** with a shared password or PIN (claude-hooks is not
  interactive, so no code is shown and typed).
- In the standalone installation and in the VS Code plugin alike.
- **One configuration for the whole mesh**: exactly one claude-hooks
  manager in a mesh.

## What exists

claude-hooks:

- **Resources** (`claude_hooks/resources/`, `docs/resources.md`): one claim
  table on the shared pgvector store (solidpc and pandorum use the same
  one), so the manager is already one per network. Modes shared /
  exclusive / quiet, capacities, FIFO with backfill and operator-authorized
  jump, TTL counted from the grant, `perf` flag and `perf-check`,
  `postponed` / `extended` events, NOTIFY waiters. A claim with no pid
  lives by its lease (`renewed_at + lease_s`, `ResourceStore.ended()`), so
  a crashed remote agent's claim lapses by itself. `check` answers FREE /
  BUSY and the longest TTL that would backfill; it does **not** say when a
  claim booked now would start.
- **Mailbox** (`claude_hooks/mailbox/`, `docs/mailbox.md`): messages on the
  same store, addressed by `alias@host`; durable aliases (ch-18) for an
  address with no session behind it, owned by an `alias@host`. A session
  sees new mail at its next turn (hooks); an idle session is woken only by
  a sender's doorbell (Claude Code's `SendMessage`), which an agent does not
  have. The council's wake-up (`consultants/server/attention_push.py`)
  pushes into a session's Claude Code inbox socket on the same host.
- Reached only through CLIs, MCP tools and a direct database connection.
  **No network API.** A Cerebriline host without claude-hooks (the
  standalone installer's hosts) has no way in, and handing it the database
  DSN is out of the question.

Cerebriline (`/shared/dev/cline`, read 2026-12-02 at 92e4cfbc3d):

- The hub runs agents with no client attached: the cron runner
  (`sdk/packages/core/src/cron/`: specs are Markdown with front matter,
  runs in `cron.db`, trigger kinds `schedule` / `event` / `one_off`, event
  ingress `cron-event-ingress.ts`) and the run queue
  (`hub/server/hub-run-queue.ts`, `run.enqueue`).
- **The mesh is designed, not built** (`docs/protocols/PLAN-messaging-gateway.md`,
  "The host network"): a key pair per host, a one-time pairing code, hub to
  hub over an authenticated WebSocket, a vault per host. No pairing code in
  the tree yet.
- Hub sessions are sandboxed (writes only); the network is open, so agents
  reach the API from inside the sandbox.

## Design

### 1. The API server (claude-hooks)

A new service, `claude-hooks-api`: a small stdlib `ThreadingHTTPServer`
(`claude_hooks/netapi/`), its own systemd unit, calling `ResourceStore` and
`MailboxStore` — so `model.plan()` stays the only place grants are decided
and the mailbox keeps its own rules. Its own process, not a thread in
`claude-hooks-daemon`: agents hold long-polls open, and a daemon restart
(every deploy) must not drop them.

- Config `netapi` in `config/claude-hooks.json`: `enabled` (default
  false), `bind` (`0.0.0.0`), `port` (38097; 38096 is the consultants
  engine's), `tls` (true), `default_lease_s` (300), `max_wait_s` (60).
- **Served from solidpc** (owner). One server per mesh. It reports a
  `manager_id`: a UUID kept in the store (a `resource_meta` row), so two
  servers on one store are one manager, and a server on another store is
  another manager, which the hub refuses to add as a second (§5).

### 2. Pairing with a password

The owner sets a pairing password once on the claude-hooks host:

```bash
claude-hooks-api pairing set            # prompts, or --password-file F
claude-hooks-api pairing show           # paired hubs, scopes, last use
claude-hooks-api pairing revoke <hub>   # drops one hub's token
claude-hooks-api pairing grant <hub> jump
claude-hooks-api pairing off            # no new pairings (tokens stay)
```

Stored as a scrypt hash plus salt in `~/.claude/claude-hooks-api-pairing.json`
(0600 / user-only ACL), never in a config file, never logged.

A hub pairs once, non-interactively (installer flag, CLI or the Settings
field): `cline hub claude-hooks pair https://solidpc:38097 --password-file F`.

The exchange (no password on the wire; the certificate is bound by the
same proof, so a man in the middle can neither learn the password nor swap
the certificate):

1. The server has a self-signed certificate, made at first start and kept
   with the pairing file: 10-year validity, SANs covering the short host
   name, the FQDN and every LAN address, so ordinary host-name checking
   stays on. `GET /v1/pair/hello` returns `{manager_id, salt,
   server_nonce, cert_pem}`. The hub computes `cert_sha256` over the DER
   itself.
2. The hub derives `k = scrypt(password, salt)` and sends
   `POST /v1/pair {hub_id, hub_name, hub_host, client_nonce,
   proof = HMAC(k, "pair|" + server_nonce + client_nonce + cert_sha256 + hub_id)}`.
3. The server checks the proof, then answers with a per-hub bearer token
   (32 random bytes) and
   `server_proof = HMAC(k, "ok|" + client_nonce + server_nonce + cert_sha256 + token_id)`.
   The hub checks it and stores `{url, manager_id, cert_pem}` in the mesh
   configuration and the token in its vault.

After that every request is HTTPS with **the stored PEM as the only CA**
(`tls: {ca: cert_pem}`) and `Authorization: Bearer <token>`. Never
`rejectUnauthorized: false` with a fingerprint check in
`checkServerIdentity`: tested with Bun 1.4.2 (the compiled CLI's runtime,
BoringSSL, the same on Windows), a wrong fingerprint was accepted. The
extension host (Node / Electron) uses the same PEM as `ca`.

Rotation: `POST /v1/pair/rotate`, called with the current token over the
current pin, returns the new PEM, stored by the hub before the server
switches; a hub that missed it re-pairs. Tokens are stored hashed;
wrong proofs are rate-limited per source address (5 per minute, then
backoff, `429` with `Retry-After`).

Token scopes: `resources` and `mail` (default both), `jump` only by
`pairing grant`, so "jump only when the operator authorized it" holds for
agents too.

### 3. Resources API (frozen)

All JSON, authenticated except `/v1/pair/*` and `/v1/health`. Items use
the CLI's syntax (`solidpc/gpu0:exclusive`, `solidpc:shared`); every call
that takes items takes several (granted all or nothing). Every response
carries the server's `now`; the hub schedules renewals from it. One error
shape: `{"error": {"code": "…", "message": "…"}}`.

| Call | What it does |
|---|---|
| `GET /v1/health` | up, `version`, `api_version`, `features`, `manager_id` (no auth) |
| `GET /v1/resources` | defined resources and capacities, holders (with `perf`), queue |
| `POST /v1/resources/forecast` | the agent's question, below; writes nothing |
| `GET /v1/resources/perf-check?host=` | `{measuring: bool, holder}`: whether a measurement (quiet, or `perf: true`) runs on that host, as `claude-hooks-res perf-check`; light unclaimed work (a copy, a download) is fine only when false |
| `POST /v1/resources/claims` | `{items, reason, ttl_s, perf, queue, jump, lease_s, idempotency_key, agent: {hub, name, run_id}}` → `{claim_id, state, starts_at, lease_expires_at, postponed}`; `queue: false` and busy → 409 with the forecast, nothing booked; a repeated `idempotency_key` returns the existing claim |
| `GET /v1/resources/claims/{id}` | state, `starts_at`, `lease_expires_at`, last event |
| `GET /v1/resources/claims/{id}/wait?timeout=60` | long-poll (≤ 60 s): returns on `granted`, `postponed`, `extended`, `ended` (with why), or the timeout; the caller loops |
| `POST /v1/resources/claims/{id}/renew` | heartbeat → `lease_expires_at`; `{ttl_s}` / `{by_s}` extends (capped by `extend_limit()` without `jump`) |
| `DELETE /v1/resources/claims/{id}?reason=` | release; `done` / `failed` / `cancelled` / `skipped` / `shutdown`, on the `released` event |
| `DELETE /v1/resources/claims?session_prefix=hub:<hub_id>:` | release all of this hub's claims (drain, uninstall); a token names only its own hub |
| `GET /v1/resources/events?since=` | the event log |

**Forecast.** `{items, ttl_s, perf}` →

```json
{"now": "…", "grantable": false,
 "items": [{"item": "solidpc/gpu0:exclusive", "free": false,
            "blocked_by": [{"claim": "…", "items": "solidpc/gpu0:exclusive", "holder": "RomolousAI@solidpc", "ends_at": "…", "perf": false}]},
           {"item": "bs2/gpu1:exclusive", "free": true, "blocked_by": []}],
 "expected_start": "2026-12-02T15:40:00Z", "expected_wait_s": 2400,
 "bounded": true, "queue_ahead": 1, "backfill_ttl_s": 900,
 "perf_holder": null}
```

- `expected_start`: the reservation `model.plan()` would give this claim if
  booked now (`model.forecast()` appends the probe as the last waiter). A
  **lower bound**: holders may finish early; it moves later only on a jump
  or an extension, and then the waiter is told (`postponed`).
- `bounded: false`, `expected_start: null`: something ahead has no end; the
  wait is unknown, not long.
- `backfill_ttl_s`: the longest TTL granted now without delaying anyone.

**Shared claims.** `solidpc:shared` (the default mode) runs beside other
shared claims and beside a `perf: false` exclusive one on a sub-item, as
for sessions; `perf` must be stated (`true` for a measurement, `false`
otherwise) and is required by the API. A `quiet` claim is always a
measurement.

**Identity and liveness.** Host = the agent's host, alias =
`<hub_name>/<agent>`, session id = `hub:<hub_id>:<run_id>` (unique per run:
two claims of one session conflict by design), no pid, `lease_s` = the
request's or 300 s. The hub renews every lease/3 while the run lives; a
dead hub stops renewing and the claim lapses within one lease. Claims show
their hub and agent wherever claims are shown.

### 4. Mail API

The same server, scope `mail`, on the existing `MailboxStore` (addressing,
dedupe, durable aliases, paging — no second implementation).

**An agent's address.** `<agent>@<host>` (`issues-triage@pandorum`),
registered as a **durable alias** owned by the hub (`owner =
hub:<hub_id>`) at the agent's first use (`POST /v1/mail/aliases`), so it
receives mail while no run is going. A token may act only as aliases its
hub owns; the mailbox's existing refusals hold (another owner's durable
alias, a live session's alias, an alias live on another host).

| Call | What it does |
|---|---|
| `POST /v1/mail/aliases` | register / renew an agent's durable alias for this hub (`ttl_days`) |
| `DELETE /v1/mail/aliases/{alias}` | remove it |
| `GET /v1/mail/sessions?alias=&os=` | who can be written to (as `mailbox-sessions`) |
| `POST /v1/mail/messages` | send `{from, to, subject, body, priority, client_msg_id}`; `to` as the tools take it (`alias`, `alias@host`, `alias*`); a repeated `client_msg_id` returns the first send's id (the hub's outbox resends safely) |
| `GET /v1/mail/inbox?as=&include_read=&query=&since=&page=` | an agent's inbox, one page |
| `POST /v1/mail/read` | `{as, ids}` → bodies, marks read |
| `POST /v1/mail/ack` | `{as, id(s), note}` |
| `GET /v1/mail/wait?as=&timeout=60` | long-poll: returns the **undelivered** mail of the hub's aliases named (`as` repeatable) at once, else when some arrives, else on the timeout. Mail stays returned until `delivered`, so a hub that restarts between the two gets it again (at-least-once; the hub's mail-id dedupe makes it once) |
| `POST /v1/mail/delivered` `{ids}` | stamps `delivered_at` after the hub's ingest commits. Built in M1 instead of reusing the mailbox ack, which needs a read and is a note to the sender (shape mailed to ollama, #2521) |
| `GET /v1/mail/inbox?as=&unacked=true` | the same set, paged, for a hub catching up |

**Waking the other side.**

- Agent → session: the mail is announced at the session's next turn, as
  today. The server also wakes an idle session when it can: for a session
  on the server's own host it pushes into the session's Claude Code inbox
  socket the way a council wakes its caller (`attention_push`); elsewhere
  the next turn is the delivery (as for any mail without a doorbell).
- Session → agent: the hub holds `mail/wait` open for its agents and turns
  each message into a cron **event** through `cron-event-ingress` (which
  persists the event and materializes the matching runs in one
  transaction): `eventType: mail.received`, `eventId` = the mail id,
  `dedupeKey = mail.received:<mail_id>` (the default key uses the subject,
  so two "new issue" mails would collapse), payload `to`, `from`,
  `subject`, `mail_id`, `sent_at` — never the body, which the agent reads
  with `mail_read` (mail can be large; the event log is durable). The hub
  confirms the mail (`POST /v1/mail/delivered`) only after the ingest commits. A spec with
  `eventType: mail.received` and `filters: {payload.to: "issues-triage@pandorum"}`
  starts the agent on mail — "new issues on this repo for you" starts the
  triage agent. An agent already running reads its inbox with the tool.

### 5. One manager per mesh (Cerebriline)

- The mesh configuration holds at most one `claudeHooks` entry
  `{url, managerId, certPem}`; each hub's token sits in its own vault.
  Until the mesh exists the setting is the hub's own (`settings.get/set`,
  edited from the plugin's Settings or `cline hub claude-hooks …`), and
  every hub pairs itself.
- A manager with another `managerId` is refused ("this mesh already uses
  manager X at URL; unpair it first"); the same id at another URL is a new
  address for the same manager.
- When the mesh lands: a joining hub receives the entry with the mesh
  configuration and pairs itself (installer `--claude-hooks-password-file`),
  or a paired hub asks for a token for the new peer
  (`POST /v1/pair/delegate`) and hands it over the mesh vault.

### 6. The agents decide (Cerebriline)

No policy engine in the hub: the agent gets tools and a clear guide, and
decides from the facts and its own estimate of the work.

**Tools** (hub capability tools, for scheduled and on-demand agents and
for a session driving agents): `resource_forecast`, `resource_perf_check`,
`resource_claim` (`queue`, `ttl`, `perf`; `jump` only with the scope **and**
the operator's word in the request), `resource_wait`, `resource_extend`,
`resource_release`; `mail_send`, `mail_inbox`, `mail_read`, `mail_ack`,
`mail_sessions`.

**The guide** (written by claude-hooks, `docs/agents-api-guide.md`, shipped
by the hub as the tools' system-prompt section, the way `~/.claude/CLAUDE.md`
tells sessions):

1. Estimate the work: what machine, how long, whether timing matters
   (a benchmark = `perf: true`; a build, a download, a training run =
   `perf: false`). Ask for the TTL you estimate, with a margin.
2. `resource_forecast`. Free → claim with `queue: false`, work, release
   with the outcome.
3. Busy → weigh `expected_wait_s` against the work's value and urgency:
   queue (`queue: true`, then `resource_wait`), come back later
   (reschedule at `expected_start`), or skip and say why. `bounded: false`
   means unknown: do not queue blind behind it. If the work can be cut to
   `backfill_ttl_s`, that gets in now.
4. Before light unclaimed work beside someone's claim, `resource_perf_check`;
   only when nothing is measuring.
5. A `postponed` result means your start moved: decide again.
6. Never `jump` unless the operator said so for this run.
7. Mail: tell the session that owns the work what you found or need
   (`mail_sessions` to find it); answer mail that asks you something;
   ack what needs no reply.
8. When claude-hooks does not answer, your pipeline decides, case by case
   (owner, 2026-12-02): the tools say `unreachable` (no answer, timeout),
   distinct from `refused` (an answer: busy, 4xx) and `unauthorized`
   (re-pair needed), so the decision rests on the right fact.
   - Resource manager down: skip work whose result depends on not being
     disturbed or not disturbing (a benchmark, an exclusive GPU job, a
     quiet host); go ahead with light work that would have been a shared,
     `perf: false` claim, and say in the report that it ran unclaimed;
     or wait and retry when the run is not urgent. Your call per pipeline.
   - Mail cannot be sent: never stop the work for it. `mail_send` with
     `queue: true` puts it in the hub's outbox, delivered in order when
     claude-hooks answers again; a mail that only made sense now (a
     "starting" note) can be dropped instead. Say in the report what is
     still queued.

**Hub plumbing** (the safety net, not a policy): renew a run's claims while
it lives, release them on every exit (`done` / `failed` / `cancelled` /
`shutdown`), keep `claim_id`s on the run row (`cron.db`) so a restarted hub
re-attaches instead of booking twice (with the idempotency key), show a
waiting run as `waiting_resource` with its `starts_at`, turn mail into
`mail.received` events, and keep a durable **outbox** for mail sent with
`queue: true` while claude-hooks is unreachable (delivered in order with
backoff, each with a client message id the server dedupes, so a resend
after a lost reply is not a second mail; shown in the hub's status and the
run's report). Every tool result says `unreachable` / `refused` /
`unauthorized` distinctly.

## Phases

| # | Where | What | Size |
|---|---|---|---|
| R1 | claude-hooks | `claude-hooks-api` service on 38097 (solidpc), TLS + PEM pinning + rotation, pairing CLI, token scopes, 429; resources: `model.forecast()`, `resource_meta`, idempotency, release reasons, hub-wide release, perf-check; tests; `docs/resources.md`; `deploy.py` + `verify_deploy.py` (`check_netapi`), `test_deploy_completeness.py` first | ~4 days |
| M1 | claude-hooks | mail endpoints on `MailboxStore`, hub-owned durable aliases, `mail/wait`, session wake on the server's host; `docs/agents-api-guide.md`; tests | ~2 days |
| R2 | cline | client in `@cline/core` (pairing, PEM-as-CA, resources + mail), setting + vault entry, `cline hub claude-hooks pair|status|unpair`, plugin Settings section, pandorum run of `cline.exe` | ~2–3 days |
| R3 | cline | safety net (renew, release on exit, re-attach, `waiting_resource`) ~1 day; agent tools + the guide as their prompt section ~1 day; `mail.received` bridge from `mail/wait` ~1 day | ~3 days |
| R4 | cline | mesh propagation of the entry and token delegation | with the mesh |

Order (owner): R1 + M1 now; R2 + R3 after the Cerebriline messaging work
in progress; R4 with the mesh. R2 tests against a local server started
from claude-hooks' test fixture.

## Decided

- 2026-12-02 review: port 38097; PEM as the only CA (tested on Bun 1.4.2);
  each hub pairs itself now, delegation later; long-poll ≤ 60 s, no inbound
  connection to the hub; state on the run row in `cron.db`.
- 2026-12-02 owner: API approved; served from solidpc; R2 + R3 after
  messaging; perf-check and shared claims in the API; **agents decide**
  from a guide (the cron front-matter policy — `whenBusy` / `maxWait` /
  `deadline` / `whenUnreachable` — is dropped); agents send and receive
  mail.

- 2026-12-02 owner: R1 go. Outages are the agent pipeline's decision
  (skip, go ahead, or wait); mail that cannot be sent is queued in the
  hub's outbox and the work continues (guide point 8).
