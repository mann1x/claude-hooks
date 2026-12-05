#!/usr/bin/env python3
"""Does the reranker pick recorded decisions better than the cosine floor?
(ch-37, after ch-36)

For real user prompts of one project (default backup_models, the one with
the most decision lines):
  * pool: the project's decisions above ``decision_rerank_min_score``
    (0.45), at most 12 (``similar_decisions``);
  * cosine arm: what ``decision_hits`` shows today, the top
    ``decision_k`` (3) at or above 0.56;
  * reranked arm: the reranker's top 3 of the pool above a floor.
The judge grades each pool decision once (2 settles or directly bears on
the message, 1 same topic, 0 unrelated); both arms use those labels.

    python benchmarks/rerank/bench_decision_rerank.py --prompts 40 \\
        --out benchmarks/rerank/results/2026-12-05-decisions
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_recall_rerank as base  # noqa: E402

DEFAULT_ROOT = "/srv/dev-disk-by-uuid-f8b1803e-334f-4f4b-af3b-f802bb6883c5/backup_models"
JUDGE_SYSTEM = (
    "You grade recorded project decisions for a coding assistant. For the "
    "user's message and each numbered decision, give 2 if the decision "
    "settles something the message is about or must be respected when "
    "acting on it, 1 if it is on the same topic but does not bear on it, 0 "
    "if unrelated. Reply with JSON only: "
    '{"grades": {"1": g, "2": g, ...}} with one entry per decision.')


def report(cases: list[dict], k: int) -> str:
    floors = [0.0, 0.05, 0.1, 0.2, 0.3]
    arms = {"cosine >= 0.56": lambda c: [i for i, p in enumerate(c["pool"])
                                         if p["sim"] >= 0.56][:k]}
    for f in floors:
        arms[f"rerank floor {f}"] = (lambda f: lambda c: [
            i for i in sorted(range(len(c["pool"])), key=lambda i: -c["probs"][i])
            if c["probs"][i] >= f][:k])(f)
    total2 = sum(sum(1 for v in c["grades"].values() if v == 2) for c in cases)
    out = ["# Decision rerank bench (ch-37)\n",
           f"{len(cases)} prompts, {sum(1 for c in cases if c['pool'])} with a "
           f"non-empty pool; {total2} grade-2 decisions in all pools; top {k}.\n",
           "| arm | shown / prompt | precision (>=1) | grade-2 shown | unrelated shown |",
           "|---|---|---|---|---|"]
    for name, pick in arms.items():
        shown = rel = g2 = zero = 0
        for c in cases:
            for i in pick(c):
                g = c["grades"][str(i)]
                shown += 1
                rel += g >= 1
                g2 += g == 2
                zero += g == 0
        out.append(f"| {name} | {shown / max(1, len(cases)):.2f} | "
                   f"{rel / max(1, shown):.3f} | {g2} of {total2} | {zero} |")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--prompts", type=int, default=40)
    ap.add_argument("--k", type=int, default=3)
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
        from claude_hooks.tasks import service_for
        cfg = load_config()
        prov = next(p for p in build_providers(cfg) if p.name == "pgvector")
        svc = service_for(prov, cwd=a.root)
        cases = [c for c in base.sample_prompts(prov, a.prompts * 8)
                 if base._norm(c["cwd"]) == base._norm(a.root)][:a.prompts]
        print(f"{len(cases)} prompts from {a.root}")
        for c in cases:
            vec = svc.embedder(c["prompt"][:2000])
            hits = svc.index.similar_decisions(vec, svc.embed_model,
                                               project=svc.project, k=12)
            c["pool"] = [{"sim": round(s, 4), "task_id": r["task_id"],
                          "text": f"{r['task_id']}: {r['text']}"}
                         for s, r in hits if s >= 0.45]
            probs = []
            for _ in range(6):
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
        base.JUDGE_SYSTEM = JUDGE_SYSTEM

        def grade(c):
            return c, (base.judge(client, a.judge, c["prompt"], c["pool"])
                       if c["pool"] else {})
        with cf.ThreadPoolExecutor(a.workers) as ex:
            for n, (c, g) in enumerate(ex.map(grade, cases), 1):
                c["grades"] = {str(i): v for i, v in g.items()}
                print(f"  graded {n}/{len(cases)}", flush=True)
        cases_path.write_text(json.dumps({"judge": a.judge, "k": a.k,
                                          "cases": cases}, indent=1))
    data = json.loads(cases_path.read_text())
    text = report(data["cases"], data["k"])
    (out / "report.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
