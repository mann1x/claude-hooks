"""The server's self-signed certificate.

Made once at first start and kept beside the pairing file. A hub pins it
as its **only CA** (``tls: {ca: cert_pem}``), so it must pass ordinary
host-name checking: the SANs name the short host name, the FQDN,
``localhost`` and every address the host answers on, plus any extra names
in ``netapi.san``. Valid ten years; ``claude-hooks-api cert rotate`` makes
a new one (hubs then take it through ``/v1/pair/rotate``).

``cryptography`` when importable (extra ``netapi``), else the ``openssl``
command; neither present is an error that says so.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Optional

VALID_DAYS = 3650


def local_names(extra: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """``(dns_names, ip_addresses)`` this host answers to."""
    dns, ips = [], []

    def add(n: str) -> None:
        n = (n or "").strip()
        if not n:
            return
        try:
            ip = str(ipaddress.ip_address(n))
        except ValueError:
            if n.lower() not in (d.lower() for d in dns):
                dns.append(n)
            return
        if ip not in ips:
            ips.append(ip)

    host = socket.gethostname()
    for n in (host, host.split(".")[0], socket.getfqdn(), "localhost",
              "127.0.0.1", "::1", *extra):
        add(n)
    for name in {host, socket.getfqdn()}:
        try:
            for info in socket.getaddrinfo(name, None):
                add(info[4][0])
        except OSError:
            pass
    # The address the host reaches the LAN from (no packet is sent).
    for target in (("192.0.2.1", 9), ("2001:db8::1", 9)):
        fam = socket.AF_INET6 if ":" in target[0] else socket.AF_INET
        try:
            with socket.socket(fam, socket.SOCK_DGRAM) as s:
                s.connect(target)
                add(s.getsockname()[0])
        except OSError:
            pass
    return dns, ips


def cert_paths(directory: Path) -> tuple[Path, Path]:
    return directory / "server.crt", directory / "server.key"


def fingerprint(pem: str) -> str:
    """SHA-256 of the certificate's DER, hex — what the pairing proof
    binds. The hub computes it itself from the PEM it was shown."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def ensure(directory: Path, extra_names: Iterable[str] = ()) -> str:
    """The certificate PEM, made first if missing."""
    crt, key = cert_paths(directory)
    if crt.is_file() and key.is_file():
        return crt.read_text(encoding="ascii")
    return make(directory, extra_names)


def make(directory: Path, extra_names: Iterable[str] = ()) -> str:
    """Make (or replace) the certificate and key; returns the PEM."""
    directory.mkdir(parents=True, exist_ok=True)
    dns, ips = local_names(extra_names)
    crt, key = cert_paths(directory)
    try:
        import cryptography  # noqa: F401
    except ImportError:
        pem, key_pem = _with_openssl(dns, ips)
    else:
        pem, key_pem = _with_cryptography(dns, ips)
    _write_private(key, key_pem)
    _write_private(crt, pem)
    return pem


def _write_private(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _with_cryptography(dns: list[str], ips: list[str]) -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                         dns[0] if dns else "claude-hooks")])
    now = _dt.datetime.now(_dt.timezone.utc)
    sans = ([x509.DNSName(d) for d in dns]
            + [x509.IPAddress(ipaddress.ip_address(i)) for i in ips])
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(k.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(minutes=5))
            .not_valid_after(now + _dt.timedelta(days=VALID_DAYS))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                           critical=True)
            .sign(k, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
            k.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode("ascii"))


def _with_openssl(dns: list[str], ips: list[str]) -> tuple[str, str]:
    exe = shutil.which("openssl")
    if not exe:
        raise RuntimeError("making the server certificate needs the "
                           "'cryptography' package (pip install "
                           "'claude-hooks[netapi]') or the openssl command")
    san = ",".join([f"DNS:{d}" for d in dns] + [f"IP:{i}" for i in ips])
    # A config of our own: the host's openssl.cnf adds its own extensions
    # (v3_ca's basicConstraints), and a second basicConstraints from
    # -addext makes a certificate OpenSSL 3 refuses to load.
    conf = ("[req]\ndistinguished_name = dn\nx509_extensions = ext\n"
            "prompt = no\n[dn]\nCN = " + (dns[0] if dns else "claude-hooks")
            + "\n[ext]\nbasicConstraints = critical,CA:TRUE,pathlen:0\n"
            "subjectAltName = " + san + "\n")
    with tempfile.TemporaryDirectory() as td:
        crt, key = Path(td) / "c.pem", Path(td) / "k.pem"
        cfg = Path(td) / "req.cnf"
        cfg.write_text(conf, encoding="ascii")
        subprocess.run(
            [exe, "req", "-x509", "-config", str(cfg), "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-keyout", str(key), "-out", str(crt), "-days",
             str(VALID_DAYS)],
            check=True, capture_output=True, timeout=60)
        return crt.read_text(encoding="ascii"), key.read_text(encoding="ascii")


def server_context(directory: Path) -> ssl.SSLContext:
    crt, key = cert_paths(directory)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(crt), str(key))
    return ctx


def client_context(pem: str) -> ssl.SSLContext:
    """A client that trusts ``pem`` and nothing else (how a hub pins)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=pem)
    return ctx


def expires(pem: str) -> Optional[str]:
    try:
        from cryptography import x509
    except ImportError:
        return None
    c = x509.load_pem_x509_certificate(pem.encode("ascii"))
    end = getattr(c, "not_valid_after_utc", None) or c.not_valid_after
    return end.isoformat()
