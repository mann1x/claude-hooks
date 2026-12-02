"""Pairing a hub with a shared password, and the tokens it gets.

The owner sets a password once (``claude-hooks-api pairing set``); a hub
that knows it pairs without anyone at either end. Neither side sends the
password: both prove they know ``k = scrypt(password, salt)`` with an HMAC
over two fresh nonces and the server certificate's SHA-256, so a man in
the middle can neither learn it nor put his own certificate in front of
the hub (docs/PLAN-resource-api.md §2):

    hello:  server → {salt, server_nonce, cert_pem}
    pair:   hub    → proof        = HMAC(k, "pair|" sn cn cert hub_id)
    reply:  server → token, proof = HMAC(k, "ok|"   cn sn cert token_id)

The state file holds ``k`` itself (the server needs it to check a proof),
so it is as secret as the password: 0600, never logged, never in a config.
A token is stored as its SHA-256 only. Wrong proofs are rate-limited per
address, since a PIN is short enough to guess online.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from claude_hooks._atomic import write_text_atomic

#: scrypt cost: ~50 ms and 16 MiB per derivation, once per pairing.
SCRYPT_N, SCRYPT_R, SCRYPT_P, KEY_LEN = 2 ** 14, 8, 1, 32
NONCE_TTL_S = 120.0
SCOPES = ("resources", "mail", "jump")
DEFAULT_SCOPES = ("resources", "mail")
#: Wrong proofs allowed per address per window before 429.
FAILURES_PER_WINDOW, FAILURE_WINDOW_S = 5, 60.0
MIN_PASSWORD_LEN = 6
ENV_DIR = "CLAUDE_HOOKS_API_DIR"


class PairingError(Exception):
    """A pairing refused; ``code`` is the API's error code."""

    def __init__(self, code: str, message: str, status: int = 403,
                 retry_after: Optional[int] = None):
        super().__init__(message)
        self.code, self.status, self.retry_after = code, status, retry_after


def state_dir() -> Path:
    env = os.environ.get(ENV_DIR, "").strip()
    return Path(env) if env else Path.home() / ".claude" / "claude-hooks-api"


def derive(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N,
                          r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_LEN,
                          maxmem=64 * 1024 * 1024)


def pair_proof(k: bytes, server_nonce: str, client_nonce: str,
               cert_sha256: str, hub_id: str) -> str:
    msg = "|".join(("pair", server_nonce, client_nonce, cert_sha256, hub_id))
    return hmac.new(k, msg.encode(), hashlib.sha256).hexdigest()


def server_proof(k: bytes, client_nonce: str, server_nonce: str,
                 cert_sha256: str, token_id: str) -> str:
    msg = "|".join(("ok", client_nonce, server_nonce, cert_sha256, token_id))
    return hmac.new(k, msg.encode(), hashlib.sha256).hexdigest()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Hub:
    hub_id: str
    name: str = ""
    host: str = ""
    token_id: str = ""
    token_sha256: str = ""
    scopes: list = field(default_factory=lambda: list(DEFAULT_SCOPES))
    paired_at: float = 0.0
    last_used: float = 0.0
    last_addr: str = ""

    @property
    def session_prefix(self) -> str:
        """Every claim this hub's agents make is ``hub:<hub_id>:<run>``."""
        return f"hub:{self.hub_id}:"


