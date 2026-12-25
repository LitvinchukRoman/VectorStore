#!/usr/bin/env python3
"""
`vs eval` — how good is the search? Runs fixed queries with known answers.

Cases:
  evalset.yaml             code and docs collections, matched by path substring (`expect`)
  evalset.knowledge.yaml   notes, matched by note id (`expect_id`, `also_ok`); private
                           types: real (from the query log), generated, generated-deep
                           (the fact sits after character 1000), stale (`older_id` is
                           an outdated note that must not rank above the current one)

Metrics: recall@1, recall@5, MRR (1/rank of the first correct hit), nDCG@5,
fresh (stale cases where the current note wins), latency p50/p95.
`score` = nDCG@5 weighted by how often each collection is really queried.

Every full run is appended to metrics/history.jsonl together with its config.

  vs eval                      full run
  vs eval --compare            full run + diff against the previous one; exit 1 if
                               knowledge recall@5 dropped by more than 2 points
  vs eval --only knowledge     one collection (not used for comparisons)
  vs eval --history            print past runs, no searches
  RERANK_TOP_N=20 vs eval --label n20     try another configuration
"""
from __future__ import annotations

import argparse
import collections
import math
import sys
import time

import yaml

from vslog import append_metric, log_event, read_metrics, read_queries, set_state

K = 5
MAX_DROP = 0.02


def load_cases() -> list[dict]:
    from vstore import HERE
    out = []
    for name in ("evalset.yaml", "evalset.knowledge.yaml"):
        p = HERE / name
        if p.exists():
            for c in yaml.safe_load(p.read_text())["cases"]:
                out.append({"type": "path", **c})
    return out


def is_right(hit: dict, case: dict) -> bool:
    if case.get("expect_id"):
        return hit["id"] == case["expect_id"] or hit["id"] in case.get("also_ok", [])
    hay = " ".join(str(hit.get(k) or "") for k in ("path", "rel_path", "source")).lower()
    return any(e.lower() in hay for e in case["expect"])


def score_case(hits: list[dict], case: dict) -> dict:
    """rank (1-based or None) and, for stale cases, whether the current note won."""
    rank = next((i for i, h in enumerate(hits[:K], 1) if is_right(h, case)), None)
    res = {"rank": rank}
    if case.get("older_id"):
        new = next((i for i, h in enumerate(hits[:K], 1) if h["id"] == case["expect_id"]), None)
        old = next((i for i, h in enumerate(hits[:K], 1) if h["id"] == case["older_id"]), None)
        res["fresh"] = new is not None and (old is None or new < old)
    return res


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0


def aggregate(rows: list[dict]) -> dict:
    n = len(rows)
    ranks = [r["rank"] for r in rows]
    out = {"n": n,
           "recall1": round(sum(r == 1 for r in ranks) / n, 3),
           "recall5": round(sum(r is not None for r in ranks) / n, 3),
           "mrr": round(sum(1 / r for r in ranks if r) / n, 3),
           "ndcg5": round(sum(1 / math.log2(r + 1) for r in ranks if r) / n, 3)}
    fresh = [r["fresh"] for r in rows if "fresh" in r]
    if fresh:
        out["fresh"] = round(sum(fresh) / len(fresh), 3)
    ms = [r["ms"] for r in rows if r.get("ms") is not None]
    if ms:
        out["p50_s"], out["p95_s"] = round(pct(ms, .5) / 1000, 2), round(pct(ms, .95) / 1000, 2)
    return out


def groups_of(rows: list[dict]) -> dict[str, dict]:
    by = collections.defaultdict(list)
    for r in rows:
        by["all"].append(r)
        by[r["collection"]].append(r)
        if r["type"] != "path":
            by[f"knowledge/{r['type']}"].append(r)
        else:
            by["code+docs"].append(r)
    return {k: aggregate(v) for k, v in by.items()}


def usage_score(groups: dict[str, dict]) -> float:
    share = collections.Counter(q.get("collection") for q in read_queries() if q.get("via") == "mcp")
    share = {c: n for c, n in share.items() if c in groups}
    total = sum(share.values())
    return round(sum(groups[c]["ndcg5"] * n for c, n in share.items()) / total, 3) if total else 0.0


