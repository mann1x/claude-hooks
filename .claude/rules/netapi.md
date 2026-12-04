---
description: claude-hooks-api — the resource manager served over HTTPS to LAN hubs, paired with a password
globs: claude_hooks/netapi/**,bin/claude-hooks-api,bin/claude-hooks-api.cmd,systemd/claude-hooks-api.service,tests/test_netapi.py,docs/netapi.md,docs/agents-api-guide.md
---

- `claude-hooks-api` (`claude_hooks/netapi/`: `server.py`, `pairing.py`, `certs.py`, `cli.py`) serves the resource manager to the Cerebriline hubs, so unattended agents claim machines the same way Claude sessions do. There is one manager per mesh, on the host that reaches the store. Reference: `docs/netapi.md`; agent usage: `docs/agents-api-guide.md`.
- Config is the `netapi` block in `config/claude-hooks.json`: `enabled` (default `false`), `bind`, `port` (`38097`; 38096 belongs to the consultants engine), `tls` (`true`; `false` only for loopback tests), `default_lease_s` (300, 60–3600 accepted), `max_wait_s` (60) and `san`. Default config and example: `claude_hooks/config.py`, `config/claude-hooks.example.json`.
- It is a deployable artifact. `install.py` `_install_netapi_systemd` writes `systemd/claude-hooks-api.service` only where `netapi.enabled` is set, `scripts/deploy.py` restarts it like any other unit, and `check_netapi` in `scripts/verify_deploy.py` checks it. Tests: `tests/test_deploy_completeness.py`.
- State lives in `~/.claude/claude-hooks-api/` (`$CLAUDE_HOOKS_API_DIR`): `pairing.json` (mode 0600: the password-derived key plus each hub's token hash and scopes) and `server.crt` / `server.key`. The server re-reads the pairing file whenever it changes, so revoke, grant and off take effect at once.
- The password never crosses the network. Pairing is a mutual HMAC over both nonces and the certificate's SHA-256, keyed by `scrypt(password, salt)`. After pairing, the hub pins the server's PEM as its only CA. Never use `rejectUnauthorized: false` with a fingerprint check, because Bun ignores `checkServerIdentity` once verification is off. Wrong proofs are limited to 5 per address per minute; after that the server answers `429` with `Retry-After`.
- Each hub gets its own bearer token (`chk_<id>_<secret>`, stored hashed) with scopes `resources` + `mail`. `jump` is added only by `claude-hooks-api pairing grant <hub> jump`, which the operator runs.
- A claim's owner is `hub:<hub_id>:<run_id>`. The server sets the store's `session_prefix` from the token, never from the request. `run_id` / `idempotency_key` makes a retried claim return the existing one. A claim with no renewal lapses after its lease. `ttl_s` and `perf` are required on every claim.
  ```bash
  claude-hooks-api pairing set      # set the pairing password (prompts twice)
  claude-hooks-api status           # answering, over its own pinned TLS
  claude-hooks-api pairing show     # open/closed, paired hubs, scopes, last use
  claude-hooks-api cert rotate      # make the next certificate; then cert switch + restart
  ```
- Mail (M1, `claude_hooks/netapi/mail.py`, scope `mail`) goes through `MailboxStore` only: an agent is a durable alias with `owner = hub:<hub_id>` (from the token), and every call acts as one (`from` / `as`, `MailRoutes._as()`), never as a session. `client_msg_id` (column on `session_messages`, `MailboxStore.sent_with_client_id()`) makes a resend return the first send's ids. `/v1/mail/wait` returns undelivered, unread mail without bodies (`undelivered()`); `/v1/mail/delivered` stamps `delivered_at` (`mark_delivered()`, only the hub's own mail) — never reuse the mailbox ack for it (it needs a read and is a note to the sender). Both columns come from `schema.ADDED_MESSAGE_COLUMNS` through `missing_columns(…, table)`.
- Waking a session on the server's host: `run.py` publishes `CLAUDE_CODE_MESSAGING_SOCKET` / `_TOKEN` to `~/.claude/claude-hooks-inbox/<client pid>.json` (0700 dir, 0600 file; `CLAUDE_HOOKS_INBOX_DIR` overrides, `tests/conftest.py` isolates it) via `claude_hooks/mailbox/inbox_socket.py`; `wake()` posts only to a record whose pid and start time match the registry row's live process. Never put the socket or token in the registry or any served record.
- Tests: `tests/test_netapi.py`, `tests/test_netapi_mail.py`.
