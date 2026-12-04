"""``claude-hooks-api`` — the network API's server and its pairing.

    claude-hooks-api serve [--bind ADDR] [--port N] [--no-tls]
    claude-hooks-api pairing set [--password-file F]
    claude-hooks-api pairing show
    claude-hooks-api pairing revoke <hub>
    claude-hooks-api pairing grant <hub> <scope>   (scope: jump, mail, resources)
    claude-hooks-api pairing ungrant <hub> <scope>
    claude-hooks-api pairing off | on
    claude-hooks-api cert show | rotate
    claude-hooks-api status

Config: ``netapi`` in ``config/claude-hooks.json`` (``enabled``, ``bind``,
``port``, ``tls``, ``default_lease_s``, ``max_wait_s``, ``san``). State
(pairing file, certificate) in ``~/.claude/claude-hooks-api/``
(``$CLAUDE_HOOKS_API_DIR``). Reference: docs/netapi.md.
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from claude_hooks.netapi import DEFAULT_PORT, certs
from claude_hooks.netapi.pairing import Pairing, PairingError, state_dir

DEFAULTS = {"enabled": False, "bind": "0.0.0.0", "port": DEFAULT_PORT,
            "tls": True, "default_lease_s": 300, "max_wait_s": 60, "san": []}


def settings(config: Optional[dict] = None) -> dict:
    if config is None:
        from claude_hooks.config import load_config
        config = load_config()
    return {**DEFAULTS, **(config.get("netapi") or {})}


def _read_password(path: Optional[str]) -> str:
    if path:
        return Path(path).read_text(encoding="utf-8").splitlines()[0].strip()
    if not sys.stdin.isatty():
        # No terminal (a `!` command in Claude Code, a script): read one
        # line, and say so when there was none rather than calling an
        # empty password too short.
        line = sys.stdin.readline().strip()
        if not line:
            raise SystemExit(
                "no terminal to ask in and nothing on stdin: run it in a "
                "terminal, or use --password-file F (first line of F)")
        return line
    a = getpass.getpass("pairing password: ")
    if a != getpass.getpass("again: "):
        raise SystemExit("the two passwords differ; nothing changed")
    return a


def _when(t: float) -> str:
    if not t:
        return "never"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def cmd_serve(args, cfg: dict) -> int:
    from claude_hooks.config import load_config
    from claude_hooks.netapi.server import Api, ApiServer
    from claude_hooks.resources.store import ResourceStore
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: "
                               "%(message)s")
    directory = state_dir()
    tls = cfg["tls"] and not args.no_tls
    if tls:
        certs.ensure(directory, cfg.get("san") or [])
    config = load_config()
    store = ResourceStore.from_config(config)
    try:
        from claude_hooks.mailbox.relay import _store_from_config
        mail_store = _store_from_config(config)
    except Exception as e:
        logging.getLogger("claude_hooks.netapi").warning(
            "claude-hooks-api: no mailbox (%s); /v1/mail answers 503", e)
        mail_store = None
    api = Api(store, Pairing(directory / "pairing.json"),
              cert_dir=directory,
              default_lease_s=int(cfg["default_lease_s"]),
              max_wait_s=float(cfg["max_wait_s"]),
              mail_store=mail_store)
    bind = args.bind or cfg["bind"]
    port = int(args.port or cfg["port"])
    srv = ApiServer((bind, port), api, tls=tls)
    logging.getLogger("claude_hooks.netapi").info(
        "claude-hooks-api on %s://%s:%d, manager %s, pairing %s, mail %s",
        "https" if tls else "http", bind, port, api.manager_id,
        "open" if api.pairing.open else "closed",
        "on" if mail_store is not None else "off")

    def stop(*_):
        srv.shutdown()
    signal.signal(signal.SIGTERM, lambda *_: __import__("threading").Thread(
        target=stop, daemon=True).start())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        store.close()
    return 0


def cmd_pairing(args, cfg: dict) -> int:
    p = Pairing(state_dir() / "pairing.json")
    try:
        if args.action == "set":
            p.set_password(_read_password(args.password_file))
            print("pairing password set; hubs pair with "
                  "`cline hub claude-hooks pair https://<this host>:"
                  f"{cfg['port']} --password-file <file>`")
        elif args.action in ("off", "on"):
            p.set_open(args.action == "on")
            print(f"pairing {'open' if args.action == 'on' else 'closed'} "
                  "(paired hubs keep their tokens)")
        elif args.action == "show":
            print(f"pairing: {'open' if p.open else 'closed' if p.configured else 'no password set'}")
            hubs = p.hubs()
            if not hubs:
                print("no paired hubs")
            for h in hubs:
                print(f"  {h.name or '-'} [{h.hub_id}] on {h.host or '?'}: "
                      f"scopes {', '.join(h.scopes)}; paired "
                      f"{_when(h.paired_at)}, last used {_when(h.last_used)}"
                      f"{' from ' + h.last_addr if h.last_addr else ''}")
        elif args.action == "revoke":
            h = p.revoke(args.hub)
            print(f"revoked {h.name} [{h.hub_id}]" if h else
                  f"no single hub named {args.hub}")
            return 0 if h else 1
        elif args.action in ("grant", "ungrant"):
            h = p.grant(args.hub, args.scope, on=args.action == "grant")
            if h is None:
                print(f"no single hub named {args.hub}")
                return 1
            print(f"{h.name or h.hub_id}: scopes {', '.join(h.scopes)}")
    except PairingError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_cert(args, cfg: dict) -> int:
    directory = state_dir()
    if args.action == "rotate":
        # The next certificate is offered to hubs (/v1/pair/rotate) until
        # `cert switch` makes it current.
        nxt = directory / "next"
        pem = certs.make(nxt, cfg.get("san") or [])
        for a, b in (("server.crt", "server.next.crt"),
                     ("server.key", "server.next.key")):
            (nxt / a).replace(directory / b)
        nxt.rmdir()
        print(f"next certificate made ({certs.fingerprint(pem)[:16]}…); hubs "
              "fetch it with their token. Run `claude-hooks-api cert switch` "
              "once they have, then restart the service.")
        return 0
    if args.action == "switch":
        for a, b in (("server.next.crt", "server.crt"),
                     ("server.next.key", "server.key")):
            src = directory / a
            if not src.is_file():
                print("no next certificate (cert rotate first)")
                return 1
            src.replace(directory / b)
        print("switched; restart claude-hooks-api")
        return 0
    crt = certs.cert_paths(directory)[0]
    if not crt.is_file():
        print("no certificate yet (made at the first `serve`)")
        return 1
    pem = crt.read_text(encoding="ascii")
    print(f"sha256 {certs.fingerprint(pem)}")
    exp = certs.expires(pem)
    if exp:
        print(f"valid until {exp}")
    return 0


def cmd_status(args, cfg: dict) -> int:
    """Asks the running server's /v1/health over its own pinned TLS."""
    import ssl
    import urllib.request
    directory = state_dir()
    host = "localhost" if cfg["bind"] in ("0.0.0.0", "::", "") else cfg["bind"]
    scheme = "https" if cfg["tls"] else "http"
    url = f"{scheme}://{host}:{cfg['port']}/v1/health"
    ctx = None
    if cfg["tls"]:
        crt = certs.cert_paths(directory)[0]
        if not crt.is_file():
            print(f"not running ({url}): no certificate yet")
            return 1
        ctx = certs.client_context(crt.read_text(encoding="ascii"))
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as r:
            data = json.loads(r.read())
    except (OSError, ssl.SSLError, ValueError) as e:
        print(f"not answering at {url}: {e}")
        return 1
    print(f"up at {url}: version {data.get('version')}, api "
          f"v{data.get('api_version')}, manager {data.get('manager_id')}, "
          f"pairing {'open' if data.get('pairing_open') else 'closed'}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="claude-hooks-api",
                                 description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the server")
    s.add_argument("--bind")
    s.add_argument("--port", type=int)
    s.add_argument("--no-tls", action="store_true",
                   help="plain HTTP (tests and loopback debugging only)")
    pr = sub.add_parser("pairing", help="the pairing password and hubs")
    pr_sub = pr.add_subparsers(dest="action", required=True)
    ps = pr_sub.add_parser("set")
    ps.add_argument("--password-file")
    pr_sub.add_parser("show")
    pr_sub.add_parser("off")
    pr_sub.add_parser("on")
    rv = pr_sub.add_parser("revoke")
    rv.add_argument("hub")
    for name in ("grant", "ungrant"):
        g = pr_sub.add_parser(name)
        g.add_argument("hub")
        g.add_argument("scope")
    c = sub.add_parser("cert", help="the server certificate")
    c.add_argument("action", choices=["show", "rotate", "switch"],
                   nargs="?", default="show")
    sub.add_parser("status", help="is the server answering")
    args = ap.parse_args(argv)
    cfg = settings()
    return {"serve": cmd_serve, "pairing": cmd_pairing, "cert": cmd_cert,
            "status": cmd_status}[args.cmd](args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