COLS = ("n", "recall1", "recall5", "mrr", "ndcg5", "fresh", "p50_s", "p95_s")


def show(groups: dict[str, dict], prev: dict[str, dict] | None = None) -> None:
    main_rows = ["all", "knowledge", "knowledge/real", "knowledge/generated", "knowledge/generated-deep",
                 "knowledge/stale", "code+docs"]
    names = [g for g in main_rows if g in groups] + sorted(g for g in groups if g not in main_rows)
    print(f"\n{'':<26}" + "".join(f"{c:>16}" if prev else f"{c:>9}" for c in COLS))
    for g in names:
        line = f"{g:<26}"
        for c in COLS:
            v = groups[g].get(c)
            cell = "-" if v is None else str(v)
            if prev:
                p = (prev.get(g) or {}).get(c)
                if v is not None and p is not None and c != "n" and v != p:
                    cell += f" ({v - p:+.3f})" if c in ("recall1", "recall5", "mrr", "ndcg5", "fresh") else f" ({v - p:+.1f})"
                line += f"{cell:>16}"
            else:
                line += f"{cell:>9}"
        print(line)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="only this collection")
    ap.add_argument("--type", help="only this case type (real, generated, generated-deep, stale, path)")
    ap.add_argument("--no-rerank", action="store_true")
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("--against", help="compare with the last run that has this label")
    ap.add_argument("--label")
    ap.add_argument("--history", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every case, not only misses")
    a = ap.parse_args()

    past = [m for m in read_metrics("eval") if m.get("full")]
    if a.history:
        for m in past:
            k = m["groups"].get("knowledge", {})
            print(f"{m['at']}  score {m['score']}  knowledge recall@5 {k.get('recall5')} mrr {k.get('mrr')} "
                  f"p50 {k.get('p50_s')}s  {m.get('label') or ''}  [{m['config']}]")
        return 0

    from vstore import hybrid_find, require_qdrant, rerank_config, warmup
    require_qdrant("vs eval")
    cases = [c for c in load_cases()
             if (not a.only or c["collection"] == a.only) and (not a.type or c["type"] == a.type)]
    if not cases:
        print("no cases selected")
        return 2
    full = not a.only and not a.type
    config = "off" if a.no_rerank else rerank_config()
    print(f"{len(cases)} cases, rerank: {config}")
    warmup()

    rows, t0 = [], time.time()
    for i, c in enumerate(cases, 1):
        t: dict[str, int] = {}
        hits = hybrid_find(c["collection"], c["query"], limit=K, tag=c.get("tag"), env=c.get("env"),
                           source=c.get("src"), rerank=not a.no_rerank, timings=t)
        r = score_case(hits, c)
        rows.append({"collection": c["collection"], "type": c["type"], "ms": t.get("total"), **r})
        stale = r.get("fresh") is False
        if a.verbose or r["rank"] is None or stale:
            mark = "OLD WINS" if stale else "MISS" if r["rank"] is None else f"@{r['rank']}"
            print(f"  {mark:<9}[{c['collection']}/{c['type']}] {c['query']}")
        elif sys.stdout.isatty():
            print(f"  {i}/{len(cases)}", end="\r")

    groups = groups_of(rows)
    score = usage_score(groups)
    base = None
    if a.compare or a.against:
        pool = [m for m in past if not a.against or m.get("label") == a.against]
        base = pool[-1] if pool else None
        if base:
            print(f"\ncompared with {base['at']} {base.get('label') or ''} [{base['config']}]")
        else:
            print("\nnothing to compare with yet")
    show(groups, base and base["groups"])
    print(f"\nscore (weighted by real usage): {score}" + (f"  was {base['score']}" if base else "")
          + f"   [{time.time() - t0:.0f}s]")

    append_metric("eval", label=a.label, full=full, config=config, score=score, groups=groups)
    log_event("eval", config=config, label=a.label, score=score, cases=len(cases),
              recall5=groups["all"]["recall5"], secs=round(time.time() - t0))
    if full:
        set_state(eval_ts=time.time())
    if base and "knowledge" in groups and "knowledge" in base["groups"]:
        drop = base["groups"]["knowledge"]["recall5"] - groups["knowledge"]["recall5"]
        if drop > MAX_DROP:
            print(f"✗ knowledge recall@5 dropped by {drop:.3f}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
