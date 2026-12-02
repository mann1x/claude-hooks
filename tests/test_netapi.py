"""claude-hooks-api: pairing, the certificate, and the resources routes over
real HTTPS (ch-34, docs/PLAN-resource-api.md)."""
from __future__ import annotations

import builtins
import json
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request

import pytest

from claude_hooks.netapi import certs
from claude_hooks.netapi.pairing import (
    FAILURES_PER_WINDOW, Pairing, PairingError, derive, pair_proof,
    server_proof)
from claude_hooks.netapi.server import Api, ApiServer
from claude_hooks.resources.store import Owner, ResourceStore
from claude_hooks.resources.model import parse_item

PASSWORD = "test-only-" + secrets.token_hex(4)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ─── pairing (no network) ───────────────────────────────────────────────

def hub_side(p: Pairing, password: str, cert_sha: str, hub_id="h1",
             addr="10.0.0.5"):
    hello = p.hello()
    k = derive(password, bytes.fromhex(hello["salt"]))
    cn = secrets.token_hex(16)
    proof = pair_proof(k, hello["server_nonce"], cn, cert_sha, hub_id)
    token, hub, sp = p.pair(hub_id=hub_id, hub_name="pandorum-hub",
                            hub_host="pandorum",
                            server_nonce=hello["server_nonce"],
                            client_nonce=cn, proof=proof,
                            cert_sha256=cert_sha, addr=addr)
    assert sp == server_proof(k, cn, hello["server_nonce"], cert_sha,
                              hub.token_id)
    return token, hub


class TestPairing:
    def mk(self, tmp_path, clock=None):
        p = Pairing(tmp_path / "pairing.json", clock=clock or time.time)
        p.set_password(PASSWORD)
        return p

    def test_the_right_password_pairs_and_the_token_authenticates(self, tmp_path):
        p = self.mk(tmp_path)
        token, hub = hub_side(p, PASSWORD, "aa" * 32)
        assert token.startswith("chk_")
        assert p.authenticate(token).hub_id == "h1"
        assert hub.scopes == ["resources", "mail"]
        assert hub.session_prefix == "hub:h1:"
        assert p.authenticate(token[:-1] + "x") is None
        assert p.authenticate("nonsense") is None

    def test_the_password_and_the_token_are_never_stored(self, tmp_path):
        p = self.mk(tmp_path)
        token, _ = hub_side(p, PASSWORD, "aa" * 32)
        text = (tmp_path / "pairing.json").read_text()
        assert PASSWORD not in text and token not in text
        assert (tmp_path / "pairing.json").stat().st_mode & 0o077 == 0

    def test_a_wrong_password_is_refused(self, tmp_path):
        p = self.mk(tmp_path)
        with pytest.raises(PairingError) as e:
            hub_side(p, PASSWORD + "x", "aa" * 32)
        assert e.value.code == "bad_proof"

    def test_a_proof_made_over_another_certificate_is_refused(self, tmp_path):
        # The hub was shown a man in the middle's certificate.
        p = self.mk(tmp_path)
        hello = p.hello()
        k = derive(PASSWORD, bytes.fromhex(hello["salt"]))
        proof = pair_proof(k, hello["server_nonce"], "cn", "bb" * 32, "h1")
        with pytest.raises(PairingError, match="certificate"):
            p.pair(hub_id="h1", hub_name="", hub_host="",
                   server_nonce=hello["server_nonce"], client_nonce="cn",
                   proof=proof, cert_sha256="aa" * 32)

    def test_a_nonce_is_good_once_and_expires(self, tmp_path):
        clock = Clock()
        p = self.mk(tmp_path, clock)
        hello = p.hello()
        k = derive(PASSWORD, bytes.fromhex(hello["salt"]))
        args = dict(hub_id="h1", hub_name="", hub_host="",
                    server_nonce=hello["server_nonce"], client_nonce="cn",
                    proof=pair_proof(k, hello["server_nonce"], "cn",
                                     "aa" * 32, "h1"), cert_sha256="aa" * 32)
        p.pair(**args)
        with pytest.raises(PairingError) as e:
            p.pair(**args)
        assert e.value.code == "nonce_expired"
        late = p.hello()
        clock.t += 121
        with pytest.raises(PairingError) as e:
            p.pair(**{**args, "server_nonce": late["server_nonce"]})
        assert e.value.code == "nonce_expired"

    def test_guessing_is_rate_limited_per_address(self, tmp_path):
        p = self.mk(tmp_path)
        for _ in range(FAILURES_PER_WINDOW):
            with pytest.raises(PairingError):
                hub_side(p, "guess-" + secrets.token_hex(2), "aa" * 32)
        with pytest.raises(PairingError) as e:
            hub_side(p, PASSWORD, "aa" * 32)
        assert e.value.status == 429 and e.value.retry_after >= 1
        hub_side(p, PASSWORD, "aa" * 32, addr="10.0.0.6")   # another address

    def test_revoke_grant_and_off_take_effect_through_the_file(self, tmp_path):
        p = self.mk(tmp_path)
        token, _ = hub_side(p, PASSWORD, "aa" * 32)
        other = Pairing(tmp_path / "pairing.json")     # the CLI's process
        assert other.grant("pandorum-hub", "jump").scopes == [
            "jump", "mail", "resources"]
        assert "jump" in p.authenticate(token).scopes
        other.set_open(False)
        with pytest.raises(PairingError) as e:
            p.hello()
        assert e.value.code == "pairing_off"
        assert p.authenticate(token) is not None       # tokens stay
        other.revoke("h1")
        assert p.authenticate(token) is None

    def test_re_pairing_replaces_the_token_and_keeps_scopes(self, tmp_path):
        p = self.mk(tmp_path)
        old, _ = hub_side(p, PASSWORD, "aa" * 32)
        p.grant("h1", "jump")
        new, hub = hub_side(p, PASSWORD, "aa" * 32)
        assert p.authenticate(old) is None and p.authenticate(new)
        assert "jump" in hub.scopes

    def test_a_short_password_is_refused(self, tmp_path):
        with pytest.raises(PairingError):
            Pairing(tmp_path / "p.json").set_password("12345")


