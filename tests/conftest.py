"""
Shared pytest fixtures for the claude-hooks test suite.

Conventions:

- No fixture touches the real filesystem outside ``tmp_path`` / the
  ``tmp_claude_home`` helper.
- No fixture performs network I/O. Ollama / MCP / HTTP are mocked via
  helpers in :mod:`tests.mocks`.
- All fixtures are module-function-scoped so tests can mutate the
  results without affecting neighbours.

Smoke tests for each fixture live in ``tests/test_fixtures.py`` — if
those pass, downstream test files can rely on the fixtures' shape
without re-checking invariants.
"""

from __future__ import annotations

import json
import os
import sys
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Optional

import pytest

from claude_hooks.config import DEFAULT_CONFIG
from claude_hooks.providers.base import Memory, Provider, ServerCandidate


# --------------------------------------------------------------------------- #
# os.name simulation safety net (pytest makereport hookwrapper)
# --------------------------------------------------------------------------- #
# Several platform tests pin ``os.name`` to the *other* platform — e.g.
# ``monkeypatch.setattr(mod.os, "name", "posix")`` to exercise a POSIX codepath
# on Windows (or vice-versa). ``mod.os`` is the shared global ``os`` module, so
# the flip is process-wide. ``monkeypatch`` restores it in a finalizer that runs
# *after* report construction, so if such a test fails, pytest's own
# ``_repr_failure_py`` runs ``Path(os.getcwd())`` while ``os.name`` is still
# flipped — instantiating a ``PosixPath`` on Windows (or ``WindowsPath`` on
# POSIX), which raises ``NotImplementedError`` and aborts the entire session
# with an ``INTERNALERROR`` (observed on pandorum, Windows, 2026-06-03).
#
# Pin the real ``os.name`` back for the duration of report construction so one
# failing platform test yields a clean FAILED/ERROR instead of a session-fatal
# crash. No-op for normal tests (``os.name`` already equals the real value).
_REAL_OS_NAME = os.name


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    saved = os.name
    if saved != _REAL_OS_NAME:
        os.name = _REAL_OS_NAME
    try:
        return (yield)
    finally:
        if os.name != saved:
            os.name = saved


# --------------------------------------------------------------------------- #
# lsp_engine daemon safety net (session-scoped)
# --------------------------------------------------------------------------- #
# Tests that exercise the MCP registry spawn a REAL lsp_engine daemon, and
# tearing the registry down does not stop it. That is correct in production —
# ``DaemonEngine.shutdown`` detaches only, because the daemon is shared with
# the PostToolUse hook and every other session in the project, so reaping one
# handle must not take their language servers down. In a test it is a leak:
# the daemon was spawned for a ``tmp_path`` that is deleted moments later, so
# nothing will ever attach to it again and nothing will ever stop it.
#
# The bill is not theoretical. On solidpc (2026-09-16) this had accumulated
# 156 live daemons rooted at deleted temp directories, holding 3.37 GB of RSS
# between them and their language servers.
#
# ``addCleanup`` in each test is the wrong layer: it is per-test bookkeeping
# for a process-level resource, and the next test to spawn a daemon has to
# remember. This runs once at session end and stops any daemon this session
# started under the temp directory. Tests that want deterministic teardown can
# still call ``stop_lsp_daemon_for`` (below) directly.
def _live_lsp_daemons() -> dict[int, str]:
    """pid -> project root, for every lsp_engine daemon on this host.

    Linux-only (reads ``/proc``); returns ``{}`` elsewhere, which turns the
    whole net into a no-op rather than a failure. Windows CI runs short
    sessions on a machine that is not also the development host, so the
    accumulation this guards against does not arise there.
    """
    out: dict[int, str] = {}
    proc = Path("/proc")
    if not proc.is_dir():
        return out
    try:
        entries = list(proc.iterdir())
    except OSError:
        return out
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue          # exited between listing and reading
        parts = [a.decode("utf-8", "replace") for a in argv if a]
        if not (any("claude_hooks.lsp_engine" in a for a in parts)
                and "daemon" in parts and "--project" in parts):
            continue
        try:
            out[int(entry.name)] = parts[parts.index("--project") + 1]
        except (ValueError, IndexError):
            continue
    return out


