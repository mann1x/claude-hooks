#!/usr/bin/env python3
"""Does the reranker improve UserPromptSubmit recall on our own prompts?
(ch-37)

For real user prompts taken from the stored turn summaries:
  * the pool: pgvector recall of ``--pool`` hits, ranked by project as the
    hook does (``rank_by_project`` with its defaults), the turn's own
    summary removed;
  * baseline: the pool's first ``--k`` (what the hook injects today,
    HyDE aside);
  * reranked: the reranker's top ``--k`` of the same pool.
A judge model grades every pool passage once (0 unrelated, 1 related,
2 answers / directly useful), so both arms are scored on the same labels.

    python benchmarks/rerank/bench_recall_rerank.py --prompts 40 \\
        --out benchmarks/rerank/results/2026-12-05

Writes ``cases.json`` (prompts, pools, grades, reranker probabilities)
and ``report.md``. ``--regrade`` recomputes the report from cases.json.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

HARNESS = re.compile(r"^\s*(\[not a user message|Tool loaded|<cross-session|"
                     r"<command-|This session is being continued|The user sent a new message|"
                     r"Another Claude session|Caveat:)", re.I)
PROMPT_RX = re.compile(r"## Prompt\n(.*?)(?:\n## |\Z)", re.S)

JUDGE_SYSTEM = (
    "You grade search results for a coding assistant's memory. For the "
    "user's message and each numbered memory, give 2 if the memory answers "
    "the message or is directly useful for acting on it, 1 if it is on the "
    "same topic but not directly useful, 0 if unrelated. Reply with JSON "
    'only: {"grades": {"1": g, "2": g, ...}} with one entry per memory.')


def sample_prompts(provider, n: int, pages: int = 40) -> list[dict]:
    seen, out, by_cwd = set(), [], {}
    for page in range(pages):
        rows = provider.list_memories(limit=200, offset=page * 200)
        if not rows:
            break
        for m in rows:
            if not m.text.startswith("# Turn @"):
                continue
            mm = PROMPT_RX.search(m.text)
            if not mm:
                continue
            p = mm.group(1).strip()
            if (len(p) < 40 or len(p) > 1500 or HARNESS.match(p)
                    or p[:80] in seen):
                continue
            seen.add(p[:80])
            cwd = (m.metadata or {}).get("cwd") or ""
            by_cwd.setdefault(cwd, []).append({"prompt": p, "cwd": cwd})
    # Round-robin across projects so one project does not dominate.
    lists = sorted(by_cwd.values(), key=len, reverse=True)
    while len(out) < n and any(lists):
        for lst in lists:
            if lst and len(out) < n:
                out.append(lst.pop(0))
    return out


def build_pool(provider, case: dict, pool_n: int) -> list[dict]:
    from claude_hooks import recall
    mems = provider.recall(case["prompt"], k=pool_n + 3)
    for m in mems:
        m.source_provider = provider.name
    ranked = recall.rank_by_project(mems, provider,
                                    recall.PROJECT_SCOPE_DEFAULTS,
                                    cwd=case["cwd"])
    own = case["prompt"][:80]
    pool = [m for m in ranked if own not in m.text][:pool_n]
    return [{"text": m.text, "sim": round(1 - float((m.metadata or {}).get(
        "_distance", 1.0)), 4), "cwd": (m.metadata or {}).get("cwd") or ""}
        for m in pool]


def judge(client, model: str, prompt: str, pool: list[dict]) -> dict:
    items = "\n\n".join(f"[{i + 1}] {p['text'][:1200]}" for i, p in enumerate(pool))
    payload = {"model": model, "stream": False, "think": False,
               "format": "json", "options": {"temperature": 0},
               "messages": [{"role": "system", "content": JUDGE_SYSTEM},
                            {"role": "user", "content":
                             f"User message:\n{prompt[:1500]}\n\nMemories:\n{items}"}]}
    for _ in range(3):
        resp = client.chat(payload)
        text = (resp.get("choices") or [{}])[0].get("message", {}).get("content", "")
        try:
            g = json.loads(text[text.index("{"):text.rindex("}") + 1])["grades"]
            grades = {int(k): int(v) for k, v in g.items()}
            if set(grades) >= set(range(1, len(pool) + 1)):
                return {i - 1: grades[i] for i in range(1, len(pool) + 1)}
        except (ValueError, KeyError, TypeError):
            continue
    raise RuntimeError("judge gave no usable grades")


def ndcg(grades: list[int], ideal: list[int], k: int) -> float:
    def dcg(gs):
        return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(gs[:k]))
    best = dcg(sorted(ideal, reverse=True))
    return dcg(grades) / best if best else 0.0


def report(cases: list[dict], k: int) -> str:
    rows = {"baseline": [], "reranked": []}
    floors = [0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5]
    sweep = {f: {"kept": 0, "rel": 0, "rel2": 0} for f in floors}
    total_rel = total_rel2 = 0
    useful = 0
    for c in cases:
        g = c["grades"]
        if not g:
            continue
        allg = [g[str(i)] for i in range(len(c["pool"]))]
        if max(allg) == 0:
            continue
        useful += 1
        base = allg[:k]
        order = sorted(range(len(allg)), key=lambda i: -c["probs"][i])
        rr = [allg[i] for i in order[:k]]
        for name, gs in (("baseline", base), ("reranked", rr)):
            rows[name].append({
                "p": sum(1 for x in gs if x >= 1) / max(1, len(gs)),
                "irrelevant": sum(1 for x in gs if x == 0),
                "has2": any(x == 2 for x in gs),
                "first2": bool(gs) and gs[0] == 2,
                "ndcg": ndcg(gs, allg, k)})
        total_rel += sum(1 for x in allg if x >= 1)
        total_rel2 += sum(1 for x in allg if x == 2)
        for f in floors:
            kept = [allg[i] for i in order[:k] if c["probs"][i] >= f]
            sweep[f]["kept"] += len(kept)
            sweep[f]["rel"] += sum(1 for x in kept if x >= 1)
            sweep[f]["rel2"] += sum(1 for x in kept if x == 2)

    def mean(name, key):
        v = [r[key] for r in rows[name]]
        return sum(v) / len(v) if v else 0.0
    out = ["# Recall rerank bench (ch-37)\n",
           f"{len(cases)} prompts, {useful} with at least one related passage "
           f"in the pool; top {k}; judge grades 0/1/2.\n",
           "| arm | nDCG@k | precision@k | unrelated shown / prompt | "
           "a grade-2 in top k | grade-2 first |",
           "|---|---|---|---|---|---|"]
    for name in rows:
        out.append(f"| {name} | {mean(name, 'ndcg'):.3f} | {mean(name, 'p'):.3f} | "
                   f"{mean(name, 'irrelevant'):.2f} | {mean(name, 'has2'):.0%} | "
                   f"{mean(name, 'first2'):.0%} |")
    out += ["", "Floor on the reranker's probability (reranked top k):", "",
            "| floor | kept / prompt | precision of kept | grade-2 kept |",
            "|---|---|---|---|"]
    for f in floors:
        s = sweep[f]
        out.append(f"| {f} | {s['kept'] / max(1, useful):.2f} | "
                   f"{s['rel'] / max(1, s['kept']):.3f} | {s['rel2']} of {total_rel2} |")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompts", type=int, default=40)
    ap.add_argument("--pool", type=int, default=15)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--judge", default="deepseek-v4.1-flash:cloud")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--out", required=True)
    ap.add_argument("--regrade", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    cases_path = out / "cases.json"
    if not a.regrade:
        from claude_hooks import ollama_upstream, reranker
        from claude_hooks.config import load_config
        from claude_hooks.dispatcher import build_providers
        from claude_hooks.get_advice.chat_client import ChatClient
        cfg = load_config()
        prov = next(p for p in build_providers(cfg) if p.name == "pgvector")
        cases = sample_prompts(prov, a.prompts)
        print(f"{len(cases)} prompts")
        for c in cases:
            c["pool"] = build_pool(prov, c, a.pool)
            probs = []
            for attempt in range(6):   # a backend switch restarts it (~5 s)
                if not c["pool"]:
                    break
                reranker._reset_for_tests()
                probs = reranker.rerank(c["prompt"], [p["text"] for p in c["pool"]],
                                        cfg, timeout=60.0)
                if probs is not None:
                    break
                time.sleep(10)
            if probs is None:
                raise SystemExit("reranker did not answer")
            c["probs"] = [round(x, 4) for x in probs]
        client = ChatClient(ollama_upstream.url(), outage_wait_s=120)

        def grade(c):
            if not c["pool"]:
                return c, {}
            return c, judge(client, a.judge, c["prompt"], c["pool"])
        with cf.ThreadPoolExecutor(a.workers) as ex:
            for n, (c, g) in enumerate(ex.map(grade, cases), 1):
                c["grades"] = {str(i): v for i, v in g.items()}
                print(f"  graded {n}/{len(cases)}", flush=True)
        cases_path.write_text(json.dumps({"judge": a.judge, "pool": a.pool,
                                          "k": a.k, "cases": cases}, indent=1))
    data = json.loads(cases_path.read_text())
    text = report(data["cases"], data["k"])
    (out / "report.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())


def _norm(p: str) -> str:
    return str(p or "").replace("\\", "/").rstrip("/").lower()
