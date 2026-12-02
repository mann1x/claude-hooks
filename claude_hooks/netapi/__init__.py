"""claude-hooks over the network, for unattended agents (ch-34).

``claude-hooks-api`` serves the resource manager (and, from M1, the
mailbox) to Cerebriline hubs on the LAN: HTTPS with a self-signed
certificate the hub pins as its only CA, per-hub bearer tokens handed out
by a password-keyed pairing. Plan and API: ``docs/PLAN-resource-api.md``;
reference: ``docs/netapi.md``.

- :mod:`.pairing` — the pairing password, the proofs, tokens and scopes.
- :mod:`.certs` — the server's certificate.
- :mod:`.server` — the HTTP routes over :class:`ResourceStore`.
- :mod:`.cli` — ``claude-hooks-api serve | pairing … | status``.

Stdlib only, except the certificate: ``cryptography`` when installed
(extra ``netapi``), else the ``openssl`` command.
"""

API_VERSION = 1
DEFAULT_PORT = 38097