class Pairing:
    """The pairing state (``<state_dir>/pairing.json``) and the live
    nonces and rate limits. Thread-safe; the file is re-read when it
    changed on disk, so ``claude-hooks-api pairing revoke`` takes effect
    in a running server without a restart."""

    def __init__(self, path: Optional[Path] = None, *, clock=time.time):
        self.path = Path(path) if path else state_dir() / "pairing.json"
        self._clock = clock
        self._lock = threading.Lock()
        self._nonces: dict[str, float] = {}
        self._failures: dict[str, list[float]] = {}
        self._data: dict = {}
        self._mtime: Optional[tuple] = None
        self._load()

    # ─── state file ──────────────────────────────────────────────────

    @staticmethod
    def _stamp(st) -> tuple:
        # Every write is an atomic replace, so a new inode marks it even
        # when the coarse clock gives two writes the same mtime (a revoke
        # from the CLI right after the server's own write was missed).
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _load(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self._data, self._mtime = {}, None
            return
        if self._stamp(st) == self._mtime:
            return
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._data = {}
        self._mtime = self._stamp(st)

    def _save(self) -> None:
        write_text_atomic(self.path, json.dumps(self._data, indent=1))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._mtime = self._stamp(self.path.stat())

    def _hubs(self) -> dict:
        return self._data.setdefault("hubs", {})

    @property
    def configured(self) -> bool:
        with self._lock:
            self._load()
            return bool(self._data.get("key"))

    @property
    def open(self) -> bool:
        """Accepting new pairings (a password set and not switched off)."""
        with self._lock:
            self._load()
            return bool(self._data.get("key")) and self._data.get(
                "enabled", True)

    def set_password(self, password: str) -> None:
        if len(password) < MIN_PASSWORD_LEN:
            raise PairingError("weak_password",
                               f"use at least {MIN_PASSWORD_LEN} characters",
                               status=400)
        salt = secrets.token_bytes(16)
        with self._lock:
            self._load()
            self._data["salt"] = salt.hex()
            self._data["key"] = derive(password, salt).hex()
            self._data["enabled"] = True
            self._data["set_at"] = self._clock()
            self._save()

    def set_open(self, open_: bool) -> None:
        with self._lock:
            self._load()
            self._data["enabled"] = bool(open_)
            self._save()

    def hubs(self) -> list[Hub]:
        with self._lock:
            self._load()
            return [Hub(**h) for h in self._hubs().values()]

    def revoke(self, name_or_id: str) -> Optional[Hub]:
        with self._lock:
            self._load()
            hub = self._find(name_or_id)
            if hub is None:
                return None
            del self._hubs()[hub.hub_id]
            self._save()
            return hub

    def grant(self, name_or_id: str, scope: str, on: bool = True
              ) -> Optional[Hub]:
        if scope not in SCOPES:
            raise PairingError("bad_scope", f"scopes: {', '.join(SCOPES)}",
                               status=400)
        with self._lock:
            self._load()
            hub = self._find(name_or_id)
            if hub is None:
                return None
            scopes = [s for s in hub.scopes if s != scope]
            if on:
                scopes.append(scope)
            hub.scopes = sorted(scopes)
            self._hubs()[hub.hub_id] = hub.__dict__
            self._save()
            return hub

    def _find(self, name_or_id: str) -> Optional[Hub]:
        hubs = self._hubs()
        if name_or_id in hubs:
            return Hub(**hubs[name_or_id])
        named = [h for h in hubs.values() if h.get("name") == name_or_id]
        return Hub(**named[0]) if len(named) == 1 else None

    # ─── the exchange ────────────────────────────────────────────────

    def hello(self) -> dict:
        """Step 1: the salt and a fresh single-use nonce."""
        with self._lock:
            self._load()
            if not self._data.get("key"):
                raise PairingError("pairing_not_set",
                                   "no pairing password is set on this "
                                   "server (claude-hooks-api pairing set)",
                                   status=409)
            if not self._data.get("enabled", True):
                raise PairingError("pairing_off",
                                   "pairing is switched off on this server",
                                   status=409)
            now = self._clock()
            self._nonces = {n: t for n, t in self._nonces.items()
                            if t > now}
            nonce = secrets.token_hex(16)
            self._nonces[nonce] = now + NONCE_TTL_S
            return {"salt": self._data["salt"], "server_nonce": nonce}

    def pair(self, *, hub_id: str, hub_name: str, hub_host: str,
             server_nonce: str, client_nonce: str, proof: str,
             cert_sha256: str, addr: str = "") -> tuple[str, Hub, str]:
        """Step 2: check the hub's proof; returns ``(token, hub,
        server_proof)``. Re-pairing a known ``hub_id`` replaces its token
        and keeps its scopes."""
        if not hub_id or len(hub_id) > 128 or not client_nonce:
            raise PairingError("bad_request", "hub_id and client_nonce are "
                               "required", status=400)
        with self._lock:
            self._load()
            self._limit(addr)
            if not self._data.get("key") or not self._data.get("enabled",
                                                                 True):
                raise PairingError("pairing_off", "pairing is not open on "
                                   "this server", status=409)
            expires = self._nonces.pop(server_nonce, None)
            if expires is None or expires < self._clock():
                raise PairingError("nonce_expired", "ask /v1/pair/hello "
                                   "again", status=400)
            k = bytes.fromhex(self._data["key"])
            want = pair_proof(k, server_nonce, client_nonce, cert_sha256,
                              hub_id)
            if not hmac.compare_digest(want, proof or ""):
                self._failed(addr)
                raise PairingError("bad_proof", "wrong password, or the "
                                   "certificate you were shown is not this "
                                   "server's")
            old = self._hubs().get(hub_id)
            token_id = secrets.token_hex(4)
            token = f"chk_{token_id}_{secrets.token_urlsafe(32)}"
            hub = Hub(hub_id=hub_id, name=hub_name[:80], host=hub_host[:80],
                      token_id=token_id, token_sha256=_sha(token),
                      scopes=(old or {}).get("scopes",
                                             list(DEFAULT_SCOPES)),
                      paired_at=self._clock(), last_addr=addr)
            self._hubs()[hub_id] = hub.__dict__
            self._save()
            return token, hub, server_proof(k, client_nonce, server_nonce,
                                            cert_sha256, token_id)

    def _limit(self, addr: str) -> None:
        now = self._clock()
        recent = [t for t in self._failures.get(addr, [])
                  if t > now - FAILURE_WINDOW_S]
        self._failures[addr] = recent
        if len(recent) >= FAILURES_PER_WINDOW:
            wait = int(recent[0] + FAILURE_WINDOW_S - now) + 1
            raise PairingError("rate_limited", "too many wrong proofs from "
                               "this address", status=429,
                               retry_after=max(1, wait))

    def _failed(self, addr: str) -> None:
        self._failures.setdefault(addr, []).append(self._clock())

    # ─── tokens ──────────────────────────────────────────────────────

    def authenticate(self, token: str, addr: str = "") -> Optional[Hub]:
        """The hub a bearer token belongs to, or None."""
        parts = (token or "").split("_", 2)
        if len(parts) != 3 or parts[0] != "chk":
            return None
        with self._lock:
            self._load()
            for raw in self._hubs().values():
                if raw.get("token_id") != parts[1]:
                    continue
                if not hmac.compare_digest(raw.get("token_sha256", ""),
                                           _sha(token)):
                    return None
                now = self._clock()
                # Last use is for `pairing show`; write it at most once a
                # minute so a busy hub does not rewrite the file per call.
                if now - raw.get("last_used", 0) > 60:
                    raw["last_used"], raw["last_addr"] = now, addr
                    try:
                        self._save()
                    except OSError:
                        pass
                return Hub(**raw)
        return None