# ─── the certificate ────────────────────────────────────────────────────

class TestCerts:
    def test_names_cover_localhost_and_loopback(self):
        dns, ips = certs.local_names(["agents.lan"])
        assert "localhost" in dns and "agents.lan" in dns
        assert "127.0.0.1" in ips

    @pytest.mark.parametrize("backend", ["cryptography", "openssl"])
    def test_both_makers_give_a_pinnable_certificate(self, tmp_path,
                                                     monkeypatch, backend):
        if backend == "openssl":
            real = builtins.__import__

            def no_crypto(name, *a, **kw):
                if name == "cryptography" or name.startswith("cryptography."):
                    raise ImportError(name)
                return real(name, *a, **kw)
            monkeypatch.setattr(builtins, "__import__", no_crypto)
            if not __import__("shutil").which("openssl"):
                pytest.skip("no openssl")
        else:
            pytest.importorskip("cryptography")
        pem = certs.make(tmp_path)
        assert certs.ensure(tmp_path) == pem            # kept, not remade
        assert len(certs.fingerprint(pem)) == 64
        key = certs.cert_paths(tmp_path)[1]
        assert key.stat().st_mode & 0o077 == 0
        certs.server_context(tmp_path)                  # loads


# ─── over HTTPS ─────────────────────────────────────────────────────────

class Hub:
    """The hub's side, as Cerebriline will do it: pin the PEM it was shown
    as the only CA, prove the password over its fingerprint."""

    def __init__(self, base: str):
        self.base, self.token, self.pem = base, "", None

    def call(self, method, path, body=None, token=None, pem=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     method=method)
        req.add_header("Content-Type", "application/json")
        tok = self.token if token is None else token
        if tok:
            req.add_header("Authorization", f"Bearer {tok}")
        pin = pem or self.pem
        ctx = certs.client_context(pin) if pin else None
        if ctx is None:
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
                return r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), dict(e.headers)

    def pair(self, password, hub_id="h1"):
        # Unpinned only for hello: what it returns is checked by the proof.
        _, hello, _ = self.call("GET", "/v1/pair/hello", token="")
        pem = hello["cert_pem"]
        k = derive(password, bytes.fromhex(hello["salt"]))
        cn = secrets.token_hex(16)
        fp = certs.fingerprint(pem)
        status, out, _ = self.call("POST", "/v1/pair", {
            "hub_id": hub_id, "hub_name": "pandorum-hub",
            "hub_host": "pandorum", "server_nonce": hello["server_nonce"],
            "client_nonce": cn,
            "proof": pair_proof(k, hello["server_nonce"], cn, fp, hub_id)},
            token="", pem=pem)
        if status == 200:
            assert out["server_proof"] == server_proof(
                k, cn, hello["server_nonce"], fp, out["token_id"])
            self.token, self.pem = out["token"], pem
        return status, out


