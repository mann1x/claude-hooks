#!/usr/bin/env python3
"""Write claude_hooks/reranker_probe_reference.json (ch-37): the shipped
reranker's scores for a fixed query and documents, computed on CPU. A GPU
start of the reranker is compared with it (``check_scores``).

    python scripts/make_reranker_reference.py <composite.llamafile> [--port 38194]

Re-run after a reranker model change.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_hooks import reranker_manager as rm  # noqa: E402

QUERY = "How do I move the embedder off the iGPU before a Vulkan benchmark?"
DOCUMENTS = [
    "Run `claude-hooks-daemon-ctl embedder switch cpu --reason <test>` before "
    "any iGPU test and `claude-hooks-daemon-ctl embedder reset` afterwards.",
    "The embedder runs qwen3-embedding-0.6b on solidpc's Radeon iGPU through "
    "Vulkan, checked against a CPU reference after each start.",
    "Resource claims replace mail for shared machines: claim with "
    "claude-hooks-res acquire, release when done.",
    "Boil the pasta in salted water for nine minutes, then toss it with the "
    "sauce and a spoon of the cooking water.",
    "Der Embedder läuft auf der integrierten GPU; vor einem Benchmark auf CPU "
    "umschalten und danach zurücksetzen.",
    "pgvector stores memories with a cosine index; hnsw.ef_search is 100.",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("llamafile")
    ap.add_argument("--port", type=int, default=38194)
    a = ap.parse_args()
    cfg = rm.RerankerConfig(llamafile_path=str(Path(a.llamafile).resolve()), host="127.0.0.1",
                            port=a.port, ctx_size=4096, n_parallel=1,
                            pooling="rank", mode="cpu", keep_alive=False,
                            nice=0, spawn_timeout_seconds=90)
    mgr = rm.RerankerManager(cfg)
    try:
        mgr.ensure_running()
        scores = rm.rerank_raw(f"http://127.0.0.1:{a.port}/v1/rerank",
                               QUERY, DOCUMENTS)
    finally:
        mgr.shutdown()
    out = Path(rm.__file__).with_name("reranker_probe_reference.json")
    out.write_text(json.dumps({
        "model": rm.DEFAULT_MODEL, "backend": "cpu",
        "query": QUERY, "documents": DOCUMENTS,
        "scores": [round(s, 5) for s in scores],
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(out, [round(s, 3) for s in scores])
    return 0


if __name__ == "__main__":
    sys.exit(main())
