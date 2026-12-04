# claude-hooks-api: claude-hooks over the network

`claude-hooks-api` serves claude-hooks' resource manager (and, from M1, the
mailbox) to the Cerebriline hubs on the LAN, so agents that run unattended
claim machines exactly as Claude sessions do. The plan, the decisions behind
it and the hub's side are in [`PLAN-resource-api.md`](PLAN-resource-api.md);
how an agent should use it is in [`agents-api-guide.md`](agents-api-guide.md).

## Set it up (once per mesh)

There is one manager per mesh. Run the service on one host, the one that
reaches the store (solidpc here).

1. In `config/claude-hooks.json`:

   ```json
   "netapi": {"enabled": true, "port": 38097}
   ```

2. Run `python3 install.py` (or the step alone, see below). It writes
   `/etc/systemd/system/claude-hooks-api.service` and starts it. From then
   on `scripts/deploy.py` restarts it like any other unit, and
   `scripts/verify_deploy.py` checks it (`check_netapi`).
3. Set the pairing password the hubs will use:

   ```bash
   claude-hooks-api pairing set                 # prompts twice
   claude-hooks-api pairing set --password-file F
   ```

4. On each hub: `cline hub claude-hooks pair https://solidpc:38097 --password-file F`.

## Config (`netapi` in `config/claude-hooks.json`)

| Key | Default | |
|---|---|---|
| `enabled` | `false` | serve on this host (one host per mesh) |
| `bind` | `0.0.0.0` | listen address |
| `port` | `38097` | (38096 is the consultants engine's) |
| `tls` | `true` | HTTPS with the self-signed certificate; `false` only for loopback tests |
| `default_lease_s` | `300` | lease of a claim whose request names none (60–3600 accepted) |
| `max_wait_s` | `60` | longest long-poll |
| `san` | `[]` | extra names or addresses for the certificate (an overlay address, a DNS alias) |

State lives in `~/.claude/claude-hooks-api/` (`$CLAUDE_HOOKS_API_DIR`):
`pairing.json` (0600: the password-derived key, each hub's token hash and
scopes) and `server.crt` / `server.key`.

## Commands

```bash
claude-hooks-api serve                    # what the unit runs
claude-hooks-api status                   # is it answering (over its own pinned TLS)
claude-hooks-api pairing show             # open/closed, paired hubs, scopes, last use
claude-hooks-api pairing revoke <hub>     # name or id; its token stops working at once
claude-hooks-api pairing grant <hub> jump # let a hub's agents jump the queue (operator only)
claude-hooks-api pairing ungrant <hub> <scope>
claude-hooks-api pairing off | on         # stop / resume new pairings; tokens stay
claude-hooks-api cert show                # fingerprint and expiry
claude-hooks-api cert rotate              # make the next certificate; hubs fetch it
claude-hooks-api cert switch              # make it current, then restart the service
```

A change to the pairing file (revoke, grant, off) takes effect in the
running server at once: the file is re-read when it changes.

## Pairing and TLS

- The password never crosses the network. The server sends a salt, a
  single-use nonce and its certificate. The hub proves it knows
  `scrypt(password, salt)` with an HMAC over both nonces and the
  certificate's SHA-256, and the server proves the same back. A man in the
  middle can neither learn the password nor put his certificate in front
  of the hub.
- The hub then pins **the server's PEM as its only CA** (Bun / Node
  `tls: {ca: pem}`). Never `rejectUnauthorized: false` with a fingerprint
  check: Bun ignores `checkServerIdentity`'s verdict once verification is
  off (tested with Bun 1.4.2). The certificate's SANs cover the host's
  names and addresses, so host-name checking stays on.
- Each hub gets its own bearer token (`chk_<id>_<secret>`, stored hashed),
  scoped `resources` + `mail`. `jump` only by `pairing grant`.
- Wrong proofs: 5 per address per minute, then `429` with `Retry-After`.
- Rotation: `cert rotate` makes the next certificate, which hubs fetch with
  their token (`POST /v1/pair/rotate`); `cert switch` and a restart make it
  current. A hub that missed it pairs again with the password.

## Resources API

All JSON over HTTPS, `Authorization: Bearer <token>` (not needed for
`/v1/health` and `/v1/pair/*`). Every response carries the server's `now`.
Errors: `{"error": {"code", "message"}}`, with the HTTP status. Items use
the CLI's syntax (`solidpc/gpu0:exclusive`, `solidpc:shared`, `solidpc:quiet`;
no mode = exclusive), several at once, granted all or nothing.

| Call | |
|---|---|
| `GET /v1/health` | `version`, `api_version`, `features`, `manager_id`, `pairing_open`, `mail` |
| `GET /v1/resources` | holders, queue, capacities, definitions |
| `POST /v1/resources/forecast` `{items, ttl_s}` | what a claim asked now would get (below); books nothing |
| `GET /v1/resources/perf-check?host=` | `{measuring, holder}`: someone else's measurement (quiet, or `perf: true`) on that host |
| `POST /v1/resources/claims` | `{items, ttl_s, perf, reason, queue, lease_s, idempotency_key, jump, agent: {name, run_id, host}}` → 201 (new) / 200 (same key again) |
| `GET /v1/resources/claims/{id}` | state, `starts_at`, `ends_at`, `lease_expires_at`; 404 with `why` once gone |
| `GET /v1/resources/claims/{id}/wait?timeout=60&known_start=` | long-poll: `event` = `granted` / `postponed` / `extended` / `ended` / `timeout` |
| `POST /v1/resources/claims/{id}/renew` `{ttl_s \| by_s}` | heartbeat (lease); with a duration, extend |
| `DELETE /v1/resources/claims/{id}?reason=` | release: `done` / `failed` / `cancelled` / `skipped` / `shutdown` |
| `DELETE /v1/resources/claims?reason=` | release every claim of this hub |
| `GET /v1/resources/events?since=&limit=` | the event log |

