"""The reranker beside the embedder (ch-37): manager, probe check, client,
daemon wiring. No process is spawned here; the live check is
``scripts/make_reranker_reference.py`` plus ``verify_deploy``."""
from __future__ import annotations

import time

import pytest

from claude_hooks import rerank_limits, reranker, reranker_manager as rm
from claude_hooks.embedding_manager import EmbeddingConfig, EmbeddingManager


@pytest.fixture(autouse=True)
def _fresh_client(monkeypatch):
    reranker._reset_for_tests()
    # No server probes in tests: an unknown window cuts nothing.
    monkeypatch.setattr(rerank_limits, "limits_for",
                        lambda base, model, **kw: rerank_limits.Limits())
    yield
    reranker._reset_for_tests()


def _serve(monkeypatch, fake, used=0):
    """Stand in for the server: ``fake(url, q, docs, timeout, model)``
    gives logits; ``used`` the reported prompt tokens."""
    monkeypatch.setattr(reranker, "rerank_call",
                        lambda *a, **k: (fake(*a, **k), used))


def _embedder(tmp_path, **kw) -> EmbeddingManager:
    cfg = EmbeddingConfig(llamafile_path=str(tmp_path / "x.llamafile"),
                          override_path=str(tmp_path / "override.json"), **kw)
    (tmp_path / "x.llamafile").write_bytes(b"MZ")
    return EmbeddingManager(cfg)


def _reranker(tmp_path, follow=None, **kw) -> rm.RerankerManager:
    (tmp_path / "x.llamafile").write_bytes(b"MZ")
    cfg = rm.RerankerConfig(llamafile_path=str(tmp_path / "x.llamafile"),
                            port=38093, ctx_size=4096, n_parallel=1,
                            pooling="rank", **kw)
    return rm.RerankerManager(cfg, follow=follow)


