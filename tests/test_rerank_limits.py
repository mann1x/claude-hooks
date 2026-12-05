"""Reranker input limits learned from the server (ch-37, ollama #2598):
the window, the text density, the per-pair budget, and what a refusal
teaches. No network: the server's answers are stand-ins."""
from __future__ import annotations

import pytest

from claude_hooks import rerank_limits as rl


@pytest.fixture(autouse=True)
def _clean():
    rl.reset_for_tests()
    yield
    rl.reset_for_tests()


def server(**answers):
    """``get(url, timeout)`` answering by path suffix."""
    def get(url, timeout):
        for path, ans in answers.items():
            if url.endswith("/" + path.replace("_", "/")):
                return ans
        return None
    return get


OPENCOTI = server(
    props={"default_generation_settings": {"n_ctx": 1024}},
    v1_models={"data": [{"id": "jina-reranker-v2",
                         "meta": {"n_ctx_train": 1024, "n_ctx": 1024}}]})


class TestWindow:
    def test_llama_cpp_props_and_models(self):
        assert rl.stated_window("http://h", "jina-reranker-v2", get=OPENCOTI) == 1024

    def test_smallest_wins_batch_included(self):
        get = server(props={"default_generation_settings": {
            "n_ctx": 8192, "n_ubatch": 512}})
        assert rl.stated_window("http://h", "m", get=get) == 512

    def test_trained_window_by_alias(self):
        get = server(v1_models={"data": [
            {"id": "a", "meta": {"n_ctx_train": 8192}},
            {"id": "b", "aliases": ["qwen3-rr"], "meta": {"n_ctx_train": 32768}}]})
        assert rl.stated_window("http://h", "qwen3-rr", get=get) == 32768

    def test_tei_info(self):
        get = server(info={"max_input_length": 512})
        assert rl.stated_window("http://h", "m", get=get) == 512

    def test_hosted_states_nothing(self):
        assert rl.stated_window("http://h", "m", get=server()) is None


class TestBudget:
    def test_measured_ratio_and_cache(self):
        calls = []

        def post(url, body, timeout):
            calls.append(url)
            return {"tokens": list(range(len(body["content"]) // 3))}
        a = rl.limits_for("http://h/", "jina", get=OPENCOTI, post=post)
        b = rl.limits_for("http://h", "jina", get=OPENCOTI, post=post)
        assert a is b and len(calls) == 1
        assert a.window == 1024 and a.chars_per_token == pytest.approx(3.0, 0.02)

    def test_pair_fits_and_query_takes_a_quarter_at_most(self):
        lim = rl.Limits(window=1024, chars_per_token=2.8, measured=True)
        budget = lim.pair_chars()
        assert budget == int((1024 - rl.OVERHEAD_TOKENS) * 2.8 * rl.SAFETY)
        q, docs = rl.fit(lim, "q" * 5000, ["word " * 2000, "short"])
        assert len(q) <= budget * rl.QUERY_SHARE
        assert len(q) + len(docs[0]) <= budget
        assert docs[1] == "short"

    def test_a_short_query_leaves_room_to_the_document(self):
        lim = rl.Limits(window=1024, chars_per_token=2.8, measured=True)
        q, docs = rl.fit(lim, "which backend", ["x" * 9000])
        assert len(docs[0]) == lim.pair_chars() - len(q)

    def test_cut_at_a_word_boundary(self):
        assert rl._cut("alpha beta gamma delta", 18) == "alpha beta gamma"

    def test_unknown_window_cuts_nothing(self):
        q, docs = rl.fit(rl.Limits(), "q" * 900, ["d" * 90000])
        assert len(docs[0]) == 90000

    def test_denser_answers_lower_the_ratio(self):
        lim = rl.Limits(chars_per_token=3.0, measured=True)
        lim.note_usage(2000, 1000)
        assert lim.chars_per_token == 2.0
        lim.note_usage(3000, 1000)
        assert lim.chars_per_token == 2.0


class TestRefusals:
    BODY_400 = ('{"error":{"code":400,"message":"input (1051 tokens) is larger than '
                'the max context size (1024 tokens). skipping","type":'
                '"exceed_context_size_error","n_prompt_tokens":1051,"n_ctx":1024}}')
    BODY_500 = ('{"error":{"code":500,"message":"input (1253 tokens) is too large to '
                'process. increase the physical batch size (current batch size: 1024)"}}')

    def test_recognised(self):
        assert rl.is_size_refusal(400, self.BODY_400)
        assert rl.is_size_refusal(500, self.BODY_500)
        assert not rl.is_size_refusal(500, '{"error":"model crashed"}')
        assert not rl.is_size_refusal(404, self.BODY_400)

    def test_learns_window_and_ratio(self):
        lim = rl.Limits(chars_per_token=4.0)
        rl.learn_refusal(lim, self.BODY_400, 2247)
        assert lim.window == 1024
        assert lim.chars_per_token == pytest.approx(2247 / 1051)

    def test_batch_size_refusal(self):
        lim = rl.Limits()
        rl.learn_refusal(lim, self.BODY_500, 3000)
        assert lim.window == 1024

    def test_refused_again_at_the_same_size_cuts_the_ratio(self):
        lim = rl.Limits(window=1024, chars_per_token=2.0, measured=True)
        rl.learn_refusal(lim, '{"n_ctx":1024}', 0)
        rl.learn_refusal(lim, '{"n_ctx":1024}', 0)
        assert lim.chars_per_token == pytest.approx(1.5)

    def test_nothing_named_halves_the_longest_pair(self):
        lim = rl.Limits(chars_per_token=2.5)
        rl.learn_refusal(lim, "context too large", 5000)
        assert lim.window == 1000
