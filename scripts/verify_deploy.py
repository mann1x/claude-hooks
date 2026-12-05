#!/usr/bin/env python3
"""Post-deploy verification. Run on every host after a deploy.

Until now "verify" meant opening a session and eyeballing the log, which
catches a broken hook but not a *silently* wrong configuration. Every
check here answers a question that has actually gone wrong on a real
host, and each one is written to fail loudly rather than degrade into a
plausible-looking pass.

The store check exists because of a specific trap. The consultants
``[store]`` block is **not** in ``config/claude-hooks.json`` — reading it
from there returns ``None`` on every host, healthy or not. It lives in:

    user-global   ~/.claude/consultants-config.toml
    per-project   <cwd>/.claude-hooks/consultants.toml

Note the asymmetry: the user-global file is ``consultants-config.toml``
while the project one is plain ``consultants.toml``, so looking for the
project name in the user-global location finds nothing on a perfectly
configured machine. Both mistakes were made on 2026-07-30 and produced a
false "pandorum's store backend is unset" report.

Checks resolve config through the real loader and then *use* the backend,
because *configured* and *working* are different claims and only the
second one matters after a deploy.

Usage:
    scripts/verify_deploy.py              # every check
    scripts/verify_deploy.py --store      # store checks only
    scripts/verify_deploy.py --quiet      # only failures

Exit code: 0 if every check passed, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

PASS, FAIL, WARN = "PASS", "FAIL", "WARN"


class Results:
    def __init__(self, quiet: bool = False):
        self.rows: list[tuple[str, str, str]] = []
        self.quiet = quiet

    def add(self, status: str, name: str, detail: str = "") -> None:
        self.rows.append((status, name, detail))
        if self.quiet and status == PASS:
            return
        mark = {PASS: "ok", FAIL: "FAIL", WARN: "warn"}[status]
        print(f"  [{mark:>4}] {name}" + (f" — {detail}" if detail else ""))

    @property
    def failed(self) -> int:
        return sum(1 for s, _, _ in self.rows if s == FAIL)


# --------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------- #
def check_store(r: Results) -> None:
    print("consultants store")
    try:
        from consultants.config import (
            load_config,
            project_config_path,
            user_config_path,
        )
    except Exception as e:
        r.add(WARN, "store config", f"consultants package unavailable ({e})")
        return

    # Which file is actually in play. Reported explicitly because the
    # user-global / per-project filenames differ and guessing is how the
    # false alarm happened.
    try:
        user_p = user_config_path()
        proj_p = project_config_path(Path.cwd())
    except Exception as e:
        r.add(FAIL, "store config paths", str(e))
        return
    found = [str(p) for p in (user_p, proj_p) if p.exists()]
    if found:
        r.add(PASS, "store config file", " + ".join(found))
    else:
        r.add(WARN, "store config file",
              f"neither {user_p} nor {proj_p} exists — running on defaults")

    try:
        cfg = load_config()
    except Exception as e:
        r.add(FAIL, "store config load", f"{type(e).__name__}: {e}")
        return
    s = getattr(cfg, "store", None)
    if s is None:
        r.add(FAIL, "store block", "config has no [store] section")
        return

    if not getattr(s, "enabled", False):
        r.add(WARN, "store.enabled", "false — cross-session store is OFF")
        return
    backend = getattr(s, "backend", None)
    if not backend:
        r.add(FAIL, "store.backend", "enabled but no backend set")
        return
    r.add(PASS, "store.backend", str(backend))

    # Effort gate: a perfectly configured store still does nothing if the
    # host's default effort sits outside enable_at_efforts.
    efforts = tuple(getattr(s, "enable_at_efforts", ()) or ())
    effort = getattr(cfg, "effort", None)
    if efforts and effort is not None and effort not in efforts:
        r.add(WARN, "store effort gate",
              f"default effort {effort!r} not in {efforts} — store not wired")
    else:
        r.add(PASS, "store effort gate", f"effort={effort!r}")

    _check_store_backend(r, s, str(backend))


def _check_store_backend(r: Results, s, backend: str) -> None:
    """Actually reach the backend. Configured != working."""
    if backend == "memory":
        r.add(WARN, "store backend reachable",
              "in-memory backend — nothing persists across restarts")
        return

    if backend == "pgvector":
        dsn = getattr(s, "pgvector_dsn", None)
        table = getattr(s, "pgvector_table", None) or "consultants_store"
        if not dsn:
            r.add(FAIL, "store backend reachable", "pgvector_dsn not set")
            return
        try:
            import psycopg
        except ImportError:
            r.add(WARN, "store backend reachable", "psycopg not installed")
            return
        try:
            with psycopg.connect(dsn, connect_timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT to_regclass(%s)", (table,))
                    if cur.fetchone()[0] is None:
                        r.add(FAIL, "store backend reachable",
                              f"table {table} missing")
                        return
                    cur.execute(f"SELECT count(*) FROM {table}")
                    n = cur.fetchone()[0]
            host = dsn.split("@")[-1]
            r.add(PASS, "store backend reachable",
                  f"pgvector {host} table={table} rows={n}")
        except Exception as e:
            r.add(FAIL, "store backend reachable",
                  f"{type(e).__name__}: {str(e)[:120]}")
        return

    if backend == "sqlite_vec":
        raw = getattr(s, "sqlite_vec_path", None)
        if not raw:
            r.add(FAIL, "store backend reachable", "sqlite_vec_path not set")
            return
        p = Path(os.path.expanduser(str(raw)))
        if not p.exists():
            r.add(WARN, "store backend reachable",
                  f"{p} does not exist yet (created on first write)")
            return
        try:
            import sqlite3
            # `with sqlite3.connect(...)` commits the transaction but does
            # NOT close the connection. Leaving it open holds a handle on
            # the live store database, and on Windows that locks the file
            # outright. Close it explicitly.
            #
            # as_uri() rather than f"file:{p}" so the read-only URI is
            # well-formed on Windows, where a bare path carries a drive
            # colon and backslashes.
            uri = p.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            try:
                tables = [t[0] for t in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
            finally:
                conn.close()
            r.add(PASS, "store backend reachable",
                  f"sqlite_vec {p} ({len(tables)} tables)")
        except Exception as e:
            r.add(FAIL, "store backend reachable",
                  f"{type(e).__name__}: {str(e)[:120]}")
        return

    r.add(WARN, "store backend reachable", f"unknown backend {backend!r}")


# --------------------------------------------------------------------- #
# Memory providers
# --------------------------------------------------------------------- #
def check_providers(r: Results) -> None:
    print("memory providers")
    try:
        from claude_hooks.config import load_config as load_hooks_config
        from claude_hooks.dispatcher import build_providers
    except Exception as e:
        r.add(FAIL, "providers import", str(e))
        return
    try:
        cfg = load_hooks_config()
        providers = build_providers(cfg)
    except Exception as e:
        r.add(FAIL, "providers build", f"{type(e).__name__}: {e}")
        return
    if not providers:
        r.add(WARN, "providers enabled", "none enabled")
        return
    for p in providers:
        try:
            n = p.count()
        except Exception as e:
            r.add(FAIL, f"provider {p.name}", f"{type(e).__name__}: {e}")
            continue
        # A live provider reporting 0 is suspicious rather than fatal:
        # it is exactly what a dead connection used to look like.
        if n == 0:
            r.add(WARN, f"provider {p.name}",
                  "reports 0 memories — empty corpus or unreachable backend")
        else:
            r.add(PASS, f"provider {p.name}", f"{n} memories")


def check_lsp_daemons(r: Results) -> None:
    """No lsp_engine daemon may be older than the code on disk.

    Deploy stops them so they respawn on the new code, and this is the
    check that the claim is worth anything. The failure it guards
    against is silent by construction: a stale daemon answers every
    request, just from the code it imported at spawn — which is how a
    session restarted after two deploys still drew the staleness banner
    on 2026-09-17.

    A daemon that came up *after* the newest source file is fine, and
    the common case here is none running at all, since they are
    spawn-on-demand.
    """
    print("lsp engine")
    try:
        from claude_hooks.lsp_engine_manager import LspEngineManager
    except Exception as e:
        r.add(WARN, "lsp daemons", f"not importable ({type(e).__name__})")
        return

    try:
        listing = LspEngineManager().list()
    except Exception as e:
        r.add(WARN, "lsp daemons", f"could not be listed: {e}")
        return
    if not listing.get("available"):
        r.add(PASS, "lsp daemons", "supervision disabled")
        return

    live = [d for d in listing.get("daemons", []) if d.get("running")]
    newest = _newest_source_mtime()
    stale = []
    for d in live:
        started = _process_start(d.get("pid"))
        if started is not None and started < newest:
            stale.append(f"{d.get('project')} (pid {d.get('pid')})")
    if stale:
        r.add(FAIL, "lsp daemons",
              f"{len(stale)} serving code older than the tree: "
              + ", ".join(stale[:3])
              + " — run `claude-hooks-daemon-ctl lsp stop`")
    else:
        r.add(PASS, "lsp daemons",
              f"{len(live)} running, none older than the tree")

    wedged = [d for d in listing.get("daemons", []) if d.get("wedged")]
    if wedged:
        # Process up, socket down, lock still held — so nothing can
        # spawn a replacement and the whole repository is out. It is not
        # covered by the staleness loop above, which only looks at
        # daemons that are *running*, and a wedged one by definition is
        # not answering. This is the state that survived a deploy on
        # 2026-09-17 and left a session on stale code for half a day.
        r.add(FAIL, "lsp daemons",
              f"{len(wedged)} wedged (up, not serving, holding the lock): "
              + ", ".join(f"{d.get('project')} (pid {d.get('pid')})"
                          for d in wedged[:3])
              + " — run `claude-hooks-daemon-ctl lsp stop`")

    for d in listing.get("stateless", []):
        # Unreachable over IPC and invisible to every disk lookup, so
        # deploy cannot stop it. Say so rather than let a clean report
        # imply it is not there.
        r.add(WARN, "lsp daemon (stateless)",
              f"pid {d.get('pid')} {d.get('project')} — {d.get('reason')}")


def _process_start(pid) -> Optional[float]:
    """Process start time, or None where it cannot be read."""
    if not pid:
        return None
    try:
        from claude_hooks.lsp_engine.daemon import process_start_time
    except Exception:
        return None
    return process_start_time(pid)


def _newest_source_mtime() -> float:
    """The newest ``.py`` in the installed package.

    The same signal the staleness detector uses, and for the same
    reason: a fix can ship without touching ``pyproject.toml``, so a
    version comparison alone would stay silent through exactly the
    twelve-file change that motivated all of this.
    """
    import claude_hooks
    root = Path(claude_hooks.__file__).resolve().parent
    newest = 0.0
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    return newest


def check_embedder(r: Results) -> None:
    """Can this host actually turn text into a vector?

    ``check_providers`` counts rows, which proves the database is
    reachable and proves nothing about recall: every recall embeds the
    query first, and an embedder that cannot answer degrades recall to
    ``0 hits`` — the same output as an empty corpus, with no error. So
    this probes the embedder each provider really uses, rather than the
    one the local daemon happens to supervise. The distinction matters
    on a host that consumes another host's embedder over the LAN
    (``daemon_ensure=false``): nothing is managed here, and the thing
    that can break is somewhere else entirely.
    """
    print("embedder")
    try:
        from claude_hooks.config import load_config as load_hooks_config
        from claude_hooks.dispatcher import build_providers
        from claude_hooks.embedders import NullEmbedder
    except Exception as e:
        r.add(WARN, "embedder", f"import failed: {type(e).__name__}: {e}")
        return
    try:
        providers = build_providers(load_hooks_config())
    except Exception as e:
        r.add(WARN, "embedder", f"providers unavailable: {type(e).__name__}")
        return

    probed = False
    for p in providers:
        # Probe first: providers build their embedder lazily inside
        # ``_ensure_ready``, so inspecting the attribute beforehand
        # reports "no embedder" for every provider that has one.
        try:
            vec = p.embed_for_store("verify_deploy embedder probe")
        except Exception as e:
            probed = True
            r.add(FAIL, f"embedder {p.name}", f"{type(e).__name__}: {e}")
            continue
        emb = getattr(p, "_embedder", None)
        if emb is None or isinstance(emb, NullEmbedder):
            # Qdrant / Memory KG embed server-side — nothing local to
            # break, and nothing this probe can say about them.
            continue
        probed = True
        target = getattr(emb, "url", None) or type(emb).__name__
        if vec:
            r.add(PASS, f"embedder {p.name}", f"{len(vec)}-dim via {target}")
        else:
            # embed_for_store soft-fails to None so a store never dies
            # on it. Here that silence is the whole finding.
            r.add(FAIL, f"embedder {p.name}",
                  f"cannot embed via {target} — recall returns 0 hits, "
                  f"which is indistinguishable from an empty corpus")
    if not probed:
        r.add(PASS, "embedder", "no client-side embedder on this host")


def check_reranker(r: Results) -> None:
    """Does the reranker answer (ch-37)? A real ``/v1/rerank`` through
    the client callers use, which starts it through the daemon when it
    is served here. Off is a pass; on and silent fails, because every
    caller then keeps its unranked order with no error."""
    print("reranker")
    try:
        from claude_hooks import reranker
        from claude_hooks.config import load_config as load_hooks_config
        cfg = load_hooks_config()
    except Exception as e:
        r.add(WARN, "reranker", f"import failed: {type(e).__name__}: {e}")
        return
    rs = reranker.settings(cfg)
    if not rs["enabled"]:
        r.add(PASS, "reranker", "off")
        return
    probs = reranker.rerank(
        "restart the embedder",
        ["claude-hooks-daemon-ctl embedder reset restarts the embedder",
         "a recipe for pasta"], cfg, timeout=60.0)
    where = reranker.url_of(rs)
    if probs is None:
        r.add(FAIL, "reranker", f"no answer from {where}/v1/rerank — callers "
              "fall back to their unranked order")
    elif probs[0] <= probs[1]:
        r.add(FAIL, "reranker", f"{where} ranks the wrong passage first "
              f"({probs[0]:.2f} vs {probs[1]:.2f})")
    else:
        r.add(PASS, "reranker", f"{where} ({probs[0]:.2f} vs {probs[1]:.2f})")


def check_episodic(r: Results) -> None:
    """Does episodic-memory actually run?

    The server's ``/health`` used to report ``ok`` whenever the archive
    directory existed. On solidpc better-sqlite3 was built for Node 22,
    Node went to 26, and every CLI call threw for 12 days behind that
    ``ok``. ``/health?fresh=1`` now runs a vector search (``stats`` never
    loads the embedding model, so it passed for 26 days while the model
    cache was gone and every search failed), and this reads it. On a
    server host a dead CLI fails the deploy; on a client it only warns,
    because the fix is on another machine.
    """
    import json
    import urllib.error
    import urllib.request

    print("episodic")
    try:
        from claude_hooks.config import load_config as load_hooks_config
        ep = load_hooks_config().get("episodic") or {}
    except Exception as e:
        r.add(WARN, "episodic", f"config unavailable: {type(e).__name__}")
        return
    from claude_hooks.episodic_url import server_base_url

    mode = (ep.get("mode") or "off").lower()
    url = server_base_url(ep)
    if url is None:
        r.add(PASS, "episodic", f"mode {mode!r}: nothing to check")
        return
    bad = FAIL if mode == "server" else WARN
    if mode == "server":
        # The CLI must be the vendored copy this repo deploys, not an
        # out-of-tree checkout nothing updates (that one sat 79 commits
        # behind upstream).
        sys.path.insert(0, str(REPO / "scripts"))
        try:
            import episodic_doctor
        finally:
            sys.path.pop(0)
        linked = episodic_doctor.linked_root()
        vendored = episodic_doctor.VENDORED
        if linked is None or linked.resolve() != vendored.resolve():
            r.add(FAIL, "episodic CLI",
                  f"episodic-memory on PATH is {linked}, not {vendored} "
                  "(scripts/deploy.py links it)")
        else:
            r.add(PASS, "episodic CLI", f"vendored ({vendored})")
        check_episodic_embedder(r)
    try:
        # Above the server's own bound on a probe search (SEARCH_TIMEOUT_S,
        # 180 s): the first search of a process loads the embedding model.
        with urllib.request.urlopen(f"{url}/health?fresh=1", timeout=200) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            r.add(bad, f"episodic {url}", f"HTTP {e.code}")
            return
    except (OSError, ValueError) as e:
        r.add(bad, f"episodic {url}", f"unreachable: {e}")
        return
    if "cli_ok" not in body:
        # A server from before the CLI probe: its "ok" means only that a
        # directory exists.
        r.add(WARN, f"episodic {url}", "server predates the CLI probe; redeploy it")
        return
    if not body.get("cli_ok"):
        detail = body.get("hint") or body.get("error") or "CLI failed"
        tail = (body.get("stderr") or "").strip().splitlines()
        if tail:
            detail += f": {tail[-1][:300]}"
        r.add(bad, f"episodic {url}", detail)
        return
    if (body.get("last_sync") or {}).get("indexing_skipped"):
        # A sync that cannot embed still prints "Sync complete!"; 26 days
        # of them indexed nothing (2026-10-31 .. 11-26).
        r.add(bad, f"episodic {url}",
              "the last sync skipped semantic indexing: "
              + body["last_sync"].get("error", "see the sync log"))
        return
    age = body.get("index_age_hours")
    r.add(PASS, f"episodic {url}",
          "search ok" + (f", index updated {age} h ago" if age is not None else ""))


def check_episodic_embedder(r: Results) -> None:
    """Does episodic-memory embed with the user's configured embedder?

    It reads ``<superpowers>/embedder.json``, which deploy writes from the
    memory provider's embedder (claude_hooks/episodic_embedder.py); without
    it the package falls back to its bundled bge-small. A file that differs
    from the config fails. An index still holding another model's vectors
    only warns: the syncs (or episodic_doctor --rebuild-embeddings) are
    re-embedding it, and search uses keyword ranking until they have."""
    from claude_hooks import episodic_embedder as ee
    from claude_hooks.config import load_config as load_hooks_config

    cfg = load_hooks_config()
    want, why = ee.spec_for(cfg)
    have = ee.read_current()
    path = ee.config_path()
    if isinstance(have, dict) and have.get("_managed_by") != ee.MARKER:
        r.add(PASS, "episodic embedder", f"{path} is the user's own ({have.get('model')})")
        space = ee.space_of(have) if have.get("model") else ee.LEGACY_SPACE
    elif want is None:
        if have is not None:
            r.add(FAIL, "episodic embedder", f"{path} is left over ({why}); deploy removes it")
            return
        r.add(PASS, "episodic embedder", f"bundled model ({why})")
        space = ee.LEGACY_SPACE
    elif have != want:
        r.add(FAIL, "episodic embedder",
              f"{path} does not match providers' {want['model']} via {want['kind']}; "
              "scripts/deploy.py writes it")
        return
    else:
        r.add(PASS, "episodic embedder", f"{want['model']} via {want['kind']} {want['url']}")
        space = ee.space_of(want)
    held = ee.index_space()
    if held is not None and held != space:
        r.add(WARN, "episodic index",
              f"holds {held} vectors, the embedder writes {space}: being re-embedded "
              "(scripts/episodic_doctor.py --rebuild-embeddings <server> does it at once)")
    elif held is not None:
        r.add(PASS, "episodic index", f"vectors from {held}")
    owed = ee.index_pending()
    if owed:
        r.add(WARN, "episodic catch-up",
              f"{owed} archived transcript(s) still to index — each sync takes "
              "EPISODIC_MEMORY_INDEX_BATCH exchanges "
              "(scripts/episodic_doctor.py --rebuild-embeddings <server> does it at once)")


def check_version(r: Results) -> None:
    print("version")
    try:
        from claude_hooks import __version__
        r.add(PASS, "claude_hooks importable", f"v{__version__}")
    except Exception as e:
        r.add(FAIL, "claude_hooks importable", str(e))


def check_ollama_upstream(r: Results) -> None:
    """The Ollama server /consultants, /get-advice and the caliber proxy
    resolve (plan §8): which URL, from where, and whether it answers.
    A WARN, never a FAIL — a cloud-only host may have no Ollama."""
    print("ollama upstream")
    try:
        from claude_hooks import ollama_upstream
        from claude_hooks.config import load_config
        cfg = load_config()
    except Exception as e:
        r.add(WARN, "ollama upstream", f"unavailable: {type(e).__name__}")
        return
    url, source = ollama_upstream.resolve(cfg)
    if source == "default":
        # Hooks that name a remote Ollama while the engines fall back to
        # localhost: almost always an upgraded host that predates
        # ollama.url. Say so; never copy the value over.
        named = [u for u in (
            ((cfg.get("hooks") or {}).get("user_prompt_submit") or {}).get("hyde_url"),
            (cfg.get("reflect") or {}).get("ollama_url"),
        ) if isinstance(u, str) and u and not re.search(
            r"//(localhost|127\.0\.0\.1|\[::1\])[:/]", u)]
        if named:
            r.add(WARN, "ollama.url",
                  f"unset, engines use {url} while hooks name {named[0]} "
                  "— set ollama.url in config/claude-hooks.json")
    try:
        with urllib.request.urlopen(f"{url}/api/version", timeout=5) as resp:
            version = json.loads(resp.read() or b"{}").get("version")
        r.add(PASS, f"ollama {url}", f"{source}, version {version}")
    except Exception as e:
        r.add(WARN, f"ollama {url}", f"{source}, not answering ({type(e).__name__})")
    check_ollama_cloud_key(r, cfg, url)


def _council_cloud() -> tuple[bool, Optional[str]]:
    """``(direct, key_file)`` from the consultants ``[cloud]`` section:
    whether the council sends Ollama Cloud models to ollama.com itself.
    ``(False, None)`` when the consultants package is not here."""
    try:
        from consultants.config import load_config
        cloud = load_config().cloud
    except Exception:
        return False, None
    return cloud.route == "direct", cloud.key_file


def check_ollama_cloud_key(r: Results, cfg: dict, url: str) -> None:
    """The Ollama Cloud key (ch-15): where it comes from, and that
    ollama.com accepts it. Never prints the key. FAIL when no key
    resolves and something sends to ollama.com itself: the engines'
    server, or the council's ``[cloud] route = "direct"`` (the default)."""
    from claude_hooks import ollama_upstream
    direct, key_file = _council_cloud()
    if direct and key_file:
        key = ollama_upstream.read_key_file(key_file)
        source = ("consultants [cloud] key_file" if key else
                  f"consultants [cloud] key_file unreadable ({key_file})")
    else:
        key, source = ollama_upstream.api_key_source(cfg)
    needed = ollama_upstream.is_cloud(url) or direct
    if not key:
        if needed:
            who = (f"ollama.url is {url}" if ollama_upstream.is_cloud(url)
                   else "the council sends cloud models to ollama.com "
                        "([cloud] route = direct)")
            r.add(FAIL, "ollama cloud key",
                  f"{who} but no key ({source}) — set ollama.api_key_file "
                  "in config/claude-hooks.json, or `claude-consultants "
                  "config set-cloud local`")
        elif source != "none":
            r.add(WARN, "ollama cloud key", source)
        return
    req = urllib.request.Request(
        "https://ollama.com/api/me", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read() or b"{}")
        plan = body.get("Plan") or body.get("plan") or "?"
        r.add(PASS, "ollama cloud key", f"{source}, accepted (plan {plan})")
    except urllib.error.HTTPError as e:
        r.add(FAIL if needed else WARN,
              "ollama cloud key", f"{source}, refused by ollama.com ({e.code})")
    except Exception as e:
        r.add(WARN, "ollama cloud key",
              f"{source}, ollama.com not answering ({type(e).__name__})")