@pytest.fixture
def served(tmp_path):
    certs.make(tmp_path)
    store = ResourceStore("sqlite", str(tmp_path / "res.db"), host="solidpc",
                          alive=lambda pid, st: True)
    pairing = Pairing(tmp_path / "pairing.json")
    pairing.set_password(PASSWORD)
    api = Api(store, pairing, cert_dir=tmp_path, max_wait_s=5)
    srv = ApiServer(("127.0.0.1", 0), api)
    srv.serve_in_thread()
    base = f"https://localhost:{srv.server_address[1]}"
    yield api, base, store
    srv.shutdown()
    srv.server_close()
    store.close()


def paired(base) -> Hub:
    h = Hub(base)
    status, out = h.pair(PASSWORD)
    assert status == 200, out
    return h


def body(run="r1", items=("solidpc/gpu0:exclusive",), ttl=600, perf=False,
         **kw):
    return {"items": list(items), "ttl_s": ttl, "perf": perf,
            "agent": {"name": "bench", "run_id": run, "host": "pandorum"},
            **kw}


class TestOverHttps:
    def test_health_needs_no_token_and_names_the_manager(self, served):
        api, base, _ = served
        status, out, _ = Hub(base).call("GET", "/v1/health")
        assert status == 200 and out["manager_id"] == api.manager_id
        assert out["api_version"] == 1 and "forecast" in out["features"]
        assert out["now"].endswith("Z")

    def test_pinned_to_another_certificate_the_hub_refuses_the_server(
            self, served, tmp_path):
        _, base, _ = served
        other = certs.make(tmp_path / "mitm")
        with pytest.raises(urllib.error.URLError):
            Hub(base).call("GET", "/v1/health", pem=other)

    def test_pairing_then_every_route_needs_the_token(self, served):
        _, base, _ = served
        h = paired(base)
        assert h.call("GET", "/v1/resources", token="")[0] == 401
        assert h.call("GET", "/v1/resources", token="chk_x_y")[0] == 401
        status, out, _ = h.call("GET", "/v1/resources")
        assert status == 200 and out["holders"] == [] and out["queue"] == []

    def test_a_wrong_password_is_403_and_guessing_429(self, served):
        _, base, _ = served
        h = Hub(base)
        for _ in range(FAILURES_PER_WINDOW):
            assert h.pair("wrong-" + secrets.token_hex(2))[0] == 403
        status, out = h.pair(PASSWORD)
        assert status == 429 and out["error"]["code"] == "rate_limited"

    def test_forecast_claim_wait_release(self, served):
        api, base, store = served
        h = paired(base)
        session = store.request([parse_item("solidpc/gpu0")],
                                Owner(session_id="S", alias="omni",
                                      host="solidpc"), ttl_s=3600,
                                reason="kfac")
        status, f, _ = h.call("POST", "/v1/resources/forecast",
                              {"items": ["solidpc/gpu0:exclusive"],
                               "ttl_s": 600})
        assert status == 200 and not f["grantable"] and f["bounded"]
        assert 3590 <= f["expected_wait_s"] <= 3600
        assert f["items"][0]["blocked_by"][0]["reason"] == "kfac"
        # queue: false books nothing and says why
        status, out, _ = h.call("POST", "/v1/resources/claims",
                                body(queue=False))
        assert status == 409 and out["error"]["code"] == "busy"
        assert out["forecast"]["grantable"] is False
        assert len(store.status()[0]) == 1
        # queue: true books; a retry returns the same claim
        status, c, _ = h.call("POST", "/v1/resources/claims", body())
        assert status == 201 and c["state"] == "waiting"
        assert c["agent"] == "pandorum-hub/bench" and c["position"] == 1
        status, again, _ = h.call("POST", "/v1/resources/claims", body())
        assert status == 200 and again["claim_id"] == c["claim_id"]
        assert again["reused"]
        # a long-poll returns when the holder releases
        threading.Timer(0.5, lambda: store.release(
            [session.claim.id], session_id="S")).start()
        status, w, _ = h.call(
            "GET", f"/v1/resources/claims/{c['claim_id']}/wait?timeout=5")
        assert status == 200 and w["event"] == "granted"
        assert w["claim"]["ends_at"]
        status, r, _ = h.call(
            "DELETE", f"/v1/resources/claims/{c['claim_id']}?reason=done")
        assert status == 200 and r["released"] == [c["claim_id"]]
        assert store.events(1)[0]["detail"] == "done"
        status, gone, _ = h.call(
            "GET", f"/v1/resources/claims/{c['claim_id']}")
        assert status == 404 and gone["why"] == "released"

    def test_a_wait_times_out_and_reports_a_postponement_it_missed(
            self, served):
        _, base, store = served
        h = paired(base)
        store.request([parse_item("solidpc/gpu0")],
                      Owner(session_id="S", alias="omni", host="solidpc"),
                      ttl_s=3600)
        _, c, _ = h.call("POST", "/v1/resources/claims", body())
        status, w, _ = h.call(
            "GET", f"/v1/resources/claims/{c['claim_id']}/wait?timeout=0.5")
        assert w["event"] == "timeout" and w["claim"]["state"] == "waiting"
        # The holder is extended between two polls: the next poll says so.
        store.extend(session_id="S", ttl_s=7200)
        status, w, _ = h.call(
            "GET", f"/v1/resources/claims/{c['claim_id']}/wait?timeout=1"
            f"&known_start={c['starts_at']}")
        assert w["event"] == "postponed" and w["was"] == c["starts_at"]
        assert w["claim"]["starts_at"] > c["starts_at"]

    def test_renew_keeps_an_agents_lease_and_extends(self, served):
        _, base, store = served
        h = paired(base)
        _, c, _ = h.call("POST", "/v1/resources/claims", body(lease_s=60))
        assert c["state"] == "granted" and c["lease_expires_at"]
        status, r, _ = h.call(
            "POST", f"/v1/resources/claims/{c['claim_id']}/renew",
            {"ttl_s": 3600})
        assert status == 200 and r["extended"] and r["ends_at"] > c["ends_at"]

    def test_perf_and_ttl_are_required(self, served):
        _, base, _ = served
        h = paired(base)
        b = body()
        del b["perf"]
        assert h.call("POST", "/v1/resources/claims", b)[0] == 400
        assert h.call("POST", "/v1/resources/claims", body(ttl=0))[0] == 400

    def test_perf_check_sees_others_measurements_not_its_own(self, served):
        _, base, store = served
        h = paired(base)
        _, out, _ = h.call("GET", "/v1/resources/perf-check?host=solidpc")
        assert out["measuring"] is False
        store.request([parse_item("solidpc/gpu0")],
                      Owner(session_id="S", alias="bench", host="solidpc"),
                      ttl_s=600, perf=True, reason="kld")
        _, out, _ = h.call("GET", "/v1/resources/perf-check?host=solidpc")
        assert out["measuring"] and out["holder"]["reason"] == "kld"
        h.call("POST", "/v1/resources/claims",
               body(items=["bs2/gpu1:exclusive"], perf=True))
        _, out, _ = h.call("GET", "/v1/resources/perf-check?host=bs2")
        assert out["measuring"] is False

    def test_jump_needs_the_operators_grant(self, served):
        api, base, _ = served
        h = paired(base)
        status, out, _ = h.call("POST", "/v1/resources/claims",
                                body(jump=True))
        assert status == 403 and "grant" in out["error"]["message"]
        api.pairing.grant("h1", "jump")
        assert h.call("POST", "/v1/resources/claims",
                      body(jump=True))[0] == 201

    def test_a_hub_touches_only_its_own_claims(self, served):
        _, base, _ = served
        a = paired(base)
        b = Hub(base)
        assert b.pair(PASSWORD, hub_id="h2")[0] == 200
        _, c, _ = a.call("POST", "/v1/resources/claims", body())
        cid = c["claim_id"]
        assert b.call("GET", f"/v1/resources/claims/{cid}")[0] == 403
        assert b.call("DELETE", f"/v1/resources/claims/{cid}")[0] == 403
        assert b.call("DELETE", "/v1/resources/claims?session_prefix=hub:h1:"
                      )[0] == 403
        assert b.call("POST", "/v1/resources/claims",
                      body(idempotency_key="hub:h1:r1"))[0] == 400
        status, out, _ = a.call(
            "DELETE", "/v1/resources/claims?reason=shutdown")
        assert status == 200 and out["released"] == [cid]

    def test_scopes_are_enforced(self, served):
        api, base, _ = served
        h = paired(base)
        api.pairing.grant("h1", "resources", on=False)
        status, out, _ = h.call("GET", "/v1/resources")
        assert status == 403 and out["error"]["code"] == "forbidden"

    def test_errors_have_one_shape(self, served):
        _, base, _ = served
        h = paired(base)
        for method, path, b in (("GET", "/v1/nowhere", None),
                                ("POST", "/v1/resources/forecast", {}),
                                ("GET", "/v1/resources/claims/zzz", None)):
            status, out, _ = h.call(method, path, b)
            assert status >= 400 and set(out["error"]) == {"code", "message"}
            assert out["now"]
