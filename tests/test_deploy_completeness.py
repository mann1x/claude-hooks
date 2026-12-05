"""Deploy must stay complete — the enforcement layer, not a unit test.

On 2026-08-02 ``~/.claude/skills/consultants/SKILL.md`` was found still
at its **21 May** content: 791 lines against the repo's 1591. Ten weeks
of sessions had been loading half a skill — no wait patterns, no review
loop, no ``accept`` / ``tool-ack`` verbs — while the engine underneath
had moved several releases on. Nothing surfaced it, because a stale
skill does not error. It just instructs the model to drive something
that no longer exists.

The cause was a *routine*: "deploy" meant ``pip install -e .`` plus a
service restart, which makes the engine current and touches nothing
else. Skills are not loaded by any service, so they fell outside the
definition and drifted silently.

A routine cannot be trusted to stay complete, so these tests hold the
line instead:

* every deployable artifact class is handled by ``scripts/deploy.py``
* every one is *checked* by ``scripts/verify_deploy.py``
* the deploy script discovers rather than hardcodes, so the next
  artifact of an existing class is picked up automatically
* a failed step can never be reported as a successful deploy
* both systemd scopes are searched, because this host splits them
* ``CLAUDE.md`` tells the next session to use the script

Adding a new class of deployable artifact means adding it here first.
That is the point.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys
import unittest
from unittest.mock import patch

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = REPO / "scripts" / "deploy.py"
VERIFY = REPO / "scripts" / "verify_deploy.py"


def _src(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


class TestDeployScriptExists(unittest.TestCase):
    def test_there_is_a_single_deploy_entry_point(self):
        self.assertTrue(
            DEPLOY.is_file(),
            "scripts/deploy.py is the only supported deploy path; an "
            "ad-hoc 'pip install + restart' is what let a skill go stale "
            "for ten weeks",
        )

    def test_it_parses(self):
        ast.parse(_src(DEPLOY))

    @unittest.skipIf(sys.platform == "win32",
                     "POSIX exec bits do not exist on Windows; the script "
                     "is invoked as `python scripts/deploy.py` there")
    def test_it_is_executable(self):
        self.assertTrue(DEPLOY.stat().st_mode & 0o111,
                        "scripts/deploy.py should be chmod +x")

    def test_it_has_a_shebang(self):
        # The portable half of the same claim: on Windows the exec bit
        # is meaningless, but a missing shebang breaks ./scripts/deploy.py
        # on every POSIX host regardless of mode.
        self.assertTrue(
            _src(DEPLOY).startswith("#!/usr/bin/env python3"),
            "scripts/deploy.py needs a python3 shebang",
        )


class TestEveryArtifactClassIsDeployed(unittest.TestCase):
    """Each class below drifts silently when skipped — none of them
    raises at runtime when it is behind."""

    def test_packages(self):
        self.assertIn("pip", _src(DEPLOY))
        self.assertIn("install", _src(DEPLOY))

    def test_skills(self):
        src = _src(DEPLOY)
        self.assertIn("def step_skills", src)
        self.assertIn(".claude", src)
        self.assertIn("SKILL.md", src)

    def test_services(self):
        src = _src(DEPLOY)
        self.assertIn("def step_services", src)
        self.assertIn("systemctl", src)

    def test_the_cloud_mailbox_instructions(self):
        """``MAILBOX.md`` in the relay folder is read by cloud sessions,
        not by any service — the same class as a skill, and it drifts the
        same way: a stale copy instructs a protocol the relay no longer
        speaks, and nothing errors."""
        src = _src(DEPLOY)
        self.assertIn("def _sync_relay_instructions", src)
        self.assertIn("MAILBOX.md", src)
        # Resolved the way the daemon resolves it (default folder on every
        # OS), not by reading cloud_relay.root directly.
        self.assertIn("from claude_hooks.mailbox.relay import settings", src)
        body = src[src.index("def step_skills"):src.index("def _episodic_mode")]
        self.assertIn("_sync_relay_instructions(", body)
        verify = _src(VERIFY)
        self.assertIn("def check_mailbox_relay", verify)
        main = verify[verify.index("def main"):]
        self.assertIn("check_mailbox_relay(r)", main)

    def test_a_daemon_outside_systemd_is_restarted_too(self):
        """On Windows the daemon is a scheduled task, not a systemd unit,
        and step_services returned at "no systemd unit" — so a deploy on
        pandorum never restarted it. The daemon kept serving the code it
        started with (the cloud-mailbox relay never started there). The
        restart has to come before that early return."""
        src = _src(DEPLOY)
        self.assertIn("def _restart_unmanaged_daemon", src)
        self.assertIn("daemon_ctl", src)
        body = src[src.index("def step_services"):]
        self.assertLess(body.index("_restart_unmanaged_daemon("),
                        body.index("if not units:"))

    def test_verification_is_a_step_not_a_suggestion(self):
        src = _src(DEPLOY)
        self.assertIn("def step_verify", src)
        self.assertIn("verify_deploy.py", src)

    def test_the_daemon_managed_embedder_is_brought_back(self):
        """Restarting the daemon kills its llamafile child, and the
        embedder is spawn-on-demand — so nothing restores it until this
        host next asks for an embedding. A LAN client consuming it
        (``daemon_ensure=false``) never can: it does not supervise the
        process, and its recall degrades to ``0 hits``, which reads as
        an empty corpus rather than an outage. Deploy restores what
        deploy took down."""
        src = _src(DEPLOY)
        self.assertIn("_respawn_embedder", src)
        self.assertIn("embedding_ensure", src)

    def test_verification_runs_under_the_hooks_interpreter(self):
        """Verifying with whatever interpreter launched the deploy
        verifies a *different system*. `python3 scripts/deploy.py` ran
        the checks under a stock system Python with no psycopg, which
        reported "0 memories — backend unreachable" against a healthy
        store: the same deploy passed or failed depending on how it was
        invoked."""
        src = _src(DEPLOY)
        self.assertIn("def _hook_python", src)
        self.assertRegex(
            src, r"subprocess\.run\(\[py,",
            "step_verify must run verify_deploy.py with _hook_python(), "
            "not sys.executable",
        )

    def test_the_lsp_daemons_are_stopped_so_they_pick_up_new_code(self):
        """The artifact class that no service loads, again.

        An lsp_engine daemon is a long-lived process holding the Python
        it imported at spawn. No systemd unit owns one, so restarting
        services does not touch it, and it is lazy-spawned per project
        so nothing else ever replaces it. Deploying new code therefore
        left every daemon on the host serving the old code indefinitely
        — reported live on 2026-09-17, where a session restarted *after*
        two deploys still got the staleness banner for a daemon that had
        been up since before them.

        ``reload`` is NOT the fix and must not be substituted: it
        replaces the language servers and re-reads cclsp.json, but the
        daemon process survives, and the process is what holds the stale
        code. Only stopping it works; the next request respawns it.
        """
        src = _src(DEPLOY)
        self.assertIn("_stop_lsp_daemons", src)
        self.assertIn("LspEngineManager", src)
        # Restarting the session does not help and neither does reload,
        # so a deploy that only reloaded would look like it had done the
        # job while changing nothing.
        self.assertNotRegex(
            src, r"lsp_?reload|\.reload\(",
            "deploy must STOP the lsp daemons, not reload them — a "
            "reloaded daemon keeps the Python it already imported",
        )

    def test_the_stop_is_verified_not_merely_acknowledged(self):
        """An ack is not an exit, and the difference shipped a lie.

        The daemon's ``shutdown`` op replies *before* it tears down, so
        the reply reaches the client rather than dying with the process.
        Taking that ack for an outcome, the deploy reported "lsp
        daemons: stopped 2" on 2026-09-17 while one of the two stayed up
        for another half day, still serving the code the deploy had just
        replaced — the step that was supposed to fix the problem is the
        step that reported it fixed.

        So the deploy has to surface what the supervisor now
        distinguishes: which daemons needed a signal, and which would
        not go at all. The second is a failure, because a daemon that
        survives the deploy keeps serving stale code to every session in
        its repository.
        """
        src = _src(DEPLOY)
        self.assertIn("signalled", src,
                      "deploy must report which daemons needed a signal")
        # A survivor has to fail the step. Noting it would put it in the
        # same list as the successes, which is how it was missed.
        self.assertRegex(
            src, r"s\.fail\(\s*f?[\"'][^\"']*lsp daemons",
            "a daemon that would not stop must fail the deploy, not be "
            "noted alongside the ones that did",
        )

    def test_the_verifier_checks_the_lsp_daemons_too(self):
        """Same standard as the embedder: the claim is worth what the
        check behind it is worth."""
        src = _src(VERIFY)
        self.assertIn("def check_lsp_daemons", src)
        self.assertIn("check_lsp_daemons(r)", src)

    def test_the_verifier_checks_the_embedder_too(self):
        """Deploy's claim that it brought the embedder back is worth
        exactly as much as the check that confirms it."""
        src = _src(VERIFY)
        self.assertIn("def check_embedder", src)
        self.assertIn("check_embedder(r)", src)

    def test_the_verifier_runs_a_real_rerank(self):
        """ch-37: the reranker is restarted with the daemon; a caller of a
        silent one keeps its unranked order with no error, so only a
        real /v1/rerank says it is back."""
        src = _src(VERIFY)
        self.assertIn("def check_reranker", src)
        self.assertIn("check_reranker(r)", src)

    def test_the_vendored_episodic_memory_is_built_before_services(self):
        """episodic-memory/ is code no pip install touches: node_modules
        and a native module built for one Node ABI. As an out-of-tree
        checkout nothing deployed, it went 79 commits stale and spent 12
        days unable to load. It must be built before episodic-server is
        restarted onto it."""
        src = _src(DEPLOY)
        self.assertIn("def step_episodic", src)
        self.assertIn("install_vendored", src)
        steps = src[src.index("steps = ["):]
        self.assertLess(steps.index("step_episodic("), steps.index("step_services("))

    def test_the_verifier_checks_episodic_too(self):
        """A dead episodic CLI looked healthy for 12 days; the verifier
        runs it and checks it is the vendored copy."""
        src = _src(VERIFY)
        self.assertIn("def check_episodic", src)
        self.assertIn("check_episodic(r)", src)
        self.assertIn("linked_root", src)

    def test_episodic_embeds_with_the_configured_embedder(self):
        """<superpowers>/embedder.json points episodic-memory at the
        embedder the user configured for memory; nothing else writes it,
        and without it the package silently uses its bundled bge-small."""
        deploy = _src(DEPLOY)
        body = deploy[deploy.index("def step_episodic"):deploy.index("def _shell_backend")]
        self.assertIn("_sync_episodic_embedder(s, dry)", body)
        self.assertIn("ee.sync_file(", body)
        verify = _src(VERIFY)
        self.assertIn("def check_episodic_embedder", verify)
        self.assertIn("check_episodic_embedder(r)", verify)


class TestNetApi(unittest.TestCase):
    """``claude-hooks-api`` (ch-34) is a service on one host per mesh: its
    unit is a template install.py writes only where ``netapi.enabled``;
    deploy restarts it like every unit naming the repo (discovered, not
    listed); verify asks it over its own pinned TLS."""

    def test_the_unit_template_runs_the_shim(self):
        unit = (REPO / "systemd" / "claude-hooks-api.service").read_text()
        self.assertIn("__REPO_PATH__/bin/claude-hooks-api serve", unit)
        self.assertIn("ReadWritePaths=__HOME__/.claude", unit)

    def test_shims_on_both_oses(self):
        self.assertTrue((REPO / "bin" / "claude-hooks-api").is_file())
        self.assertTrue((REPO / "bin" / "claude-hooks-api.cmd").is_file())
        self.assertIn("claude_hooks.netapi.cli",
                      (REPO / "bin" / "claude-hooks-api").read_text())

    def test_install_writes_the_unit_only_when_enabled(self):
        src = _src(REPO / "install.py")
        self.assertIn("def _install_netapi_systemd", src)
        body = src[src.index("def _install_netapi_systemd"):]
        body = body[:body.index("\ndef ")]
        self.assertIn('"netapi"', body)
        self.assertIn("enabled", body)
        main = src[src.index("def main"):]
        self.assertIn("_install_netapi_systemd(", main)

    def test_verify_asks_the_running_server(self):
        verify = _src(VERIFY)
        self.assertIn("def check_netapi", verify)
        main = verify[verify.index("def main"):]
        self.assertIn("check_netapi(r)", main)

    def test_the_example_config_ships_it_off(self):
        import json
        cfg = json.loads((REPO / "config" / "claude-hooks.example.json")
                         .read_text(encoding="utf-8"))
        self.assertIs(cfg["netapi"]["enabled"], False)
        self.assertEqual(cfg["netapi"]["port"], 38097)


class TestCouncilSandboxLauncher(unittest.TestCase):
    """``council-sandbox`` (plan E2) is a native binary no pip install
    touches, and the engine runs it as root. The fork's launcher was
    linked against a glibc newer than this host's and never started; a
    stale or swapped binary here is either the same failure or a root
    compromise. So deploy installs it from a sha256 pin (or a verified
    static local build), before the engine restarts onto it, and the
    verifier runs escape attempts through it."""

    def test_deploy_installs_the_launcher_before_services(self):
        src = _src(DEPLOY)
        self.assertIn("def step_sandbox", src)
        steps = src[src.index("steps = ["):]
        self.assertLess(steps.index("step_sandbox("),
                        steps.index("step_services("))

    def test_deploy_checks_the_pin_and_static_linking(self):
        src = _src(DEPLOY)
        body = src[src.index("def step_sandbox"):]
        body = body[:body.index("\ndef ", 1)]
        self.assertIn("launcher.install", body)
        lib = (REPO / "claude_hooks" / "sandbox" / "launcher.py").read_text(
            encoding="utf-8")
        self.assertIn("sha256", lib)
        self.assertIn("def assert_static", lib)

    def test_the_verifier_smoke_tests_the_launcher(self):
        src = _src(VERIFY)
        self.assertIn("def check_sandbox", src)
        main = src[src.index("def main"):]
        self.assertIn("check_sandbox(r)", main)
        body = src[src.index("def check_sandbox"):]
        body = body[:body.index("\ndef ", 1)]
        self.assertIn("escape_smoke", body)


class TestSecretGate(unittest.TestCase):
    """The commit secret gate lives in .git/hooks, which git never
    tracks: deploy installs it on every host and the verifier fails a
    host where it is missing or cannot run (c2f2caa)."""

    def test_deploy_installs_it_and_verify_checks_it(self):
        body = _src(DEPLOY)
        body = body[body.index("def step_repo"):]
        body = body[:body.index("\ndef ", 1)]
        self.assertIn("secret_scan.install_hook()", body)
        src = _src(VERIFY)
        self.assertIn("def check_secret_gate", src)
        self.assertIn("check_secret_gate(r)", src[src.index("def main"):])

    def test_the_config_and_ignore_file_are_tracked(self):
        import subprocess
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "--error-unmatch",
                              ".gitleaks.toml", ".gitleaksignore",
                              "scripts/secret_scan.py"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


class TestEngineHardening(unittest.TestCase):
    """Plan E8: the engine units get a measured hardening drop-in.
    ``deploy.py`` never re-renders unit files, so the drop-in is its own
    artifact: written before the restart, checked by the verifier, and
    never carrying a property measured to break the council sandbox."""

    def _mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_engine_hardening", REPO / "scripts" / "engine_hardening.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_deploy_writes_it_before_services_and_verify_checks_it(self):
        body = _src(DEPLOY)
        body = body[body.index("def step_sandbox"):]
        body = body[:body.index("\ndef ", 1)]
        self.assertIn("engine_hardening.ensure", body)
        src = _src(VERIFY)
        self.assertIn("def check_engine_hardening", src)
        self.assertIn("check_engine_hardening(r)", src[src.index("def main"):])

    def test_no_refused_property_and_never_strict(self):
        mod = self._mod()
        text = mod.dropin_text()
        keys = [k for k, _ in mod.PROPERTIES]
        for bad in mod.REFUSED:
            self.assertNotIn(bad, keys)
        self.assertNotIn("ProtectSystem=strict", text)
        self.assertIn("ProtectSystem=full", text)
        self.assertTrue(text.splitlines()[3] == "[Service]")

    def test_ensure_writes_once_and_problems_clear(self):
        import tempfile
        from unittest import mock
        mod = self._mod()
        with tempfile.TemporaryDirectory() as d:
            unit = pathlib.Path(d) / mod.UNITS[0]
            unit.write_text("[Service]\n")
            with mock.patch.object(mod, "unit_dirs",
                                   return_value=[(pathlib.Path(d), "user")]), \
                 mock.patch.object(mod.subprocess, "run") as run:
                self.assertEqual(len(mod.problems()), 1)
                self.assertTrue(mod.ensure(dry_run=True)[0].startswith("[dry-run]"))
                self.assertFalse(mod.dropin_path(unit).exists())
                self.assertEqual(len(mod.ensure()), 1)
                self.assertEqual(run.call_args[0][0],
                                 ["systemctl", "--user", "daemon-reload"])
                self.assertEqual(mod.problems(), [])
                self.assertEqual(mod.ensure(), [])        # already fresh
                mod.dropin_path(unit).write_text("[Service]\nX=1\n")
                self.assertEqual(len(mod.problems()), 1)  # stale is caught


class TestEmbedderRespawn(unittest.TestCase):
    """The respawn must be advisory where the embedder isn't ours, and
    blocking where it is."""

    def _step(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_deploy_mod", DEPLOY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, mod.Step("services")

    def test_no_daemon_is_not_a_failure(self):
        mod, s = self._step()
        with patch("claude_hooks.daemon_client.ping", return_value=False):
            mod._respawn_embedder(s)
        self.assertTrue(s.ok)

    def test_unconfigured_manager_is_not_a_failure(self):
        """Most hosts do not run a llamafile at all."""
        mod, s = self._step()
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch("claude_hooks.daemon_client.embedding_ensure",
                   return_value={"available": False, "reason": "not configured"}):
            mod._respawn_embedder(s)
        self.assertTrue(s.ok)

    def test_ready_is_reported_with_its_port(self):
        mod, s = self._step()
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch("claude_hooks.daemon_client.embedding_ensure",
                   return_value={"ready": True, "port": 38092, "spawned": True}):
            mod._respawn_embedder(s)
        self.assertTrue(s.ok)
        self.assertTrue(any("38092" in n for n in s.notes))

    def test_a_configured_embedder_that_wont_start_fails_the_deploy(self):
        """Deploy knocked it over, so deploy owns the failure — deferring
        it to the next recall is how it became invisible in the first
        place."""
        mod, s = self._step()
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch("claude_hooks.daemon_client.embedding_ensure",
                   return_value={"ready": False}):
            mod._respawn_embedder(s)
        self.assertFalse(s.ok)

    def test_a_raising_client_fails_loudly_rather_than_passing_quietly(self):
        mod, s = self._step()
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch("claude_hooks.daemon_client.embedding_ensure",
                   side_effect=OSError("socket gone")):
            mod._respawn_embedder(s)
        self.assertFalse(s.ok)


class TestEmbedderVerification(unittest.TestCase):
    """Counting rows proves the database is reachable and proves nothing
    about recall — every recall embeds its query first."""

    def _verify(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_verify_mod", VERIFY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    class _Prov:
        name = "pgvector"

        def __init__(self, vec, emb):
            self._vec, self._embedder = vec, emb

        def embed_for_store(self, content):
            if isinstance(self._vec, Exception):
                raise self._vec
            return self._vec

    class _Emb:
        url = "http://192.168.178.2:38092/embedding"

    def _run(self, provider):
        mod = self._verify()
        r = mod.Results(quiet=True)
        with patch("claude_hooks.dispatcher.build_providers",
                   return_value=[provider]), \
             patch("claude_hooks.config.load_config", return_value={}):
            mod.check_embedder(r)
        return mod, r

    def test_a_working_embedder_passes_and_names_its_target(self):
        mod, r = self._run(self._Prov([0.1] * 1024, self._Emb()))
        self.assertEqual(r.failed, 0)
        self.assertTrue(any("1024" in d for _, _, d in r.rows))
        self.assertTrue(any("38092" in d for _, _, d in r.rows))

    def test_a_silent_none_is_a_failure(self):
        """``embed_for_store`` soft-fails to None so a store never dies
        on it. For a verifier that silence is the entire finding: recall
        degrades to 0 hits, which looks exactly like an empty corpus."""
        mod, r = self._run(self._Prov(None, self._Emb()))
        self.assertEqual(r.failed, 1)

    def test_a_raising_embedder_is_a_failure(self):
        mod, r = self._run(self._Prov(OSError("connection refused"), self._Emb()))
        self.assertEqual(r.failed, 1)

    def test_server_side_embedding_is_not_a_finding(self):
        """Qdrant and Memory KG embed server-side — there is no local
        embedder to be down, so silence there means nothing."""
        mod, r = self._run(self._Prov(None, None))
        self.assertEqual(r.failed, 0)

    def test_the_probe_runs_before_the_attribute_is_read(self):
        """Providers build their embedder lazily inside _ensure_ready,
        so inspecting first reports 'no embedder' for every provider
        that has one."""
        order = []

        class Lazy(self._Prov):
            def __init__(self):
                self._embedder = None

            def embed_for_store(self, content):
                order.append("probe")
                self._embedder = TestEmbedderVerification._Emb()
                return [0.0] * 8

        mod, r = self._run(Lazy())
        self.assertEqual(order, ["probe"])
        self.assertEqual(r.failed, 0)
        self.assertTrue(any("8-dim" in d for _, _, d in r.rows))


class TestDeployDiscoversRatherThanHardcodes(unittest.TestCase):
    """A hardcoded list is how the *next* artifact gets forgotten."""

    def test_skills_are_globbed_not_listed(self):
        src = _src(DEPLOY)
        self.assertRegex(
            src, r"glob\(\s*[\"']\*/SKILL\.md[\"']\s*\)",
            "deploy.py must glob the skills directory; naming skills "
            "individually means a new one is missed",
        )

    def test_no_skill_is_named_literally_in_the_deploy_logic(self):
        # The docstring may cite the incident by name; the code may not
        # branch on one.
        tree = ast.parse(_src(DEPLOY))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            body = ast.get_source_segment(_src(DEPLOY), node) or ""
            # Strip the function docstring before looking.
            if ast.get_docstring(node):
                body = body.replace(ast.get_docstring(node), "")
            self.assertNotIn(
                "consultants/SKILL", body,
                f"{node.name} hardcodes a specific skill",
            )

    def test_envs_are_discovered(self):
        src = _src(DEPLOY)
        self.assertIn("def _envs_with_package", src)

    def test_units_are_discovered_from_unit_files(self):
        src = _src(DEPLOY)
        self.assertIn("def _repo_units", src)
        self.assertIn(".service", src)

    def test_both_systemd_scopes_are_searched(self):
        # This host splits them: the consultants engine is a --user unit
        # while daemon / proxy / dashboard are system units. Knowing about
        # one scope leaves the other running old code.
        src = _src(DEPLOY)
        self.assertIn("/etc/systemd/system", src)
        self.assertIn("systemd/user", src)
        self.assertIn('"--user"', src)


class TestNoPartialSuccess(unittest.TestCase):
    """A deploy that reports success while one artifact class is behind
    is precisely the failure this replaces."""

    def test_a_failed_step_fails_the_deploy(self):
        src = _src(DEPLOY)
        self.assertIn("DEPLOY FAILED", src)
        self.assertRegex(src, r"failed\s*=\s*\[.*not s\.ok")

    def test_verification_is_skipped_when_a_step_failed(self):
        # Verifying a deploy that did not happen would report a green
        # check on a stale host.
        self.assertIn("SKIPPED (an earlier step failed)", _src(DEPLOY))

    def test_exit_code_is_nonzero_on_failure(self):
        self.assertRegex(_src(DEPLOY), r"DEPLOY FAILED[\s\S]{0,120}return 1")


class TestVerifierCoversTheSameClasses(unittest.TestCase):
    """Deploying and verifying must not disagree about what matters."""

    def test_verifier_checks_skills(self):
        self.assertIn("def check_skills", _src(VERIFY))

    def test_a_stale_skill_is_a_FAIL_not_a_warning(self):
        # WARN would scroll past. This is the exact condition that went
        # unnoticed for ten weeks.
        src = _src(VERIFY)
        block = src[src.index("def check_skills"):]
        block = block[:block.index("def main")]
        self.assertRegex(
            block, r"r\.add\(FAIL,\s*[\"']skills STALE",
            "a stale skill must FAIL verification, not warn",
        )

    def test_verifier_runs_skills_by_default(self):
        src = _src(VERIFY)
        main = src[src.index("def main"):]
        self.assertIn("check_skills(r)", main)

    def test_verifier_still_checks_the_store_and_version(self):
        main = _src(VERIFY)[_src(VERIFY).index("def main"):]
        for fn in ("check_store(r)", "check_version(r)", "check_providers(r)"):
            self.assertIn(fn, main)


class TestTheRoutineIsWrittenDown(unittest.TestCase):
    """The root cause was a habit in an assistant's head. The fix has to
    live somewhere a fresh session reads."""

    def test_claude_md_names_the_deploy_script(self):
        text = (REPO / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn(
            "scripts/deploy.py", text,
            "CLAUDE.md must tell the next session that deploy means "
            "scripts/deploy.py, or the ad-hoc routine comes back",
        )

    def test_claude_md_says_deploy_is_full_deploy(self):
        text = (REPO / "CLAUDE.md").read_text(encoding="utf-8").lower()
        self.assertTrue(
            "full deploy" in text,
            "CLAUDE.md must state that deploy is a full deploy",
        )


def _skill_frontmatter(src: pathlib.Path) -> str | None:
    text = src.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return None
    parts = text.split("---", 2)
    return parts[1] if len(parts) > 2 else None


def _skills() -> list[pathlib.Path]:
    return sorted((REPO / ".claude" / "skills").glob("*/SKILL.md"))


class TestSkillsInRepoAreWellFormed(unittest.TestCase):
    """The frontmatter is the whole interface: without a parseable
    ``name:`` / ``description:`` a skill either never appears in the
    listing, or appears with the wrong description and is therefore
    never chosen. Neither failure says anything at runtime."""

    def test_every_skill_has_frontmatter(self):
        missing = [s.parent.name for s in _skills()
                   if _skill_frontmatter(s) is None]
        self.assertEqual(
            missing, [],
            f"skill(s) without YAML frontmatter: {missing} — without "
            "name:/description: they never appear in the skill listing",
        )

    def test_the_frontmatter_actually_parses_as_yaml(self):
        """Regex-checking ``^name:`` is not enough, and this is why.

        On 2026-08-02 three skills — including ``consultants`` — carried
        a description containing ``": "`` unquoted. That is not a valid
        plain YAML scalar, so the block failed to parse and the
        description silently fell back to the file's H1. The skill still
        listed, with the wrong summary: the one string that decides
        whether the skill gets chosen at all.
        """
        yaml = pytest.importorskip(
            "yaml",
            reason="PyYAML (requirements-dev.txt) is needed to parse "
                   "skill frontmatter; without it this check is blind",
        )
        for src in _skills():
            head = _skill_frontmatter(src)
            self.assertIsNotNone(head, f"{src.parent.name}: no frontmatter")
            try:
                data = yaml.safe_load(head)
            except Exception as e:  # noqa: BLE001 — report which and why
                self.fail(f"{src.parent.name}: frontmatter is not valid "
                          f"YAML ({type(e).__name__}: {e}). A description "
                          "containing ': ' must be quoted.")
            self.assertIsInstance(
                data, dict, f"{src.parent.name}: frontmatter is not a mapping")
            for key in ("name", "description"):
                self.assertTrue(
                    isinstance(data.get(key), str) and data[key].strip(),
                    f"{src.parent.name}: frontmatter has no usable {key}:",
                )

    def test_skill_dir_name_matches_the_declared_name(self):
        # A mismatch installs under one name and is invoked under
        # another — the skill silently never loads.
        for src in _skills():
            head = _skill_frontmatter(src)
            self.assertIsNotNone(head, f"{src.parent.name}: no frontmatter")
            m = re.search(r"^name:\s*(\S+)", head, re.M)
            self.assertIsNotNone(m, f"{src.parent.name}: no name:")
            self.assertEqual(
                m.group(1).strip('"\''), src.parent.name,
                f"{src.parent.name}: frontmatter name is {m.group(1)!r}",
            )


class TestRunningCouncilGate(unittest.TestCase):
    """A deploy must not restart the consultants engine under a running
    council. On 2026-09-29 one did: an xhigh council another session
    was waiting on died mid-run, leaving no result and nothing ``reopen``
    could rebuild — status 404, a transcript.db and nothing else."""

    RUN = [{"sid": "csl-x", "status": "running", "effort": "xhigh",
            "started_at": 0, "question": "q"}]

    def _mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_deploy_gate", DEPLOY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _clear(self, answers, *, wait=0.0, kill=False, suspends=False):
        mod = self._mod()
        s = mod.Step("services")
        seq = iter(answers)
        with patch.object(mod, "_running_councils",
                          side_effect=lambda _e: next(seq)), \
             patch.object(mod, "_consultants_endpoint", return_value="e"), \
             patch.object(mod, "_engine_suspends", return_value=suspends), \
             patch.object(mod.time, "sleep"):
            ok = mod._councils_clear(s, "u", "user", wait, kill, poll=0)
        return ok, s

    def test_the_restart_loop_goes_through_the_gate(self):
        src = _src(DEPLOY)
        body = src[src.index("def step_services"):]
        self.assertLess(body.index("_councils_clear("),
                        body.index('["restart", unit]'))
        self.assertIn("--wait-for-councils", src)
        self.assertIn("--kill-councils", src)

    def test_no_council_running_restarts(self):
        ok, s = self._clear([[]])
        self.assertTrue(ok)
        self.assertTrue(s.ok)

    def test_an_engine_that_does_not_answer_is_restarted(self):
        ok, s = self._clear([None])
        self.assertTrue(ok)
        self.assertTrue(s.ok)

    def test_a_running_council_is_not_killed_and_the_deploy_fails(self):
        ok, s = self._clear([self.RUN])
        self.assertFalse(ok)
        self.assertFalse(s.ok, "an engine left on old code is not a clean deploy")
        self.assertTrue(any("csl-x" in n for n in s.notes))

    def test_waiting_re_asks_until_the_council_finishes(self):
        ok, s = self._clear([self.RUN, self.RUN, []], wait=3600)
        self.assertTrue(ok)
        self.assertTrue(s.ok)

    def test_an_engine_that_suspends_is_restarted_under_a_council(self):
        """Since 2026-10-01 the engine suspends running councils on
        shutdown and the new one resumes them, so the restart loses
        nothing and the deploy goes through."""
        ok, s = self._clear([self.RUN], suspends=True)
        self.assertTrue(ok)
        self.assertTrue(s.ok)
        self.assertTrue(any("resumed" in n and "csl-x" in n for n in s.notes))

    def test_waiting_still_waits_on_a_suspending_engine(self):
        ok, s = self._clear([self.RUN, []], wait=3600, suspends=True)
        self.assertTrue(ok)
        self.assertFalse(any("resumed" in n for n in s.notes))

    def test_kill_councils_restarts_and_says_what_it_killed(self):
        ok, s = self._clear([self.RUN], kill=True)
        self.assertTrue(ok)
        self.assertTrue(any("csl-x" in n for n in s.notes))

    def test_only_running_sessions_count(self):
        mod = self._mod()

        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                import json
                return json.dumps({"open_sessions": [
                    {"sid": "a", "status": "completed"},
                    {"sid": "b", "status": "running"}]}).encode()

        with patch.object(mod.urllib.request, "urlopen", return_value=R()):
            self.assertEqual([c["sid"] for c in mod._running_councils("e")],
                             ["b"])


class TestRelayInstructionsSync(unittest.TestCase):
    """The deploy copies the repo's MAILBOX.md over a stale one, leaves a
    current one alone, and does nothing on a host without a relay."""

    def _mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_deploy_mod", DEPLOY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _run(self, cfg, dry=False):
        mod = self._mod()
        s = mod.Step("skills")
        # Never touch this host's real daemon unit from a test.
        with patch.object(mod, "_load_cfg", return_value=cfg), \
             patch("claude_hooks.mailbox.relay.daemon_unit_paths",
                   return_value=[]):
            mod._sync_relay_instructions(s, dry)
        return s

    def test_no_mailbox_is_not_a_failure(self):
        s = self._run({"hooks": {"mailbox": {"enabled": False}}})
        self.assertTrue(s.ok)

    def test_the_mailbox_alone_gets_the_default_folder(self):
        """The relay is part of the mailbox on every OS: no cloud_relay
        section, and deploy still creates the default folder."""
        from claude_hooks.mailbox import relay
        s = self._run({"hooks": {"mailbox": {"enabled": True}}})
        self.assertTrue(s.ok)
        root = pathlib.Path(relay.default_root())
        self.assertTrue((root / "sessions").is_dir())
        self.assertTrue((root / "MAILBOX.md").is_file())

    def test_stale_is_updated_and_current_is_left(self):
        import tempfile
        src = REPO / "claude_hooks" / "mailbox" / "cloud" / "MAILBOX.md"
        with tempfile.TemporaryDirectory() as d:
            cfg = {"hooks": {"mailbox": {"enabled": True, "cloud_relay": {
                "enabled": True, "root": d}}}}
            target = pathlib.Path(d) / "MAILBOX.md"
            target.write_text("old protocol", encoding="utf-8")
            s = self._run(cfg, dry=True)
            self.assertEqual(target.read_text(encoding="utf-8"), "old protocol")
            s = self._run(cfg)
            self.assertTrue(s.ok)
            self.assertEqual(target.read_bytes(), src.read_bytes())
            mtime = target.stat().st_mtime_ns
            self._run(cfg)
            self.assertEqual(target.stat().st_mtime_ns, mtime)

    def test_an_unwritable_root_fails_the_deploy(self):
        # A folder under a regular file cannot be created on any OS.
        # (``/proc/...`` was used here once; on Windows that is just a
        # writable C:\\proc, and the test created it.)
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            blocker = pathlib.Path(d) / "a-file"
            blocker.write_text("x", encoding="utf-8")
            cfg = {"hooks": {"mailbox": {"enabled": True, "cloud_relay": {
                "enabled": True, "root": str(blocker / "relay")}}}}
            self.assertFalse(self._run(cfg).ok)


class TestUnmanagedDaemonRestart(unittest.TestCase):

    def _mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_deploy_mod", DEPLOY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_a_systemd_daemon_is_left_to_the_unit_loop(self):
        mod = self._mod()
        s = mod.Step("services")
        with patch.object(mod, "_run") as run:
            mod._restart_unmanaged_daemon(
                s, False, [("claude-hooks-daemon.service", "system")])
        run.assert_not_called()

    def test_a_daemon_that_is_not_running_is_skipped(self):
        mod = self._mod()
        s = mod.Step("services")
        with patch("claude_hooks.daemon_client.ping", return_value=False), \
             patch.object(mod, "_run") as run:
            mod._restart_unmanaged_daemon(s, False, [])
        run.assert_not_called()
        self.assertTrue(s.ok)

    def test_a_scheduled_task_daemon_is_restarted(self):
        import subprocess
        mod = self._mod()
        s = mod.Step("services")
        done = subprocess.CompletedProcess([], 0, "", "")
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch.object(mod, "_run", return_value=done) as run, \
             patch.object(mod, "_respawn_embedder") as respawn:
            mod._restart_unmanaged_daemon(s, False, [])
        self.assertIn("claude_hooks.daemon_ctl", run.call_args[0][0])
        self.assertIn("restart", run.call_args[0][0])
        respawn.assert_called_once()
        self.assertTrue(s.ok)

    def test_a_failed_restart_fails_the_deploy(self):
        import subprocess
        mod = self._mod()
        s = mod.Step("services")
        bad = subprocess.CompletedProcess([], 1, "", "task not found")
        with patch("claude_hooks.daemon_client.ping", return_value=True), \
             patch.object(mod, "_run", return_value=bad):
            mod._restart_unmanaged_daemon(s, False, [])
        self.assertFalse(s.ok)


class TestCliWrappersAndHookMatchers(unittest.TestCase):
    """PATH wrappers for bin/* and the matchers of installed hook blocks
    are deployable artifacts: read at session start, silently stale.
    ``claude-hooks-tasks`` existed in the repo and nowhere on PATH, and a
    PostToolUse block on the old matcher never fires for TaskCreate."""

    def _deploy(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_deploy_mod", DEPLOY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_deploy_handles_both(self):
        src = _src(DEPLOY)
        self.assertIn("_sync_cli_and_hook_entries(s, dry)", src)
        self.assertIn("sync_managed_hooks(", src)
        self.assertIn("_install_bin_shim_wrappers(", src)

    def test_verifier_checks_both(self):
        src = _src(VERIFY)
        self.assertIn("def check_cli_and_hooks", src)
        self.assertIn("check_cli_and_hooks(r)", src)
        self.assertIn("def check_tasks", src)
        self.assertIn("check_resources(r)", src)
        self.assertIn("def check_resources", src)
        self.assertTrue((REPO / "bin" / "claude-hooks-res").is_file())
        self.assertTrue((REPO / "bin" / "claude-hooks-res.cmd").is_file())

    def test_stale_matcher_is_reconciled_and_others_left(self):
        sys.path.insert(0, str(REPO))
        try:
            import install
        finally:
            sys.path.pop(0)
        ours = {"type": "command", "command": "/x/bin/claude-hook PostToolUse",
                "_managedBy": install.MANAGED_BY}
        theirs = {"type": "command", "command": "other-tool"}
        settings = {"hooks": {
            "PostToolUse": [
                {"matcher": "Edit|Write|MultiEdit", "hooks": [ours]},
                {"matcher": "Bash", "hooks": [theirs]},
            ]}}
        changes = install.reconcile_hook_matchers(settings)
        want = install.POST_TOOL_USE_TEMPLATE["PostToolUse"][0]["matcher"]
        self.assertIn("TaskCreate", want)
        self.assertEqual(changes, [("PostToolUse", "Edit|Write|MultiEdit",
                                    want)])
        blocks = settings["hooks"]["PostToolUse"]
        self.assertEqual(blocks[0]["matcher"], want)
        self.assertEqual(blocks[1]["matcher"], "Bash")
        # Events the host never installed stay uninstalled.
        self.assertNotIn("PreToolUse", settings["hooks"])
        self.assertEqual(install.reconcile_hook_matchers(settings), [])

    def test_deploy_dry_run_writes_nothing(self):
        mod = self._deploy()
        sys.path.insert(0, str(REPO))
        try:
            import install
        finally:
            sys.path.pop(0)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            sp = pathlib.Path(td) / "settings.json"
            ours = {"type": "command", "command": "/x/bin/claude-hook X",
                    "_managedBy": install.MANAGED_BY}
            import json as _json
            body = _json.dumps({"hooks": {"PostToolUse": [
                {"matcher": "Edit", "hooks": [ours]}]}})
            sp.write_text(body, encoding="utf-8")
            s = mod.Step("skills")
            with patch.object(install, "user_settings_path", return_value=sp), \
                 patch.object(install, "_shim_wrapper_dir",
                              return_value=pathlib.Path(td) / "bin"), \
                 patch.object(mod, "_import_install", return_value=install):
                mod._sync_cli_and_hook_entries(s, True)
            self.assertTrue(s.ok)
            self.assertEqual(sp.read_text(encoding="utf-8"), body)
            self.assertFalse((pathlib.Path(td) / "bin").exists())
            self.assertTrue(any("would set PostToolUse" in n for n in s.notes))
            self.assertTrue(any("would add PATH wrappers" in n
                                for n in s.notes))


class TestReconcileOnlyWidens(unittest.TestCase):
    """The first deploy with reconciliation cut solidpc's match-all
    PreToolUse block to Bash|Edit|Write|MultiEdit, which stops the
    process guard from seeing Monitor calls. A matcher that already
    covers the template is never touched."""

    def _install(self):
        sys.path.insert(0, str(REPO))
        try:
            import install
        finally:
            sys.path.pop(0)
        return install

    def _settings(self, install, event, matcher):
        h = {"type": "command", "command": f"/x/bin/claude-hook {event}",
             "_managedBy": install.MANAGED_BY}
        blk = {"hooks": [h]} if matcher is None else {"matcher": matcher,
                                                     "hooks": [h]}
        return {"hooks": {event: [blk]}}

    def test_match_all_is_left_alone(self):
        install = self._install()
        for m in ("", None):
            s = self._settings(install, "PreToolUse", m)
            self.assertEqual(install.reconcile_hook_matchers(s), [])

    def test_a_superset_is_left_alone(self):
        install = self._install()
        want = install.PRE_TOOL_USE_TEMPLATE["PreToolUse"][0]["matcher"]
        s = self._settings(install, "PreToolUse", want + "|Read")
        self.assertEqual(install.reconcile_hook_matchers(s), [])

    def test_a_narrower_one_is_widened(self):
        install = self._install()
        s = self._settings(install, "PreToolUse", "Bash|Edit|Write|MultiEdit")
        (ev, old, new), = install.reconcile_hook_matchers(s)
        self.assertIn("Monitor", new)
        self.assertIn("Grep", new)

    def test_template_covers_what_the_guard_checks(self):
        install = self._install()
        want = install.PRE_TOOL_USE_TEMPLATE["PreToolUse"][0]["matcher"]
        self.assertTrue({"Bash", "Monitor"} <= set(want.split("|")))