def check_shell(r: Results) -> None:
    """Whether this host can give a council the sandboxed shell (plan E).

    Runs the backend's preflight, which runs one trivial command through
    every layer. FAIL only when ``[tools.shell] default = "always"`` —
    then every council asks for a shell the host cannot give and is
    refused before it starts. Otherwise a missing layer is a WARN: the
    shell is off until someone asks for it, and the ask is refused with
    the same reason."""
    print("council shell")
    try:
        from claude_hooks.sandbox import backend_for
        from consultants import config as cc
        sc = cc.load_config(cwd=REPO).tools.shell
    except Exception as e:
        r.add(WARN, "council shell", f"unavailable: {type(e).__name__}: {e}")
        return
    pre = backend_for(sc.backend).preflight(refresh=True)
    if pre.ok:
        optional = [k for k, v in pre.layers.items() if v.endswith("(optional)")]
        r.add(PASS, f"shell sandbox ({pre.backend})",
              f"default={sc.default}" + (f"; optional absent: {', '.join(optional)}"
                                         if optional else ""))
    else:
        r.add(FAIL if sc.default == "always" else WARN,
              f"shell sandbox ({pre.backend})",
              f"default={sc.default}; {pre.reason()}")
    try:
        from claude_hooks.sandbox import views
        from consultants.server import inflight
        live = {x.get("sid") for x in inflight.load()}
        rows = views.registered()
    except Exception as e:
        r.add(WARN, "sandbox views", f"unreadable: {type(e).__name__}: {e}")
        return
    orphans = [x["sid"] for x in rows if x.get("sid") not in live and any(
        st in ("creating", "active") for st in (x.get("lanes") or {}).values())]
    held = sum(1 for x in rows for st in (x.get("lanes") or {}).values()
               if st == "held")
    if orphans:
        r.add(WARN, "sandbox views", f"{len(orphans)} orphaned (council not "
              f"running): {', '.join(orphans[:5])} — the engine's next sweep "
              "freezes them; or run `claude-consultants sandbox gc`")
    else:
        r.add(PASS, "sandbox views", f"{held} held patch(es), no orphans")


