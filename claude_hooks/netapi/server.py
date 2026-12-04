"""The HTTP routes of ``claude-hooks-api`` (docs/PLAN-resource-api.md §3).

A stdlib ``ThreadingHTTPServer`` over HTTPS. Every grant is still decided
by :class:`ResourceStore` (and so by ``model.plan()``); this module only
authenticates, translates JSON and scopes each hub to its own claims: a
claim made here has the session id ``hub:<hub_id>:<run_id>``, and the
``hub:<hub_id>:`` prefix — taken from the token, never from the request —
is what lets the hub renew, extend or release it.

Errors have one shape everywhere: ``{"error": {"code", "message"}}``.
Every response carries the server's ``now`` (ISO-8601 UTC); hubs schedule
renewals from it, not from their own clocks.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from claude_hooks.netapi import API_VERSION, certs
from claude_hooks.netapi.pairing import Hub, Pairing, PairingError
from claude_hooks.resources import model
from claude_hooks.resources.store import Owner, ResourceStore, parse_iso

log = logging.getLogger("claude_hooks.netapi")

FEATURES = ("resources", "forecast", "perf-check", "idempotency",
            "hub-release", "pairing-v1", "mail", "mail-wait",
            "mail-delivered", "client-msg-id")
MAX_BODY = 256 * 1024
MAX_WAIT_S = 60.0
DEFAULT_LEASE_S = 300
MIN_LEASE_S, MAX_LEASE_S = 60, 3600
RELEASE_REASONS = ("done", "failed", "cancelled", "skipped", "shutdown")
_RUN_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 extra: Optional[dict] = None,
                 headers: Optional[dict] = None):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra or {}
        self.headers = headers or {}


def iso_ts(t: Optional[float]) -> Optional[str]:
    if t is None or t == model.NEVER:
        return None
    return datetime.fromtimestamp(t, timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def _version() -> str:
    try:
        from claude_hooks import __version__
        return str(__version__)
    except Exception:
        return "unknown"


class Api:
    """The routes, independent of the socket (tests call :meth:`handle`)."""

    def __init__(self, store: ResourceStore, pairing: Pairing, *,
                 cert_dir: Path, clock: Callable[[], float] = time.time,
                 default_lease_s: int = DEFAULT_LEASE_S,
                 max_wait_s: float = MAX_WAIT_S,
                 mail_store=None, here: Optional[str] = None,
                 mail_wait_poll_s: Optional[float] = None,
                 wake_fn: Optional[Callable] = None):
        from claude_hooks.netapi.mail import WAIT_POLL_S, MailRoutes
        self.store, self.pairing, self.cert_dir = store, pairing, cert_dir
        if here is None:
            from claude_hooks.mailbox.store import host_name
            here = host_name()
        self.mail = MailRoutes(
            mail_store, here=here, error=ApiError, clock=clock,
            wait_poll_s=(WAIT_POLL_S if mail_wait_poll_s is None
                         else mail_wait_poll_s), wake_fn=wake_fn)
        self.clock = clock
        self.default_lease_s = default_lease_s
        self.max_wait_s = max_wait_s
        self._manager_id: Optional[str] = None

    @property
    def manager_id(self) -> str:
        if self._manager_id is None:
            self._manager_id = self.store.manager_id()
        return self._manager_id

    def cert_pem(self) -> str:
        return certs.cert_paths(self.cert_dir)[0].read_text(encoding="ascii")

    # ─── dispatch ────────────────────────────────────────────────────

    def handle(self, method: str, path: str, query: dict, body: dict,
               token: str, addr: str) -> tuple[int, dict, dict]:
        """``(status, json, headers)`` for one request."""
        try:
            status, out = self._route(method, path, query, body, token, addr)
            headers = {}
        except ApiError as e:
            status, out, headers = e.status, {"error": {
                "code": e.code, "message": str(e)}, **e.extra}, e.headers
        except PairingError as e:
            status = e.status
            out = {"error": {"code": e.code, "message": str(e)}}
            headers = ({"Retry-After": str(e.retry_after)}
                       if e.retry_after else {})
        except model.SpecError as e:
            status, headers = 400, {}
            out = {"error": {"code": "bad_request", "message": str(e)}}
        except Exception as e:                      # pragma: no cover
            log.exception("netapi: %s %s failed", method, path)
            status, headers = 500, {}
            out = {"error": {"code": "internal", "message":
                             f"{type(e).__name__}: {e}"}}
        out.setdefault("now", iso_ts(self.clock()))
        return status, out, headers

    def _route(self, method, path, query, body, token, addr):
        parts = [p for p in path.split("/") if p]
        if parts[:1] != ["v1"]:
            raise ApiError(404, "not_found", f"no route {path}")
        p = parts[1:]
        if p == ["health"] and method == "GET":
            return 200, self.health()
        if p[:1] == ["pair"]:
            if p == ["pair", "hello"] and method == "GET":
                return 200, self.pair_hello()
            if p == ["pair"] and method == "POST":
                return 200, self.pair(body, addr)
            if p == ["pair", "rotate"] and method == "POST":
                self._auth(token, addr)
                return 200, self.pair_rotate()
        if p[:1] == ["resources"]:
            hub = self._auth(token, addr, scope="resources")
            return self._resources(method, p[1:], query, body, hub)
        if p[:1] == ["mail"]:
            hub = self._auth(token, addr, scope="mail")
            return self.mail.route(method, p[1:], query, body, hub,
                                   self.max_wait_s)
        raise ApiError(404, "not_found", f"no route {method} {path}")

    def _auth(self, token: str, addr: str, scope: str = "") -> Hub:
        hub = self.pairing.authenticate(token, addr)
        if hub is None:
            raise ApiError(401, "unauthorized",
                           "no valid token: pair this hub again "
                           "(cline hub claude-hooks pair)")
        if scope and scope not in hub.scopes:
            raise ApiError(403, "forbidden",
                           f"this hub's token has no '{scope}' scope")
        return hub

    # ─── health + pairing ────────────────────────────────────────────

    def health(self) -> dict:
        return {"ok": True, "version": _version(), "api_version": API_VERSION,
                "features": list(FEATURES), "manager_id": self.manager_id,
                "pairing_open": self.pairing.open,
                "mail": self.mail.store is not None}

    def pair_hello(self) -> dict:
        out = self.pairing.hello()
        return {**out, "manager_id": self.manager_id,
                "cert_pem": self.cert_pem()}

    def pair(self, body: dict, addr: str) -> dict:
        token, hub, proof = self.pairing.pair(
            hub_id=str(body.get("hub_id") or ""),
            hub_name=str(body.get("hub_name") or ""),
            hub_host=str(body.get("hub_host") or ""),
            server_nonce=str(body.get("server_nonce") or ""),
            client_nonce=str(body.get("client_nonce") or ""),
            proof=str(body.get("proof") or ""),
            cert_sha256=certs.fingerprint(self.cert_pem()), addr=addr)
        log.info("netapi: paired hub %s (%s) from %s", hub.hub_id, hub.name,
                 addr)
        return {"token": token, "token_id": hub.token_id,
                "server_proof": proof, "manager_id": self.manager_id,
                "scopes": hub.scopes, "session_prefix": hub.session_prefix}

    def pair_rotate(self) -> dict:
        nxt = self.cert_dir / "server.next.crt"
        if nxt.is_file():
            return {"cert_pem": nxt.read_text(encoding="ascii"),
                    "pending": True}
        return {"cert_pem": self.cert_pem(), "pending": False}

    # ─── resources ───────────────────────────────────────────────────

    def _resources(self, method, p, query, body, hub: Hub):
        if p == [] and method == "GET":
            return 200, self.status()
        if p == ["forecast"] and method == "POST":
            return 200, self.forecast(body, hub)
        if p == ["perf-check"] and method == "GET":
            return 200, self.perf_check(_q(query, "host"), hub)
        if p == ["events"] and method == "GET":
            return 200, self.events(query)
        if p == ["claims"]:
            if method == "POST":
                return self.claim(body, hub)
            if method == "DELETE":
                return 200, self.release_hub(query, hub)
        if len(p) >= 2 and p[0] == "claims":
            cid = p[1]
            if len(p) == 2 and method == "GET":
                return 200, self.get_claim(cid, hub)
            if len(p) == 2 and method == "DELETE":
                return 200, self.release(cid, _q(query, "reason"), hub)
            if p[2:] == ["wait"] and method == "GET":
                return 200, self.wait(cid, query, hub)
            if p[2:] == ["renew"] and method == "POST":
                return 200, self.renew(cid, body, hub)
        raise ApiError(404, "not_found", f"no route {method} "
                       f"/v1/resources/{'/'.join(p)}")

    def _items(self, raw) -> tuple:
        names = raw if isinstance(raw, list) else (
            str(raw or "").replace(",", " ").split())
        items = tuple(model.parse_item(str(s)) for s in names if str(s))
        if not items:
            raise ApiError(400, "bad_request", "items: at least one resource "
                           "(e.g. \"solidpc/gpu0:exclusive\")")
        return items

    def _ttl(self, body: dict, required: bool = True) -> int:
        try:
            ttl = int(body.get("ttl_s") or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_request", "ttl_s must be seconds")
        if required and ttl <= 0:
            raise ApiError(400, "bad_request", "ttl_s is required: how long "
                           "the work holds the resources (backfill, and the "
                           "start others are told, depend on it)")
        return ttl

    def claim_json(self, c: model.Claim, out=None) -> dict:
        lease_end = None
        if c.lease_s > 0:
            r = parse_iso(c.renewed_at) or parse_iso(c.created_at)
            lease_end = iso_ts(r + c.lease_s) if r else None
        d = {"claim_id": c.id, "items": [str(i) for i in c.items],
             "state": c.state, "holder": c.owner, "reason": c.reason,
             "perf": model.perf_of(c), "ttl_s": c.ttl_s,
             "granted_at": c.granted_at or None,
             "ends_at": iso_ts(ResourceStore.end_of(c)),
             "lease_expires_at": lease_end, "jump": c.jump,
             "agent": c.alias if c.session_id.startswith("hub:") else None}
        if out is not None and not out.granted:
            d["position"] = out.position
            d["starts_at"] = iso_ts(out.starts_at)
            d["bounded"] = (out.starts_at is not None
                            and out.starts_at != model.NEVER)
            d["blocked_by"] = out.block.describe() if out.block else None
        elif c.state == "granted":
            d["starts_at"] = d["granted_at"]
        return d

    def status(self) -> dict:
        outs, capacity, defs = self.store.status()
        return {"manager_id": self.manager_id,
                "holders": [self.claim_json(o.claim) for o in outs
                            if o.granted],
                "queue": [self.claim_json(o.claim, o) for o in outs
                          if not o.granted],
                "capacity": capacity, "resources": defs}

    def forecast(self, body: dict, hub: Optional[Hub] = None) -> dict:
        items = self._items(body.get("items"))
        ttl = self._ttl(body)
        f = self.store.forecast(items, ttl_s=ttl)
        per = []
        for it, ways in f.items:
            per.append({"item": str(it), "free": not ways,
                        "blocked_by": [
                            {"capacity": True} if w is None else {
                                "claim": w.id, "items": w.label(),
                                "holder": w.owner, "state": w.state,
                                "reason": w.reason, "perf": model.perf_of(w),
                                "ends_at": iso_ts(ResourceStore.end_of(w))}
                            for w in ways]})
        hosts = sorted({model.root(i.resource) for i in items})
        perf = self._perf_holder(hosts, mine=None if hub is None else (
            lambda c: c.session_id.startswith(hub.session_prefix)))
        return {"grantable": f.grantable, "items": per,
                "expected_start": iso_ts(f.start),
                "expected_wait_s": (None if f.wait_s is None
                                    else int(f.wait_s)),
                "bounded": f.bounded, "queue_ahead": f.queue_ahead,
                "backfill_ttl_s": (None if f.backfill_ttl_s is None
                                   else -1 if f.backfill_ttl_s == model.NEVER
                                   else int(f.backfill_ttl_s)),
                "perf_holder": perf}

    def _perf_holder(self, hosts, mine) -> Optional[dict]:
        held = self.store.snapshot()
        for h in hosts:
            c = model.perf_holder_in(held, h, mine=mine)
            if c is not None:
                return {"claim": c.id, "items": c.label(),
                        "holder": c.owner, "reason": c.reason}
        return None

    def perf_check(self, host: str, hub: Hub) -> dict:
        if not host:
            raise ApiError(400, "bad_request", "host is required")
        holder = self._perf_holder(
            [host], mine=lambda c: c.session_id.startswith(hub.session_prefix))
        return {"host": host, "measuring": holder is not None,
                "holder": holder}

    def events(self, query: dict) -> dict:
        try:
            limit = max(1, min(500, int(_q(query, "limit") or 100)))
        except ValueError:
            limit = 100
        since = _q(query, "since")
        rows = self.store.events(limit)
        if since:
            rows = [r for r in rows if r["at"] > since]
        return {"events": rows}

    def _owner(self, body: dict, hub: Hub) -> Owner:
        agent = body.get("agent") or {}
        run_id = str(agent.get("run_id") or "")
        key = str(body.get("idempotency_key") or "")
        if key:
            if not key.startswith(hub.session_prefix):
                raise ApiError(400, "bad_request",
                               f"idempotency_key must start with "
                               f"{hub.session_prefix}")
            session = key
        elif run_id:
            session = hub.session_prefix + run_id
        else:
            raise ApiError(400, "bad_request", "agent.run_id (or an "
                           "idempotency_key) is required: each run is its "
                           "own claimant")
        if not _RUN_ID.match(session[len(hub.session_prefix):]):
            raise ApiError(400, "bad_request", "run ids are letters, digits "
                           "and . _ : - (at most 128)")
        name = str(agent.get("name") or "agent")[:60]
        host = str(agent.get("host") or hub.host or "unknown")[:80]
        return Owner(session_id=session,
                     alias=f"{hub.name or hub.hub_id}/{name}", host=host)

    def claim(self, body: dict, hub: Hub):
        items = self._items(body.get("items"))
        ttl = self._ttl(body)
        if "perf" not in body or not isinstance(body["perf"], bool):
            raise ApiError(400, "bad_request", "perf is required (true: "
                           "timing matters, a measurement; false: a build, a "
                           "download, a training run)")
        jump = bool(body.get("jump"))
        if jump and "jump" not in hub.scopes:
            raise ApiError(403, "forbidden", "jump needs the operator's "
                           "grant (claude-hooks-api pairing grant <hub> "
                           "jump) and the operator's word for this run")
        try:
            lease = int(body.get("lease_s") or self.default_lease_s)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_request", "lease_s must be seconds")
        lease = max(MIN_LEASE_S, min(MAX_LEASE_S, lease))
        owner = self._owner(body, hub)
        queue = body.get("queue", True) is not False
        if not queue:
            f = self.forecast({"items": [str(i) for i in items],
                               "ttl_s": ttl}, hub)
            if not f["grantable"]:
                raise ApiError(409, "busy", "not free now; nothing booked",
                               extra={"forecast": f})
        out = self.store.request(items, owner, reason=str(
            body.get("reason") or "")[:500], ttl_s=ttl, lease_s=lease,
            reuse=False, perf=body["perf"], jump=jump, idempotent=True)
        if not queue and not out.granted and not out.reused:
            # Lost a race between the forecast and the request.
            self.store.release([out.claim.id],
                               session_prefix=hub.session_prefix,
                               by="skipped")
            raise ApiError(409, "busy", "taken between the forecast and the "
                           "request; nothing booked")
        d = self.claim_json(out.claim, out)
        d["reused"] = out.reused
        d["postponed"] = [{"claim": w.id, "holder": w.owner,
                           "was": iso_ts(was), "now": iso_ts(then)}
                          for w, was, then in out.postponed]
        return (200 if out.reused else 201), d

    def _mine(self, cid: str, hub: Hub):
        out = self.store.get(cid)
        if out is None:
            raise ApiError(404, "gone", f"claim {cid} is not live (released, "
                           "expired or its lease lapsed)",
                           extra={"why": self._why_gone(cid)})
        if not out.claim.session_id.startswith(hub.session_prefix):
            raise ApiError(403, "forbidden", f"claim {cid} is not this hub's")
        return out

    def _why_gone(self, cid: str) -> Optional[str]:
        for ev in self.store.events(200):
            if ev["claim_id"] == cid and ev["event"] in (
                    "released", "force_released", "expired", "holder_gone",
                    "lease_lapsed"):
                return ev["event"]
        return None

    def get_claim(self, cid: str, hub: Hub) -> dict:
        out = self._mine(cid, hub)
        return self.claim_json(out.claim, out)

    def wait(self, cid: str, query: dict, hub: Hub) -> dict:
        """Long-poll: back on ``granted``, ``postponed``, ``extended``,
        ``ended`` or the timeout. The caller passes ``known_start`` (the
        ``starts_at`` it last saw) so a move later between two polls is
        reported, not lost. A wait renews the claim's lease: the hub is
        evidently alive."""
        try:
            timeout = float(_q(query, "timeout") or self.max_wait_s)
        except ValueError:
            timeout = self.max_wait_s
        timeout = max(0.0, min(self.max_wait_s, timeout))
        out = self._mine(cid, hub)
        self.store.renew(claim_ids=[cid], session_prefix=hub.session_prefix)
        known = parse_iso(_q(query, "known_start") or "")
        if out.granted:
            return {"event": "granted", "claim": self.claim_json(out.claim)}
        start = out.starts_at
        if known is not None and start is not None and start > known + 1.0:
            return {"event": "postponed", "was": iso_ts(known),
                    "detail": self.store.last_event(cid, "postponed"),
                    "claim": self.claim_json(out.claim, out)}
        seen: dict = {}

        def extended(o, was):
            seen["event"], seen["was"] = "extended", was
            return True

        def postponed(o, was, detail):
            seen["event"], seen["was"] = "postponed", iso_ts(was)
            seen["detail"] = detail
            return True

        res = self.store.wait(cid, timeout_s=timeout, renew_every_s=1e9,
                              on_extended=extended, on_postponed=postponed)
        if res is None:
            return {"event": "ended", "why": self._why_gone(cid),
                    "claim": None}
        if res.granted:
            return {"event": "granted", "claim": self.claim_json(res.claim)}
        return {"event": seen.get("event", "timeout"),
                **{k: v for k, v in seen.items() if k != "event"},
                "claim": self.claim_json(res.claim, res)}

    def renew(self, cid: str, body: dict, hub: Hub) -> dict:
        self._mine(cid, hub)
        self.store.renew(claim_ids=[cid], session_prefix=hub.session_prefix)
        ttl = self._ttl(body, required=False)
        try:
            by = int(body.get("by_s") or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "bad_request", "by_s must be seconds")
        extended = capped = None
        if ttl > 0 or by > 0:
            done, refused = self.store.extend(
                [cid], ttl_s=ttl, by_s=by, session_prefix=hub.session_prefix,
                jump="jump" in hub.scopes and bool(body.get("jump")))
            extended = bool(done)
            for c, _ in done:
                capped = c.extra.get("extend_capped")
            for c in refused:
                capped = c.extra.get("extend_capped") or capped
        out = self._mine(cid, hub)
        d = self.claim_json(out.claim, out)
        if extended is not None:
            d["extended"], d["extend_capped"] = extended, capped
        return d

    def release(self, cid: str, reason: str, hub: Hub) -> dict:
        reason = reason or "done"
        if reason not in RELEASE_REASONS:
            raise ApiError(400, "bad_request",
                           f"reason: one of {', '.join(RELEASE_REASONS)}")
        self._mine(cid, hub)
        done, _ = self.store.release([cid], session_prefix=hub.session_prefix,
                                     by=reason)
        return {"released": [c.id for c in done], "reason": reason}

    def release_hub(self, query: dict, hub: Hub) -> dict:
        prefix = _q(query, "session_prefix") or hub.session_prefix
        if prefix != hub.session_prefix:
            raise ApiError(403, "forbidden",
                           f"a hub releases only its own claims "
                           f"({hub.session_prefix})")
        reason = _q(query, "reason") or "shutdown"
        if reason not in RELEASE_REASONS:
            raise ApiError(400, "bad_request",
                           f"reason: one of {', '.join(RELEASE_REASONS)}")
        done, _ = self.store.release(session_prefix=prefix, by=reason)
        return {"released": [c.id for c in done], "reason": reason}


def _q(query: dict, key: str) -> str:
    v = query.get(key)
    if isinstance(v, list):
        return v[0] if v else ""
    return v or ""


class _Handler(BaseHTTPRequestHandler):
    server_version = "claude-hooks-api"
    protocol_version = "HTTP/1.1"
    api: Api

    def log_message(self, fmt, *args):
        log.debug("netapi %s: " + fmt, self.client_address[0], *args)

    def _serve(self, method: str) -> None:
        url = urlparse(self.path)
        body: dict = {}
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            return self._send(413, {"error": {"code": "too_large",
                                              "message": "body too large"}})
        if n:
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": {
                    "code": "bad_json", "message": "body is not JSON"}})
            if not isinstance(body, dict):
                return self._send(400, {"error": {
                    "code": "bad_json", "message": "body must be an object"}})
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        status, out, headers = self.api.handle(
            method, url.path, parse_qs(url.query), body, token,
            self.client_address[0])
        self._send(status, out, headers)

    def _send(self, status: int, out: dict, headers: Optional[dict] = None):
        data = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def do_DELETE(self):
        self._serve("DELETE")


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self, addr, api: Api, *, tls: bool = True):
        handler = type("Handler", (_Handler,), {"api": api})
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)
        self._tls = certs.server_context(api.cert_dir) if tls else None

    def finish_request(self, request, client_address):
        # The handshake runs here, in the request's own thread: wrapping
        # the listening socket would do it in accept(), where one stalled
        # client holds up every other.
        if self._tls is not None:
            request.settimeout(30)
            try:
                request = self._tls.wrap_socket(request, server_side=True)
            except (OSError, ValueError) as e:
                log.debug("netapi: TLS handshake from %s failed: %s",
                          client_address[0], e)
                try:
                    request.close()
                except OSError:
                    pass
                return
            request.settimeout(self.api_timeout)
        super().finish_request(request, client_address)

    #: A request idle this long is dropped (a long-poll is ≤ 60 s).
    api_timeout = MAX_WAIT_S + 30

    def serve_in_thread(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, daemon=True,
                             name="claude-hooks-api")
        t.start()
        return t