def stop_lsp_daemon_for(project_root, *, state_base=None) -> bool:
    """Stop the lsp_engine daemon serving ``project_root``.

    For a test that spawned one against a throwaway tree. Returns False
    when nothing was listening, which is the common case and not an error.
    """
    try:
        from claude_hooks.lsp_engine.client import LspEngineClient
        from claude_hooks.lsp_engine.daemon import socket_path_for
        from claude_hooks.lsp_engine.ipc import _is_socket_alive
    except Exception:
        return False
    try:
        from claude_hooks.lsp_engine.daemon import pid_is_alive
    except Exception:
        pid_is_alive = None                      # type: ignore[assignment]
    try:
        sock = socket_path_for(project_root, base=state_base)
        if not _is_socket_alive(sock):
            return False
        client = LspEngineClient(sock, session_id="pytest-teardown")
        client.connect()
        pid = None
        try:
            try:
                pid = (client.status() or {}).get("pid")
            except Exception:
                pid = None
            # The ack is not the outcome, and its absence is not a
            # failure. ``shutdown`` replies *before* tearing down, so a
            # daemon that goes quickly closes the connection first and
            # the reply never lands. Returning that raised this helper's
            # answer to False for a daemon it had just stopped — which
            # under load failed the leak guard about one run in three,
            # the same "an ack is not an exit" confusion that made the
            # supervisor report survivors.
            try:
                acked = bool(client.shutdown_daemon())
            except Exception:
                acked = False
        finally:
            client.close()
        if pid is None or pid_is_alive is None:
            return acked
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and pid_is_alive(pid):
            time.sleep(0.05)
        return not pid_is_alive(pid)
    except Exception:
        return False