Rules worth knowing:

- `ttl_s` and `perf` are required on a claim. `perf: true` means timing
  matters (a measurement); `false` means a build, a download or a training
  run, which others may do light work beside.
- `queue: false` and busy → `409 busy` with the forecast; nothing is booked.
- A claim's owner is `hub:<hub_id>:<run_id>`. The same `run_id` (or
  `idempotency_key`) again returns the existing claim, queued or granted, so
  a retry after a lost reply never books twice. A hub can see, renew,
  extend and release only its own claims.
- An agent's claim lives by its lease (default 300 s). Renew it (or keep a
  `wait` open, which renews too) or it lapses: a hub that dies frees what it
  held within one lease.
- `wait` needs `known_start` (the `starts_at` last seen) to report a
  postponement that happened between two polls.

### Forecast

```json
{"grantable": false,
 "items": [{"item": "solidpc/gpu0:exclusive", "free": false,
            "blocked_by": [{"claim": "…", "holder": "omni@solidpc#4208dc",
                            "reason": "K-FAC ladder", "perf": false,
                            "ends_at": "2026-12-02T18:40:00Z"}]}],
 "expected_start": "2026-12-02T18:40:00Z", "expected_wait_s": 2400,
 "bounded": true, "queue_ahead": 0, "backfill_ttl_s": null,
 "perf_holder": null, "now": "2026-12-02T18:00:00Z"}
```

- `expected_start` is a lower bound: holders may finish early; it moves
  later only when someone jumps or extends, and a waiting claim is told.
- `bounded: false` (`expected_start: null`): something ahead has no end.
  The wait is unknown, not long.
- `backfill_ttl_s`: the longest TTL granted now without delaying anyone
  (`-1` = any); `null` when a holder is in the way.

## Mail API

Scope `mail` (on by default), on the same `MailboxStore` the sessions use:
addressing (`alias`, `alias@host`, `alias*`), dedupe, paging and expiry are
the mailbox's own. An agent's address is a **durable alias owned by its
hub** (`owner = hub:<hub_id>`, from the token), so it receives mail while no
run is going; a token acts only as aliases its hub owns (`403
not_your_alias` otherwise), and the mailbox's refusals hold (another
owner's durable alias, a live session's alias, an alias live on another
host → `409 refused`).

| Call | |
|---|---|
| `POST /v1/mail/aliases` `{alias, ttl_days?, os?}` | register (201) or renew (200); a bare alias takes the hub's host |
| `GET /v1/mail/aliases` | this hub's aliases |
| `DELETE /v1/mail/aliases/{alias[@host]}` | remove one |
| `GET /v1/mail/sessions?alias=&os=` | who can be written to; `agent: true` for hub aliases |
| `POST /v1/mail/messages` `{from, to, subject, body, priority?, client_msg_id?, expires_days?}` | 201 `{ids, destinations, skipped, woken}`; the same `client_msg_id` from the same alias again → 200 with the first send's `ids` and `duplicate: true` |
| `GET /v1/mail/inbox?as=&include_read=&query=&since=&page=&limit=` | one page, no bodies |
| `POST /v1/mail/read` `{as, ids}` | bodies; marks them read |
| `POST /v1/mail/ack` `{as, id(s), note}` | the reply note the sender sees (needs the mail read) |
| `GET /v1/mail/wait?as=&as=&timeout=60` | the hub's bridge: undelivered, unread mail of the named aliases (none named = all of the hub's), at once or as it arrives, never bodies |
| `POST /v1/mail/delivered` `{ids, as?}` | stamp `delivered_at` once the hub has committed the mail (its event ingest); `already` lists ids confirmed before. Any id that is not mail for this hub's aliases (or does not exist) → `403 not_your_mail` with `foreign`, and nothing is stamped |

- **Delivery is at least once.** `wait` keeps returning a message until
  `delivered` stamps it (or someone reads it), so a hub that dies between
  the two gets it again; the hub's mail-id dedupe makes it once. Mail ids
  are never reused (`BIGSERIAL` / SQLite `AUTOINCREMENT`, kept through
  expiry and cleanup), so a hub may key on them across restarts.
  `delivered_at` is a column of its own: the mailbox ack needs a read and is
  a note to the sender, so it cannot also mean "the hub has it".
- **Waking a session.** Mail to a session on this server's host is pushed
  into that session's Claude Code inbox (an idle session starts a turn; the
  line says it is not the user). Each session's hook launcher publishes its
  inbox socket and token to `~/.claude/claude-hooks-inbox/<pid>.json`
  (directory 0700, file 0600, never the shared registry), and the server
  trusts a record only for the live process it names (pid and start time).
  Elsewhere the session's next turn is the delivery, as for any mail.
  `woken` lists who was reached.
- No mailbox on the server's host (no pgvector / sqlite_vec) → every
  `/v1/mail` call answers `503 mail_unavailable`, and `/v1/health` says
  `mail: false`.

## Tests

`tests/test_netapi.py` (pairing, both certificate makers, every route over
real HTTPS, a wrong certificate refused), `tests/test_netapi_mail.py` (the mail
routes, the wait / delivered bridge, the inbox record), `TestForecast` and
`TestNetApiStore` in `tests/test_resources.py`, `TestNetApi` in
`tests/test_deploy_completeness.py`.