def check_engine_hardening(r: Results) -> None:
    """Plan E8: every installed engine unit carries the measured
    hardening drop-in deploy writes (``scripts/engine_hardening.py``)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import engine_hardening
    units = engine_hardening.installed_units()
    if not units:
        r.add(PASS, "engine hardening", "no consultants engine unit on this host")
        return
    bad = engine_hardening.problems()
    if bad:
        r.add(FAIL, "engine hardening", "; ".join(bad))
    else:
        r.add(PASS, "engine hardening",
              f"{engine_hardening.DROPIN} on {len(units)} unit(s)")


def check_sandbox(r: Results) -> None:
    """The council-sandbox launcher (plan E2) and a real escape smoke.

    An installed launcher must be the pinned one — a copy that no longer
    matches (a pin moved and the deploy did not follow, or someone
    swapped it) is a FAIL, since ``auto`` would then quietly fall back
    to bwrap. Then :func:`launcher.escape_smoke` runs escape attempts
    (root, ``/root``, writes outside scratch, network, host pids, new
    namespaces, capabilities) through the backend councils will actually
    use, and any attempt that is not refused is a FAIL."""
    print("council sandbox")
    if not sys.platform.startswith("linux"):
        r.add(PASS, "council-sandbox", f"no launcher on {sys.platform} (plan E7)")
        return
    try:
        from claude_hooks.sandbox import backend_for, launcher
        from consultants import config as cc
        backend = cc.load_config(cwd=REPO).tools.shell.backend
    except Exception as e:
        r.add(WARN, "council-sandbox", f"unavailable: {type(e).__name__}: {e}")
        return
    chk = launcher.verify()
    if chk.ok:
        r.add(PASS, "council-sandbox", f"{chk.reason}, sha256 {chk.sha256[:12]}… "
              f"({chk.path})")
    elif chk.reason == "not installed" or chk.reason.startswith("no "):
        r.add(FAIL if backend == "launcher" else WARN, "council-sandbox",
              f"{chk.reason} — council shells use the bwrap chain")
    else:
        r.add(FAIL, "council-sandbox", f"{chk.path}: {chk.reason}")
    be = backend_for(backend)
    if not be.preflight().ok:
        return  # check_shell already reported why there is no shell
    failed = launcher.escape_smoke(be)
    if failed:
        r.add(FAIL, f"escape smoke ({be.name})",
              "NOT refused: " + "; ".join(failed))
    else:
        r.add(PASS, f"escape smoke ({be.name})",
              f"{len(launcher.SMOKE)} escape attempts refused")


# --------------------------------------------------------------------- #
# Skills
# --------------------------------------------------------------------- #
def check_skills(r: Results) -> None:
    """Compare the in-repo SKILL.md files with the installed ones.

    Added 2026-08-02 after ``~/.claude/skills/consultants/SKILL.md`` was
    found still at its **21 May** content — 791 lines against the repo's
    1591. Every session since had been loading half a skill: no wait
    patterns, no review loop, no ``accept`` / ``tool-ack`` verbs. It
    failed the way everything in this release failed, by looking fine.

    The cause is a deploy routine, not a bug. ``pip install -e .`` plus a
    service restart makes the *engine* current, and that is what "deploy"
    had come to mean. A skill is not loaded by the service — Claude Code
    reads it at session start — so it sat outside the definition and
    drifted for ten weeks unnoticed. Checking it here makes the deploy
    step mechanical instead of remembered.

    ``install.py`` is the thing that syncs them; this only reports.
    """
    print("skills")
    repo_skills = REPO / ".claude" / "skills"
    user_skills = Path(os.path.expanduser("~/.claude/skills"))
    if not repo_skills.is_dir():
        r.add(WARN, "skills", f"no in-repo skills dir at {repo_skills}")
        return
    if not user_skills.is_dir():
        r.add(WARN, "skills", f"nothing installed at {user_skills}")
        return

    stale: list[str] = []
    missing: list[str] = []
    ok = 0
    for src in sorted(repo_skills.glob("*/SKILL.md")):
        name = src.parent.name
        dst = user_skills / name / "SKILL.md"
        if not dst.is_file():
            # Not an error: skills are opt-in per host, and install.py
            # never auto-installs a new one.
            missing.append(name)
            continue
        try:
            same = (src.read_text(encoding="utf-8")
                    == dst.read_text(encoding="utf-8"))
        except OSError as e:
            r.add(FAIL, f"skill /{name}", f"unreadable: {e}")
            continue
        if same:
            ok += 1
        else:
            src_n = len(src.read_text(encoding="utf-8").splitlines())
            dst_n = len(dst.read_text(encoding="utf-8").splitlines())
            stale.append(f"{name} (installed {dst_n} lines, repo {src_n})")

    if ok:
        r.add(PASS, "skills in sync", f"{ok} up to date")
    if missing:
        r.add(WARN, "skills not installed",
              ", ".join(missing) + " — opt-in; `python3 install.py` offers them")
    if stale:
        # FAIL, not WARN: a stale skill is a session running instructions
        # that do not match the engine it is driving, and nothing in the
        # session surfaces the mismatch.
        r.add(FAIL, "skills STALE",
              "; ".join(stale) + " — run `python3 install.py` to sync")


def check_mailbox_relay(r: Results) -> None:
    """The cloud-session relay, on the host configured to run it: the
    folder is there and ``MAILBOX.md`` in it matches the repo. A stale
    copy instructs cloud sessions in a protocol the relay no longer
    speaks, and nothing errors — so it FAILs, like a stale skill."""
    try:
        from claude_hooks.config import load_config as load_hooks_config
        from claude_hooks.mailbox.relay import (
            INSTRUCTIONS_NAME, RelayCore, settings)
        opts = settings(load_hooks_config())
    except Exception as e:
        r.add(WARN, "mailbox relay", f"config unavailable: {type(e).__name__}")
        return
    if not opts["enabled"]:
        return
    print("mailbox relay")
    root = Path(opts["root"])
    if not (root / "sessions").is_dir():
        r.add(FAIL, "mailbox relay", f"{root}/sessions missing — run "
              "scripts/deploy.py or install.py")
        return
    from claude_hooks.mailbox.relay import daemon_unit_paths, missing_grants
    for unit, _scope in daemon_unit_paths():
        missing = missing_grants(unit, root)
        if missing:
            r.add(FAIL, "mailbox relay grant",
                  f"{unit} is sandboxed and does not grant "
                  f"{' '.join(missing)} — the relay cannot answer; run "
                  "scripts/deploy.py")
    core = RelayCore(root, opts, store_factory=lambda: None)
    state = core.check_instructions()
    if state == "current":
        r.add(PASS, "mailbox relay", f"{root / INSTRUCTIONS_NAME} current")
    else:
        r.add(FAIL, "mailbox relay instructions",
              f"{root / INSTRUCTIONS_NAME} is {state} — run scripts/deploy.py")


def check_cli_and_hooks(r: Results) -> None:
    """PATH wrappers for every ``bin/*`` CLI and the matchers of the
    installed hook blocks: both read at session start, both silently
    wrong when behind (a block on an old matcher just never fires)."""
    try:
        import install
    except Exception as e:
        r.add(WARN, "install.py", f"not importable: {type(e).__name__}")
        return
    print("CLIs and hook entries")
    wdir = install._shim_wrapper_dir()
    names = install._shim_names_to_install(REPO)
    missing = [n for n in names if not (wdir / n).exists()]
    if missing:
        r.add(FAIL, "PATH wrappers", f"missing in {wdir}: "
              f"{', '.join(missing)} — run scripts/deploy.py")
    else:
        r.add(PASS, "PATH wrappers", f"{len(names)} in {wdir}")
    path = install.user_settings_path()
    if not path.exists():
        r.add(WARN, "hook entries", f"{path} missing — run install.py")
        return
    settings = install._load_json(path)
    stale = install.reconcile_hook_matchers(settings)
    if stale:
        r.add(FAIL, "hook matchers", "; ".join(
            f"{ev} has {old or '(all)'}, want {new}" for ev, old, new in stale)
            + " — run scripts/deploy.py")
    else:
        r.add(PASS, "hook matchers", "match install.py")


def check_tasks(r: Results) -> None:
    """The task index answers a real query on the store the hooks use.
    Files alone still work, so no SQL store is a WARN, not a FAIL."""
    try:
        from claude_hooks.config import load_config as load_hooks_config
        from claude_hooks.dispatcher import build_providers
        from claude_hooks.tasks import index_for_provider, sql_provider, \
            tasks_enabled
        cfg = load_hooks_config()
    except Exception as e:
        r.add(WARN, "tasks", f"config unavailable: {type(e).__name__}")
        return
    if not tasks_enabled(cfg):
        return
    print("tasks")
    provider = sql_provider(build_providers(cfg))
    if provider is None:
        r.add(WARN, "tasks index", "no SQL store: task files only, no "
              "cross-project listing or recall")
        return
    try:
        index = index_for_provider(provider)
        projects = index.projects()
        page = index.find(limit=1)
    except Exception as e:
        r.add(FAIL, "tasks index", f"{type(e).__name__}: {e}")
        return
    r.add(PASS, "tasks index", f"{page.total} task(s) in "
          f"{len(projects)} project(s)")


def check_secret_gate(r: Results) -> None:
    """The commit secret gate is wired and can run: the pre-commit hook
    calls scripts/secret_scan.py, and gitleaks is there for it (without
    it every commit is refused)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import secret_scan
    print("commit secret gate")
    if not secret_scan.hook_installed():
        r.add(FAIL, "secret gate", ".git/hooks/pre-commit does not run "
              "scripts/secret_scan.py — run scripts/deploy.py")
        return
    exe = secret_scan.find_gitleaks()
    if exe is None:
        r.add(FAIL, "secret gate", "gitleaks not installed: commits are "
              "refused (winget install Gitleaks.Gitleaks / apt gitleaks)")
        return
    r.add(PASS, "secret gate", f"pre-commit hook + {exe}")


def check_resources(r: Results) -> None:
    """The resource store answers a real read, and says which one it is:
    the shared Postgres (every host) or a local file (this host only)."""
    try:
        from claude_hooks.resources.store import (
            ResourceStore, backend_from_config,
        )
        from claude_hooks.resources.tools import resources_enabled
        if not resources_enabled():
            return
        dialect, _ = backend_from_config()
    except Exception as e:
        r.add(WARN, "resources", f"config unavailable: {type(e).__name__}")
        return
    print("resources")
    try:
        outs, _, defs = ResourceStore.from_config().status()
    except Exception as e:
        r.add(FAIL, "resource store", f"{type(e).__name__}: {e}")
        return
    held = sum(1 for o in outs if o.granted)
    scope = ("shared Postgres, every host" if dialect == "postgres"
             else "local SQLite, this host only")
    r.add(PASS if dialect == "postgres" else WARN, "resource store",
          f"{scope}: {held} held, {len(outs) - held} queued, "
          f"{len(defs)} defined")


def check_netapi(r: Results) -> None:
    """On the host serving ``claude-hooks-api`` (``netapi.enabled``): it
    answers /v1/health over its own pinned certificate and runs this
    checkout's version. Elsewhere nothing to check."""
    try:
        from claude_hooks.netapi import cli as netapi_cli
        from claude_hooks.netapi import certs
        from claude_hooks.netapi.pairing import Pairing, state_dir
        cfg = netapi_cli.settings()
    except Exception as e:
        r.add(WARN, "netapi", f"config unavailable: {type(e).__name__}")
        return
    if not cfg.get("enabled"):
        return
    print("netapi")
    import json as _json
    import ssl
    import urllib.request
    directory = state_dir()
    host = ("localhost" if cfg["bind"] in ("0.0.0.0", "::", "")
            else cfg["bind"])
    url = (f"{'https' if cfg['tls'] else 'http'}://{host}:{cfg['port']}"
           "/v1/health")
    ctx = None
    if cfg["tls"]:
        crt = certs.cert_paths(directory)[0]
        if not crt.is_file():
            r.add(FAIL, "claude-hooks-api", f"no certificate in {directory} "
                  "(the service has never started)")
            return
        ctx = certs.client_context(crt.read_text(encoding="ascii"))
    try:
        with urllib.request.urlopen(url, timeout=5, context=ctx) as resp:
            data = _json.loads(resp.read())
    except (OSError, ssl.SSLError, ValueError) as e:
        r.add(FAIL, "claude-hooks-api", f"not answering at {url}: {e}")
        return
    from claude_hooks import __version__
    running = data.get("version")
    r.add(PASS if running == __version__ else FAIL, "claude-hooks-api",
          f"{url}: v{running}" + ("" if running == __version__ else
                                  f" (this checkout is v{__version__}: "
                                  "restart claude-hooks-api)")
          + f", manager {str(data.get('manager_id'))[:8]}")
    p = Pairing(directory / "pairing.json")
    if not p.configured:
        r.add(WARN, "netapi pairing", "no pairing password set: hubs cannot "
              "pair (claude-hooks-api pairing set)")
    else:
        r.add(PASS, "netapi pairing",
              f"{'open' if p.open else 'closed'}, {len(p.hubs())} hub(s) "
              "paired")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--store", action="store_true", help="store checks only")
    ap.add_argument("--skills", action="store_true", help="skill checks only")
    ap.add_argument("--quiet", action="store_true", help="show only failures")
    a = ap.parse_args()

    r = Results(quiet=a.quiet)
    if a.store:
        check_store(r)
    elif a.skills:
        check_skills(r)
    else:
        check_version(r)
        check_ollama_upstream(r)
        check_shell(r)
        check_sandbox(r)
        check_engine_hardening(r)
        check_providers(r)
        check_embedder(r)
        check_reranker(r)
        check_lsp_daemons(r)
        check_episodic(r)
        check_skills(r)
        check_mailbox_relay(r)
        check_cli_and_hooks(r)
        check_secret_gate(r)
        check_tasks(r)
        check_resources(r)
        check_netapi(r)
        check_store(r)

    failed = r.failed
    warned = sum(1 for s, _, _ in r.rows if s == WARN)
    print(f"\n{len(r.rows)} checks — {len(r.rows) - failed - warned} ok, "
          f"{warned} warn, {failed} fail")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
