---
description: Durable mailbox aliases — an (alias, host) slot that lasts without a running session
globs: claude_hooks/mailbox/**,tests/test_mailbox.py,tests/test_mailbox_durable.py,tests/test_mailbox_relay.py,docs/mailbox.md
---

- A durable alias (ch-18) is an address that lasts without a session behind it. Use it for a cloud thread that would otherwise act as its local session's alias, or a file mailbox (`claude-mailbox@pandorum`) that nothing registers between sessions. Reference: `docs/mailbox.md` "Durable aliases".
- Durability belongs to the `(alias, host)` slot, not to the session holding it. `session_registry` carries `durable` / `owner` / `durable_until` (`schema.ADDED_REGISTRY_COLUMNS` in `claude_hooks/mailbox/schema.py`). Register, claim and touch carry durability over to the row that replaces the old one. The 12 h / 24 h eviction and the 30-day sweep skip a durable row. `forget()` keeps the row and clears only the process. A durable slot with no running process can be taken by its exact name (no `-2`). Once `durable_until` has passed, the row is ordinary again and the quiet rule removes it.
- MCP `mailbox-durable` (`register` / `remove` / `list`) is the ninth mailbox tool, on both memory servers. A bare alias means `@cloud`. The owner is the caller's `alias@host`. Only the owner may act as the alias: `from` on `mailbox-send`, `as` on `mailbox-list` / `-read` / `-ack` / `-sent` / `-edit` / `-cancel`, all through the same dispatch as that alias. Don't name it `mailbox-alias`, because the file relay's op of that name means take-an-alias.
- Three cases are refused: another owner's durable alias, a slot a live session holds, and an alias live on another host. The CLI's `--force` skips the first two, never the third, because a second live alias would make the bare name ambiguous.
- If no session is behind the alias, its registry key is `<host>-<alias>` (`cloud-osync`), the same key the file relay uses, so the relay and the MCP tools reach one mailbox.
- The row's `os` comes from `register_durable(os_label=)` (CLI `--os`). If it isn't given, an alias for this host gets this machine's `os_name()` and an alias for another host gets `""`, because this machine can't see that host's OS. Before this, `claude-mailbox@pandorum` registered from solidpc was listed as `[linux]`. Re-registering keeps the stored `os` unless `--os` is given (`COALESCE`).
- To register an alias from a shell (`claude_hooks/mailbox/aliases.py`, writes to the shared store; `--owner` defaults to the alias itself):
  ```bash
  python -m claude_hooks.mailbox.aliases register claude-mailbox@pandorum --os windows
  python -m claude_hooks.mailbox.aliases register osync --owner claude-hooks@solidpc --ttl 30d
  python -m claude_hooks.mailbox.aliases list
  python -m claude_hooks.mailbox.aliases remove osync@cloud
  ```
- Tests: `tests/test_mailbox_durable.py`.
