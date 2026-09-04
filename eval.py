#!/usr/bin/env python3
"""
Retrieval quality harness for ~/VectorStore.

Reads evalset.yaml, runs each query through the same hybrid_find() path the
MCP server uses, and reports recall@K (hit = any expected substring found in
the path/source/rel_path of any top-K hit) plus MRR.

Run it before/after every retrieval change (model, chunking, fusion, rerank):
    vs eval
    vs eval --k 3
    vs eval --no-rerank        # isolate the contribution of the reranker
    vs eval --only infra       # single collection

Exit code 0 if recall@K >= --min-recall (default 0.8), 1 otherwise.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import yaml

from vstore import HERE, hybrid_find


def hit_rank(hits: list[dict], expect: list[str]) -> int | None:
    """1-based rank of the first hit matching any expected substring."""
    for rank, h in enumerate(hits, 1):
        haystack = " ".join(
            str(h.get(k) or "") for k in ("path", "rel_path", "source")
        ).lower()
        if any(e.lower() in haystack for e in expect):
            return rank
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--no-rerank", action="store_true")
    ap.add_argument("--only", default=None, help="Only cases for this collection")
    ap.add_argument("--min-recall", type=float, default=0.8)
    ap.add_argument("--evalset", default=str(HERE / "evalset.yaml"))
    args = ap.parse_args()

    cases = yaml.safe_load(Path(args.evalset).read_text())["cases"]
    if args.only:
        cases = [c for c in cases if c["collection"] == args.only]
    if not cases:
        print("no cases selected")
        return 2

    hits_at_k = 0
    rr_sum = 0.0
    failures = []
    t0 = time.time()

    for c in cases:
        hits = hybrid_find(
            c["collection"],
            c["query"],
            limit=args.k,
            tag=c.get("tag"),
            env=c.get("env"),
            source=c.get("src"),
            rerank=not args.no_rerank,
        )
        rank = hit_rank(hits, c["expect"])
        if rank:
            hits_at_k += 1
            rr_sum += 1.0 / rank
            mark = f"✓ @{rank}"
        else:
            failures.append((c, hits))
            mark = "✗"
        print(f"  {mark:<5} [{c['collection']}] {c['query']}")

    n = len(cases)
    recall = hits_at_k / n
    mrr = rr_sum / n
    print(f"\nrecall@{args.k}: {hits_at_k}/{n} = {recall:.2f}   MRR: {mrr:.3f}   "
          f"({time.time() - t0:.1f}s, rerank={'off' if args.no_rerank else 'on'})")

    if failures:
        print("\nfailures:")
        for c, hits in failures:
            print(f"  [{c['collection']}] {c['query']}  expected: {c['expect']}")
            for h in hits[:3]:
                print(f"      got: {h.get('rel_path') or h.get('path') or h.get('source')}")

    return 0 if recall >= args.min_recall else 1


if __name__ == "__main__":
    sys.exit(main())