@pytest.fixture(scope="session", autouse=True)
def _no_leaked_lsp_daemons():
    """Stop temp-rooted lsp_engine daemons this session started."""
    import signal
    import tempfile

    before = set(_live_lsp_daemons())
    yield
    tmp_root = os.path.realpath(tempfile.gettempdir())
    for pid, root in _live_lsp_daemons().items():
        if pid in before:
            continue          # not ours — someone else's working daemon
        try:
            real = os.path.realpath(root)
        except OSError:       # pragma: no cover — defensive
            continue
        if not real.startswith(tmp_root + os.sep):
            # A daemon for a real project. A test should not have started
            # one, but stopping it would take a developer's warm servers
            # with it, so leave it and say so.
            print(f"\n  ⚠  test session left an lsp_engine daemon for a "
                  f"non-temp project: pid={pid} {root}")
            continue
        if not stop_lsp_daemon_for(root):
            # Its socket may already be unlinked (its tmpdir is gone),
            # which leaves no way to ask politely.
            try:
                os.kill(pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        # Reap it. ``start_new_session`` detaches the session but does
        # not reparent, so a daemon spawned by this run is still our
        # child and stays a zombie until someone waits on it.
        try:
            os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            pass


def pytest_configure(config):
    """Loud warning if the test runner isn't the claude-hooks conda env.

    Running under system Python 3.9 produces ~18 spurious proxy-test
    failures (missing ``h2`` for httpx http2, etc.) that look like real
    bugs but aren't. The fix is to use:

        /root/anaconda3/envs/claude-hooks/bin/python -m pytest ...
        # or:  make test
    """
    import sys
    import sysconfig

    # Compared with separators normalised: on pandorum the interpreter
    # is ...\envs\claude-hooks\python.exe, so a POSIX-spelled marker
    # never matched and every Windows run printed this warning while
    # running under exactly the env it was demanding.
    expected_marker = "envs/claude-hooks"

    def _norm(p: str) -> str:
        return (p or "").replace("\\", "/")

    exe = _norm(sys.executable)
    prefix = _norm(sysconfig.get_config_var("prefix") or "")
    if expected_marker not in exe and expected_marker not in prefix:
        msg = (
            f"\n\n  ⚠  pytest is NOT running under the claude-hooks conda env.\n"
            f"     sys.executable = {exe}\n"
            f"     Expected path containing: {expected_marker!r}\n"
            f"     Run: make test    (or)    "
            f"/root/anaconda3/envs/claude-hooks/bin/python -m pytest tests/\n"
            f"     Some tests rely on optional deps (h2, etc.) that the system\n"
            f"     Python lacks; expect spurious failures otherwise.\n"
        )
        # Use the pytest TerminalReporter when available so it shows up
        # right under the header, otherwise fall back to stderr.
        try:
            tr = config.pluginmanager.get_plugin("terminalreporter")
            if tr is not None:
                tr.write_sep("=", "ENV WARNING", red=True)
                tr.write_line(msg.strip())
                tr.write_sep("=", "", red=True)
                return
        except Exception:
            pass
        sys.stderr.write(msg)


# --------------------------------------------------------------------- #
# Fake provider — minimal ``Provider`` subclass backed by an in-memory list.
# --------------------------------------------------------------------- #
class FakeProvider(Provider):
    """Minimal Provider for unit tests. Stores in RAM, no MCP calls."""

    name = "fake"
    display_name = "Fake"

    def __init__(
        self,
        *,
        name: str = "fake",
        recall_returns: Optional[list[Memory]] = None,
        store_errors: bool = False,
        recall_errors: bool = False,
    ):
        self.name = name
        self.display_name = name.capitalize()
        self.server = ServerCandidate(server_key=name, url="fake://", source="test")
        self.options: dict[str, Any] = {}
        self._recall_returns = recall_returns or []
        self._store_errors = store_errors
        self._recall_errors = recall_errors
        self.stored: list[tuple[str, dict]] = []
        self.recall_calls: list[tuple[str, int]] = []

    @classmethod
    def detect(cls, claude_config: dict) -> list[ServerCandidate]:
        return []

    @classmethod
    def signature_tools(cls) -> set[str]:
        return set()

    def recall(self, query: str, k: int = 5) -> list[Memory]:
        self.recall_calls.append((query, k))
        if self._recall_errors:
            raise RuntimeError("simulated provider recall failure")
        return list(self._recall_returns)[:k]

    def store(self, content: str, metadata: Optional[dict] = None) -> None:
        if self._store_errors:
            raise RuntimeError("simulated provider store failure")
        self.stored.append((content, dict(metadata or {})))


@pytest.fixture
def fake_provider():
    """Factory fixture — ``fake_provider(name="qdrant", recall_returns=[...])``."""
    def _make(**kwargs) -> FakeProvider:
        return FakeProvider(**kwargs)
    return _make


# --------------------------------------------------------------------- #
# base_config — mutable copy of DEFAULT_CONFIG with safe defaults for tests.
# --------------------------------------------------------------------- #
def _apply_overrides(cfg: dict, overrides: dict) -> dict:
    """Deep-merge ``overrides`` into ``cfg`` (in place). Returns cfg."""
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            _apply_overrides(cfg[k], v)
        else:
            cfg[k] = v
    return cfg


@pytest.fixture
def base_config():
    """Factory — ``base_config(hooks={"stop": {"enabled": False}})``."""
    def _make(**overrides) -> dict:
        cfg = deepcopy(DEFAULT_CONFIG)
        # Sane test defaults: don't write permission-scanner logs to $HOME.
        cfg["hooks"]["pre_tool_use"]["safety_log_enabled"] = False
        # Disable background reindex spawns in handler tests unless the
        # test asks for it explicitly.
        cfg["hooks"]["claudemem_reindex"]["enabled"] = False
        _apply_overrides(cfg, overrides)
        return cfg
    return _make


# --------------------------------------------------------------------- #
# Fake transcript — the JSONL shape stop.py reads via ``_read_transcript``.
# --------------------------------------------------------------------- #
def _msg(role: str, text: str = "", tool_uses: Optional[list[dict]] = None) -> dict:
    """Build one transcript-style message with ``message.content`` blocks."""
    blocks: list[dict] = []
    if text:
        blocks.append({"type": "text", "text": text})
    for tu in tool_uses or []:
        blocks.append({
            "type": "tool_use",
            "name": tu["name"],
            "input": tu.get("input", {}),
        })
    return {"message": {"role": role, "content": blocks}}


@pytest.fixture
def fake_transcript():
    """Factory for transcript lists.

    Usage::

        t = fake_transcript(
            user="do the thing",
            assistant_text="done",
            assistant_tools=[{"name": "Edit", "input": {"file_path": "x.py"}}],
        )
    """
    def _make(
        *,
        user: str = "",
        assistant_text: str = "",
        assistant_tools: Optional[list[dict]] = None,
    ) -> list[dict]:
        out: list[dict] = []
        if user:
            out.append(_msg("user", user))
        if assistant_text or assistant_tools:
            out.append(_msg("assistant", assistant_text, assistant_tools))
        return out
    return _make


@pytest.fixture
def transcript_file(tmp_path, fake_transcript):
    """Write a fake transcript to tmp_path and return its str path.

    Usage: ``path = transcript_file(assistant_text="hi")``
    """
    def _make(**kw) -> str:
        path = tmp_path / "transcript.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for msg in fake_transcript(**kw):
                f.write(json.dumps(msg) + "\n")
        return str(path)
    return _make


# --------------------------------------------------------------------- #
# Home-directory isolation (cross-platform). bug-635.
# --------------------------------------------------------------------- #
def redirect_home(monkeypatch, target) -> Path:
    """Point ``Path.home()`` / ``os.path.expanduser('~')`` at *target* on
    BOTH POSIX and Windows.

    POSIX ``expanduser`` reads ``$HOME``. Windows ``ntpath.expanduser`` never
    consults ``$HOME`` — it uses ``%USERPROFILE%`` first, then
    ``%HOMEDRIVE%%HOMEPATH%``. A ``HOME``-only override is therefore a *silent
    no-op on Windows*: ``user_config_path()`` keeps resolving to the real
    ``C:\\Users\\<you>\\.claude`` and tests both contaminate each other and
    clobber the developer's live config (bug-635, observed on the pandorum
    Windows bench). Set all four env vars so the redirect holds everywhere.
    """
    target = Path(target)
    monkeypatch.setenv("HOME", str(target))            # POSIX expanduser
    monkeypatch.setenv("USERPROFILE", str(target))     # Windows primary
    drive, tail = os.path.splitdrive(str(target))      # Windows fallback
    monkeypatch.setenv("HOMEDRIVE", drive)
    monkeypatch.setenv("HOMEPATH", tail or os.sep)
    return target


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Redirect ``Path.home()`` to a tmp dir so user-global writes can't touch
    the real home — cross-platform (see :func:`redirect_home`).

    Shared by the consultants config / server / cli / review-loop suites,
    replacing the per-file ``HOME``-only copies that no-op'd on Windows
    (bug-635).
    """
    return redirect_home(monkeypatch, tmp_path)


# --------------------------------------------------------------------- #
# tmp_claude_home — redirects ``expand_user_path("~/...")`` under tmp.
# --------------------------------------------------------------------- #
@pytest.fixture
def tmp_claude_home(tmp_path, monkeypatch):
    """Force ``~`` expansion to a tmpdir so state files can't escape.

    Redirects ``Path.home()`` / ``os.path.expanduser`` cross-platform via
    :func:`redirect_home` (POSIX ``$HOME`` + Windows
    ``%USERPROFILE%``/``%HOMEDRIVE%%HOMEPATH%``) so ``expand_user_path``
    (used by config.py) and downstream library code land under tmp on every
    platform.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    redirect_home(monkeypatch, fake_home)
    return fake_home


@pytest.fixture(autouse=True)
def _isolated_mailbox_folder(tmp_path, monkeypatch):
    """The cloud-session relay is on wherever the mailbox is, with its
    folder defaulting to ``~/claude-mailbox``. A test whose config turns
    the mailbox on must not create that folder in the real home."""
    from claude_hooks.mailbox import relay
    monkeypatch.setattr(relay, "default_root",
                        lambda: str(tmp_path / "claude-mailbox"))


@pytest.fixture(autouse=True)
def _isolated_task_state(tmp_path, monkeypatch):
    """Per-host task state lives under ``~/.claude/claude-hooks-tasks``;
    a test must not write the real one."""
    monkeypatch.setenv("CLAUDE_HOOKS_TASKS_STATE_DIR",
                       str(tmp_path / "claude-hooks-tasks"))


@pytest.fixture(autouse=True)
def _isolated_resources(tmp_path, monkeypatch):
    """Resource claims go to a per-test SQLite file: the real table is
    shared by every session on every host, and a test claim on
    ``solidpc/gpu0`` would hold up real work."""
    monkeypatch.setenv("CLAUDE_HOOKS_RESOURCES_DB",
                       str(tmp_path / "claude-hooks-resources.db"))
    from claude_hooks.resources import api
    api.reset_store()
    yield
    api.reset_store()


@pytest.fixture(autouse=True)
def _isolated_inflight_index(tmp_path, monkeypatch):
    """Every test gets its own consultants in-flight index.

    Autouse because the consult and follow-up routes register every run
    there, and the real file is what the live engine resumes from at
    its next start: a test writing to it would leave councils behind for
    production to "resume" against a temp cwd.
    """
    monkeypatch.setenv("CONSULTANTS_INFLIGHT_PATH",
                       str(tmp_path / "consultants-inflight.json"))
    # The sandbox view registry (plan E4) is read by the same startup
    # sweep that freezes a dead council's views; a test must never reach
    # the host's.
    monkeypatch.setenv("CONSULTANTS_SANDBOX_REGISTRY",
                       str(tmp_path / "consultants-sandbox-views.json"))
    # The host-wide council index (the dashboard's list) is written on
    # every in-flight registration.
    monkeypatch.setenv("CONSULTANTS_COUNCIL_INDEX",
                       str(tmp_path / "consultants-councils.db"))
    # PolyKV holds (plan F3): the engine's startup sweep releases what
    # this file names on the real engines.
    monkeypatch.setenv("CONSULTANTS_POLYKV_HELD",
                       str(tmp_path / "consultants-polykv-held.json"))
    # An app's startup backfill runs in a thread that outlives the test,
    # past this fixture's teardown: on 2026-10-18 one wrote 60 finished
    # councils back to "running" in the real index.
    monkeypatch.setenv("CONSULTANTS_INDEX_STARTUP", "0")


@pytest.fixture(autouse=True)
def _reset_token_calibration():
    """Clear measured chars-per-token ratios between tests.

    Autouse and unconditional. The calibration in
    ``claude_hooks.token_calib`` is process-global by design — it has to
    outlive a single request to be worth anything — which is exactly what
    lets one test's fake token counts skew the next test's estimate. That
    is not hypothetical: a `_single_shot` test recording
    ``prompt_tokens=10`` against a 700-character request taught the ratio
    0.07 chars/token, and a later budget assertion then failed by 2x with
    nothing in its own body to explain it.
    """
    from claude_hooks import token_calib
    token_calib.reset_calibration()
    yield
    token_calib.reset_calibration()


# --------------------------------------------------------------------------- #
# Ollama connection slots off by default
# --------------------------------------------------------------------------- #
# ``ChatClient`` takes a cross-process slot per HTTP attempt
# (claude_hooks.ollama_slots), which asks /api/tags, may ask ollama.com for
# the plan and locks files under ~/.claude. None of that belongs in a unit
# test: off unless a test turns it on (tests/test_ollama_slots.py does, with
# a temp HOME).
@pytest.fixture(autouse=True)
def _ollama_slots_off(monkeypatch):
    monkeypatch.setenv("CLAUDE_HOOKS_OLLAMA_SLOTS_DISABLE", "1")


# The installer fetches the embedder composite (0.9-1.9 GB, a GitHub release
# asset) whenever the default target is missing and its SHA is committed in
# vendor/llamafile/dist/SHA256SUMS.composite. A test walking the dialog must
# never start that download: on a host without the built composite (pandorum,
# CI) it would. TestDownloadComposite tests the function itself, with
# subprocess.run mocked.
@pytest.fixture(autouse=True)
def _no_host_gpu_probe(monkeypatch):
    """The embedder's device listing fills PCI addresses from nvidia-smi and
    sysfs; a test sees no host GPU unless it gives its own."""
    from claude_hooks import llamafile_backend
    monkeypatch.setattr(llamafile_backend, "cuda_pci", lambda **kw: {})
    monkeypatch.setattr(llamafile_backend, "display_devices", lambda *a, **kw: [])


@pytest.fixture(autouse=True)
def _no_composite_download(request, monkeypatch):
    install = sys.modules.get("install")
    if install is None or not hasattr(install, "_download_composite_llamafile"):
        return
    if request.node.cls is not None and request.node.cls.__name__ == "TestDownloadComposite":
        return
    calls = []

    def _refuse(target, *a, **kw):
        calls.append(str(target))
        return False

    monkeypatch.setattr(install, "_download_composite_llamafile", _refuse)


# The host's Ollama Cloud key (``ollama.api_key_file`` in the real
# config/claude-hooks.json, or OLLAMA_API_KEY from a shell profile) must
# never reach a test: a client built for https://ollama.com would carry it
# into every mocked request. Tests of the key give their own config.
@pytest.fixture(autouse=True)
def _no_ollama_cloud_key(monkeypatch):
    from claude_hooks import ollama_upstream
    monkeypatch.delenv(ollama_upstream.API_KEY_ENV, raising=False)
    monkeypatch.setattr(ollama_upstream, "_key_config", lambda: {})


# --------------------------------------------------------------------------- #
# Tests run as the interactive session
# --------------------------------------------------------------------------- #
# claude_hooks.session_kind turns every hook off in a spawned `claude -p` /
# SDK run. Pytest itself is often launched from one (a Caliber refresh, a
# scripted check), and it would then inherit CLAUDE_CODE_ENTRYPOINT=sdk-cli
# and SESSION_ATTENDED=0 and silently switch off what the tests exercise.
# Tests of the gate set the variables themselves.
#
# The session identity Claude Code exports (CLAUDE_CODE_SESSION_ID,
# CLAUDE_PROJECT_DIR) is cleared too: a test run from a session shell would
# otherwise bind the mailbox to that live session's id and project. For the
# same reason ~/.claude/sessions (each Claude Code process's live session) is
# swapped for an empty folder. The session's inbox socket and token go as
# well: the consultants engine posts there (attention_push), and a test must
# never wake the live session that runs it.
@pytest.fixture(autouse=True)
def _interactive_session(monkeypatch, tmp_path):
    for name in ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ATTENDED",
                 "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                 "CLAUDE_PROJECT_DIR", "CLAUDE_CODE_MESSAGING_SOCKET",
                 "CLAUDE_CODE_MESSAGING_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_HOOKS_SESSIONS_DIR",
                       str(tmp_path / "claude-sessions"))
    # The published inbox records (claude_hooks/mailbox/inbox_socket.py):
    # a test never reads or writes the live sessions' tokens.
    monkeypatch.setenv("CLAUDE_HOOKS_INBOX_DIR",
                       str(tmp_path / "claude-hooks-inbox"))