class TestCommand:
    def test_runs_the_reranker_from_the_composite(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu")
        cmd = m._build_cmd()
        i = cmd.index("-m")
        assert cmd[i + 1] == rm.DEFAULT_MODEL
        assert "--reranking" in cmd
        assert cmd[cmd.index("--pooling") + 1] == "rank"
        assert cmd[cmd.index("--port") + 1] == "38093"
        assert cmd[cmd.index("--alias") + 1] == rm.DEFAULT_ALIAS
        assert cmd[-2:] == ["--gpu", "disable"]

    def test_a_path_model_is_passed_as_a_path(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu", model="~/models/bge.gguf")
        assert m._build_cmd()[m._build_cmd().index("-m") + 1].endswith(
            "/models/bge.gguf")

    def test_batch_holds_a_whole_pair(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu")
        cmd = m._build_cmd()
        assert cmd[cmd.index("-ub") + 1] == cmd[cmd.index("-b") + 1] == "4096"

    def test_default_window_is_the_models(self):
        assert rm.config_from_dict({"reranker": {"enabled": True}}).ctx_size == 1024

    def test_ctx_is_per_slot(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu")
        m.cfg.n_parallel = 2
        assert m._build_cmd()[m._build_cmd().index("--ctx-size") + 1] == "8192"

    def test_no_llamafile_is_a_clear_error(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu")
        m.cfg.llamafile_path = ""
        with pytest.raises(RuntimeError, match="composite"):
            m._build_cmd()


class TestFollowsTheEmbedder:
    def test_backend_is_the_embedders(self, tmp_path):
        e = _embedder(tmp_path, mode="vulkan", device="RENOIR")
        m = _reranker(tmp_path, follow=e, mode="cpu")
        assert m.backend()["mode"] == "vulkan"
        e.override = {"mode": "cpu", "reason": "iGPU test"}
        assert m.backend()["mode"] == "cpu"
        assert m._gpu_flags() == ["--gpu", "disable"]

    def test_has_no_override_of_its_own(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu")
        assert m.override is None
        assert m.switch("cpu")["ok"] is False

    def test_config_takes_the_backend_from_embedding(self):
        cfg = {"embedding": {"enabled": True, "llamafile_path": "/x.llamafile",
                             "mode": "vulkan", "device": "RENOIR",
                             "vulkan_icd": "/icd.json", "host": "0.0.0.0"},
               "reranker": {"enabled": True}}
        c = rm.config_from_dict(cfg)
        assert (c.llamafile_path, c.mode, c.device, c.vulkan_icd) == (
            "/x.llamafile", "vulkan", "RENOIR", "/icd.json")
        assert (c.port, c.host, c.ctx_size, c.keep_alive) == (
            38093, "0.0.0.0", 1024, True)
        assert c.control_port == 0


class TestProbe:
    REF = {"query": "q", "documents": ["a", "b"], "scores": [1.0, -3.0]}

    def test_close_scores_pass(self):
        ok, detail = rm.check_scores(
            "u", self.REF, rerank=lambda u, q, d, timeout: [1.02, -2.97])
        assert ok, detail

    def test_far_scores_fail(self):
        ok, detail = rm.check_scores(
            "u", self.REF, rerank=lambda u, q, d, timeout: [-1.0, -3.0])
        assert not ok and "differ" in detail

    def test_a_failed_request_fails(self):
        def boom(*a, **k):
            raise OSError("refused")
        assert rm.check_scores("u", self.REF, rerank=boom)[0] is False

    def test_shipped_reference_matches_the_shipped_model(self):
        ref = rm.load_reference()
        assert ref and ref["model"] == rm.DEFAULT_MODEL
        assert len(ref["scores"]) == len(ref["documents"])

    def test_gpu_failure_falls_back(self, tmp_path, monkeypatch):
        m = _reranker(tmp_path, mode="vulkan")
        monkeypatch.setattr(rm, "check_scores", lambda *a, **k: (False, "bad"))
        assert m._backend_verified() is False
        assert m.gpu_offload_failed and m._effective_mode() == "cpu"

    def test_cpu_is_not_checked(self, tmp_path, monkeypatch):
        m = _reranker(tmp_path, mode="cpu")
        monkeypatch.setattr(rm, "check_scores", lambda *a, **k: (False, "bad"))
        assert m._backend_verified() is True


class TestKeepAlive:
    def test_kept_alive_is_never_reaped_for_idleness(self, tmp_path):
        m = _reranker(tmp_path, mode="cpu", keep_alive=True,
                      idle_timeout_seconds=1)
        m.last_activity_at = time.time() - 100
        assert m.maybe_reap() is False

    def test_kept_alive_is_restarted_after_it_exits(self, tmp_path, monkeypatch):
        m = _reranker(tmp_path, mode="cpu", keep_alive=True)
        m._started_once = True
        calls = []
        monkeypatch.setattr(m, "ensure_running", lambda: calls.append(1) or {})
        m.maybe_reap()
        assert calls == [1]

    def test_never_started_is_not_restarted(self, tmp_path, monkeypatch):
        m = _reranker(tmp_path, mode="cpu", keep_alive=True)
        monkeypatch.setattr(m, "ensure_running",
                            lambda: pytest.fail("started"))
        m.maybe_reap()


class TestScores:
    def test_logistic(self):
        assert rm.logistic(0) == 0.5
        assert rm.logistic(1.0374) == pytest.approx(0.7383, abs=1e-3)
        assert rm.logistic(-1e6) == 0.0


ON = {"reranker": {"enabled": True, "url": "http://solidpc:38093",
                   "timeout": 1.0}}


class TestClient:
    def test_off_is_none(self):
        assert reranker.rerank("q", ["a"], {}) is None

    def test_probabilities_in_document_order(self, monkeypatch):
        seen = {}

        def fake(url, q, docs, timeout, model):
            seen.update(url=url, docs=docs, model=model)
            return [-3.0, 1.0]
        _serve(monkeypatch, fake)
        probs = reranker.rerank("q", ["x" * 5000, "b"], ON)
        assert probs[1] > 0.7 > probs[0]
        assert seen["url"] == "http://solidpc:38093/v1/rerank"
        assert len(seen["docs"][0]) == 5000          # unknown window: no cut
        assert seen["model"] == rm.DEFAULT_ALIAS

    def test_a_too_long_pair_teaches_the_window(self, monkeypatch):
        import io
        import urllib.error
        sent = []

        def fake(url, q, docs, timeout, model):
            sent.append(len(q) + len(docs[0]))
            if len(sent) == 1:
                raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(
                    b'{"error":{"type":"exceed_context_size_error",'
                    b'"n_prompt_tokens":2400,"n_ctx":1024}}'))
            return [1.0]
        _serve(monkeypatch, fake)
        assert reranker.rerank("q " * 20, ["word " * 2000], ON) is not None
        # the second pair fits 1024 tokens at the ratio the refusal showed
        ratio = sent[0] / 2400
        assert sent[1] <= (1024 - rerank_limits.OVERHEAD_TOKENS) * ratio
        assert reranker.available(ON)

    def test_failure_cools_down(self, monkeypatch):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise OSError("refused")
        _serve(monkeypatch, boom)
        assert reranker.rerank("q", ["a"], ON) is None
        assert reranker.rerank("q", ["a"], ON) is None
        assert calls == [1]
        assert not reranker.available(ON)

    def test_order_keeps_top_k_above_the_floor(self, monkeypatch):
        _serve(monkeypatch, lambda *a, **k: [-4.0, 1.0, 0.0])
        out = reranker.order("q", ["a", "b", "c"], str, ON, k=2, floor=0.1)
        assert [i for i, _ in out] == ["b", "c"]

    def test_order_none_keeps_the_callers_order(self):
        assert reranker.order("q", ["a"], str, {}) is None

    def test_local_url(self):
        assert reranker.url_of({"host": "0.0.0.0", "port": 38093}) == \
            "http://127.0.0.1:38093"


class TestDaemon:
    def test_alone_it_has_its_own_backend(self):
        from claude_hooks import daemon
        m = daemon._build_reranker_manager(
            {"reranker": {"enabled": True, "llamafile_path": "/r.llamafile",
                          "mode": "vulkan", "device": "RENOIR"}}, None)
        assert m.follow is None
        assert (m.cfg.llamafile_path, m.backend()["mode"],
                m.backend()["device"]) == ("/r.llamafile", "vulkan", "RENOIR")

    def test_another_hosts_reranker_is_not_run_here(self, tmp_path):
        from claude_hooks import daemon
        assert daemon._build_reranker_manager(
            {"reranker": {"enabled": True, "url": "http://solidpc:38093"}},
            _embedder(tmp_path)) is None

    def test_disabled_is_none(self, tmp_path):
        from claude_hooks import daemon
        assert daemon._build_reranker_manager({}, _embedder(tmp_path)) is None

    def test_enabled_follows_the_embedder(self, tmp_path):
        from claude_hooks import daemon
        e = _embedder(tmp_path, mode="cpu")
        m = daemon._build_reranker_manager(
            {"embedding": {"enabled": True, "mode": "cpu",
                           "llamafile_path": e.cfg.llamafile_path},
             "reranker": {"enabled": True}}, e)
        assert isinstance(m, rm.RerankerManager) and m.follow is e

    def test_a_switch_moves_the_reranker(self, tmp_path):
        from claude_hooks.daemon import DaemonServer

        class Stub:
            def refollow(self, **kw):
                return {"ok": True, "restarted": True}
        srv = DaemonServer.__new__(DaemonServer)
        srv.reranker_manager = Stub()
        out = srv.refollow_reranker({"ok": True, "changed": True}, {})
        assert out["reranker"]["restarted"] is True
        same = srv.refollow_reranker({"ok": False, "changed": False}, {})
        assert "reranker" not in same


# ----- callers (ch-37 integration) -------------------------------------


from types import SimpleNamespace  # noqa: E402

from claude_hooks import recall  # noqa: E402
from claude_hooks.providers.base import Memory  # noqa: E402


def _mem(text, sim):
    return Memory(text=text, metadata={"_distance": 1.0 - sim})


def _fake_logits(scores: dict):
    """rerank_raw stand-in: a logit per document by keyword."""
    def fake(url, q, docs, timeout, model):
        return [next((v for kw, v in scores.items() if kw in d), -5.0)
                for d in docs]
    return fake


class TestRecallRerank:
    def test_off_by_default(self):
        assert recall.rerank_settings({}, ON)["enabled"] is False

    def test_needs_the_reranker_on(self):
        assert recall.rerank_settings({"rerank": True}, {})["enabled"] is False
        assert recall.rerank_settings({"rerank": True}, ON)["enabled"] is True

    def test_pool_is_reordered_and_cut_to_k(self, monkeypatch):
        _serve(monkeypatch, _fake_logits(
            {"embedder reset": 1.0, "vulkan": 0.0}))
        pool = [_mem("pasta recipe", 0.70), _mem("vulkan device list", 0.66),
                _mem("embedder reset restarts it", 0.60)]
        out = recall.rerank_pool("restart the embedder", pool, 2,
                                 {"floor": 0.05}, ON)
        assert [m.text for m in out] == ["embedder reset restarts it",
                                         "vulkan device list"]
        assert out[0].metadata["_rerank"] > out[1].metadata["_rerank"]

    def test_silent_reranker_keeps_the_pool_order(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("down")
        _serve(monkeypatch, boom)
        pool = [_mem("a", 0.7), _mem("b", 0.6), _mem("c", 0.58)]
        assert [m.text for m in recall.rerank_pool("q", pool, 2, {"floor": 0}, ON)] \
            == ["a", "b"]

    def test_recall_end_to_end_reranks_the_pool(self, monkeypatch):
        _serve(monkeypatch, _fake_logits(
            {"embedder reset": 1.0}))
        mems = [_mem(f"note {i}", 0.80 - i * 0.01) for i in range(10)] + \
            [_mem("embedder reset restarts it", 0.60)]
        asked = {}

        class P:
            name = "pgvector"
            display_name = "pgvector"
            vector_distance = "cosine"

            def recall(self, q, k):
                asked["k"] = k
                return [Memory(text=m.text, metadata=dict(m.metadata)) for m in mems[:k]]
        cfg = {**ON, "providers": {"pgvector": {"recall_k": 3}},
               "hooks": {"user_prompt_submit": {"rerank": {"enabled": True,
                                                           "pool": 12}}}}
        out = recall.run_recall("how do I restart the embedder", providers=[P()], config=cfg,
                                hook_name="user_prompt_submit", cwd="/x")
        assert asked["k"] >= 12
        body = out if isinstance(out, str) else str(out)
        assert "embedder reset restarts it" in body


class TestDecisionRerank:
    def _svc(self, hits):
        return SimpleNamespace(
            index=SimpleNamespace(similar_decisions=lambda vec, model, project, k: hits[:k]),
            embed_model="m", project="p")

    S = {"decision_k": 2, "decision_min_score": 0.56, "decision_rerank": True,
         "decision_rerank_pool": 12, "decision_rerank_min_score": 0.45,
         "decision_rerank_floor": 0.1}

    def test_reranked_from_a_wider_pool(self, monkeypatch):
        from claude_hooks.tasks import hook as th
        _serve(monkeypatch, _fake_logits(
            {"imatrix": 1.0, "ladder": -1.0}))
        hits = [(0.60, {"task_id": "bm-1", "ts": "", "text": "gpu fan curve"}),
                (0.50, {"task_id": "bm-9", "ts": "", "text": "owner: imatrix = AC"}),
                (0.47, {"task_id": "bm-3", "ts": "", "text": "ladder of 22 tiers"}),
                (0.40, {"task_id": "bm-4", "ts": "", "text": "imatrix below floor"})]
        out = th.decision_hits(self._svc(hits), [1.0], self.S,
                               query="which imatrix", config=ON)
        assert [o.split()[1].rstrip(":") for o in out] == ["bm-9", "bm-3"]

    def test_without_reranker_the_cosine_floor_applies(self):
        from claude_hooks.tasks import hook as th
        hits = [(0.60, {"task_id": "bm-1", "ts": "", "text": "a"}),
                (0.50, {"task_id": "bm-9", "ts": "", "text": "b"})]
        out = th.decision_hits(self._svc(hits), [1.0], self.S,
                               query="q", config={})
        assert [o.split()[1].rstrip(":") for o in out] == ["bm-1"]
