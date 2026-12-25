#!/usr/bin/env python3
"""
Convenience CLI for ~/VectorStore.

Subcommands:
    find  <query> [--collection X] [-k N] [--tag T] [--env E] [--src S] [--no-rerank]
    note  "<text>" [--tags ...] [--collection X]
    ls                                                list collections + counts
    drop  <collection> [--yes]                        delete a collection
    watch <path>      [--collection X] [--tags ...]   re-run load.py on changes
    audit [--collection knowledge] [--threshold 0.9]  near-duplicate note report

Usually invoked through the `vs` wrapper:
    vs find "karpenter gpu nodepool" --collection infra --env prod
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

from vstore import (
    DEFAULT_COLLECTION, HERE, hybrid_find, log_query, qdrant,
    require_qdrant, store_note, warmup,
)


def cmd_find(a: argparse.Namespace) -> int:
    timings: dict[str, int] = {}
    hits = hybrid_find(
        a.collection, a.query, limit=a.k, tag=a.tag, env=a.env, source=a.src,
        rerank=not a.no_rerank, include_superseded=a.all, timings=timings,
    )
    log_query(a.query, a.collection, hits, tag=a.tag, env=a.env, source=a.src, via="cli",
              timings=timings, rerank=not a.no_rerank)
    if not hits:
        print("(no results)")
        return 0
    for i, h in enumerate(hits, 1):
        loc = h.get("path") or h.get("source") or ""
        if h.get("chunk") is not None:
            loc = f"{loc}#{h['chunk']}"
        meta = " ".join(
            f"{k}={h[k]}" for k in ("env", "kind") if h.get(k)
        )
        text = (h.get("text") or "").strip()
        snippet = text if a.full else (text.replace("\n", " ")[:280] + ("…" if len(text) > 280 else ""))
        note = f"  id={h['id']}  {h['created_at']} {h['status']}" if "status" in h else ""
        print(f"\n[{i}] score={h['score']:.3f}  {loc}{note}")
        if h.get("verify"):
            print(f"    ⚠ {h['verify']}")
        if meta or h.get("tags"):
            print(f"    {meta}  tags: {h.get('tags', [])}")
        print(f"    {snippet}")
    print(f"\n({timings.get('total', 0) / 1000:.1f}s)")
    return 0


def cmd_note(a: argparse.Namespace) -> int:
    text = a.text.strip()
    if not text:
        print("empty note", file=sys.stderr)
        return 2
    res = store_note(text, source=a.source, tags=a.tags, collection=a.collection,
                     supersedes=a.supersedes, env=a.env, allow_duplicate=a.allow_duplicate)
    if not res.get("stored"):
        print("NOT stored (quality gate): " + "; ".join(res.get("problems", [])), file=sys.stderr)
        for w in res.get("warnings", []):
            print(f"  ⚠ {w}", file=sys.stderr)
        if res.get("duplicate_of"):
            d = res["duplicate_of"]
            print(f"\n{d['text']}\n\n→ merge and re-run with --supersedes {d['id']}, "
                  "or --allow-duplicate if it is a separate fact", file=sys.stderr)
        return 1
    print(f"stored in '{res['collection']}' (id={res['id']})")
    if res.get("superseded"):
        print(f"  superseded: {', '.join(res['superseded'])}")
    for w in res.get("warnings", []):
        print(f"  ⚠ {w}")
    return 0


def cmd_ls(_: argparse.Namespace) -> int:
    cols = qdrant.get_collections().collections
    if not cols:
        print("(no collections)")
        return 0
    print(f"{'NAME':<24} {'POINTS':<10} STATUS")
    for c in sorted(cols, key=lambda c: c.name):
        info = qdrant.get_collection(c.name)
        print(f"{c.name:<24} {info.points_count:<10} {info.status}")
    return 0


def cmd_drop(a: argparse.Namespace) -> int:
    if not a.yes:
        ans = input(f"delete collection '{a.name}'? [y/N] ").strip().lower()
        if ans != "y":
            print("aborted")
            return 1
    qdrant.delete_collection(a.name)
    print(f"deleted '{a.name}'")
    return 0


def cmd_watch(a: argparse.Namespace) -> int:
    """Polling watcher: every `interval` seconds re-runs load.py (incremental)."""
    print(f"watching {a.path} → '{a.collection}' every {a.interval}s. Ctrl+C to stop.")
    while True:
        cmd = [
            "uv", "run", "--project", str(HERE), "python", str(HERE / "load.py"),
            a.path, "--collection", a.collection,
        ]
        if a.tags:
            cmd += ["--tags", *a.tags]
        try:
            subprocess.run(cmd, check=False)
        except KeyboardInterrupt:
            return 0
        time.sleep(a.interval)


def cmd_doctor(a: argparse.Namespace) -> int:
    """Health + state report (see doctor.py)."""
    import doctor
    return doctor.run()


def cmd_log(a: argparse.Namespace) -> int:
    from vslog import cmd_log as show
    return show(a.kind, a.n, a.json, a.trace)


def cmd_retire(a: argparse.Namespace) -> int:
    from vstore import retire_note
    res = retire_note(a.id, a.reason, a.collection)
    print(f"retired {a.id}" if res["retired"] else f"NOT retired: {res['problem']}")
    return 0 if res["retired"] else 1


PATH_RX = r"(?:~|/Users/[\w.]+)/[\w.@+\-/]*[\w]"


def path_exists(x: str) -> bool:
    """True also when the text cut the name short ("~/Library/Application" Support)."""
    p = Path(x).expanduser()
    if p.exists():
        return True
    try:
        return any(c.name.startswith(p.name) for c in p.parent.iterdir())
    except OSError:
        return False


def cmd_stale(a: argparse.Namespace) -> int:
    """Notes that have probably outlived the truth. Report only."""
    import re
    from datetime import date

    from vstore import VOLATILE_RX, age_days, iter_notes

    old, broken = [], []
    for pid, p in iter_notes(a.collection):
        if p.get("status") == "superseded" or p.get("path"):
            continue
        text = p.get("text", "")
        age = age_days(p.get("updated_at") or p.get("created_at"))
        m = VOLATILE_RX.search(text)
        if m and (age is None or age > a.days):
            old.append((9999 if age is None else age, pid, p, text[max(0, m.start() - 50):m.end() + 50]))
        gone = sorted({x for x in re.findall(PATH_RX, text) if not path_exists(x)})
        if gone:
            broken.append((pid, p, gone))

    def head(pid: int, p: dict) -> str:
        return f"  {pid}  {p.get('created_at') or 'undated'}  {p.get('source')}"

    old.sort(key=lambda x: -x[0])
    print(f"TEMPORARY STATE older than {a.days} days: {len(old)} notes ({date.today()})")
    for _, pid, p, ctx in old[:a.max_pairs]:
        print(head(pid, p) + "\n      …" + " ".join(ctx.split()) + "…")
    print(f"\nPATHS THAT NO LONGER EXIST: {len(broken)} notes")
    for pid, p, gone in broken[:a.max_pairs]:
        print(head(pid, p) + "\n      " + ", ".join(gone[:3]))
    print("\nNothing was changed. Fix one:  vs note \"<corrected text>\" --supersedes <id>"
          "   or   vs retire <id> \"<why>\"")
    return 0


def cmd_audit(a: argparse.Namespace) -> int:
    """Report near-duplicate pairs in a collection (default: knowledge).

    Prints pairs with cosine similarity above --threshold so the user can
    merge or delete stale notes. Read-only: nothing is deleted automatically.
    """
    if a.stale:
        return cmd_stale(a)
    coll = a.collection
    if not qdrant.collection_exists(coll):
        print(f"collection '{coll}' does not exist")
        return 2

    points, offset = [], None
    while True:
        batch, offset = qdrant.scroll(
            coll, limit=256, offset=offset, with_payload=True, with_vectors=["dense"],
        )
        points.extend(p for p in batch if (p.payload or {}).get("status") != "superseded")
        if offset is None:
            break

    if len(points) < 2:
        print(f"'{coll}': {len(points)} points, nothing to compare")
        return 0

    import numpy as np

    vecs = np.array([
        p.vector["dense"] if isinstance(p.vector, dict) else p.vector for p in points
    ])
    vecs = vecs / np.linalg.norm(vecs, axis=1, keepdims=True)
    sim = vecs @ vecs.T

    pairs = []
    n = len(points)
    for i in range(n):
        for j in range(i + 1, n):
            if sim[i, j] >= a.threshold:
                pairs.append((float(sim[i, j]), i, j))
    pairs.sort(reverse=True)

    if not pairs:
        print(f"'{coll}': {n} points, no pairs above similarity {a.threshold}")
        return 0

    print(f"'{coll}': {n} points, {len(pairs)} near-duplicate pairs (>= {a.threshold})\n")
    for s, i, j in pairs[:a.max_pairs]:
        for idx in (i, j):
            p = points[idx]
            text = (p.payload or {}).get("text", "").strip().replace("\n", " ")
            src = (p.payload or {}).get("source", "")
            print(f"  [{p.id}] ({src}) {text[:160]}")
        print(f"  similarity={s:.3f}\n")
    print("Merge a pair:  vs note \"<merged text>\" --supersedes <id> <id>")
    return 0


def cmd_warmup(a: argparse.Namespace) -> int:
    """Force-load the local sparse + reranker models (downloads them on first
    run) so the first real query is fast."""
    print("warming sparse (BM25) + reranker models …")
    t = warmup()
    print(f"✓ sparse={t.get('sparse_s')}s  rerank={t.get('rerank_s')}s")
    return 0


def _expect_token(loc: str) -> str:
    """Derive a candidate `expect` substring from a hit location (file stem)."""
    import os
    import re
    if not loc:
        return ""
    base = os.path.basename(str(loc).rstrip("/"))
    base = re.sub(r"\.(md|mdx|rst|py|ts|tsx|js|jsx|yaml|yml|tf|hcl|go|txt|adoc)$", "", base, flags=re.I)
    return base or str(loc)


def cmd_mine(a: argparse.Namespace) -> int:
    """Mine the query log into (1) candidate eval cases from frequent real
    queries and (2) retrieval GAPS (zero-hit queries worth indexing/fixing)."""
    import re
    from collections import defaultdict

    from vslog import read_queries
    recs = read_queries()
    if not recs:
        print("query log is empty: run some searches first (agent qdrant_find, or `vs find …`)")
        return 0

    def norm(q: str) -> str:
        return re.sub(r"\s+", " ", (q or "").strip().lower())

    groups: dict[tuple, list] = defaultdict(list)
    for r in recs:
        groups[(norm(r.get("q", "")), r.get("collection"))].append(r)

    existing = set()
    try:
        import yaml
        cases = yaml.safe_load((HERE / "evalset.yaml").read_text())["cases"]
        existing = {norm(c["query"]) for c in cases}
    except Exception:
        pass

    gaps = [(q, coll, len(rs)) for (q, coll), rs in groups.items()
            if q and all(x.get("n", 0) == 0 for x in rs)]
    cands = []
    for (q, coll), rs in groups.items():
        if not q or len(rs) < a.min_count or q in existing:
            continue
        top_loc = None
        for x in sorted(rs, key=lambda x: x.get("ts", 0), reverse=True):
            if x.get("top"):
                top_loc = x["top"][0].get("loc")
                break
        if not top_loc:
            continue
        cands.append((len(rs), q, coll, _expect_token(top_loc), top_loc))
    cands.sort(reverse=True)

    print(f"query log: {len(recs)} retrievals, {len(groups)} distinct (query,collection)\n")

    if gaps:
        print("# ⚠ retrieval GAPS — zero-hit queries (index the source or fix routing):")
        for q, coll, cnt in sorted(gaps, key=lambda t: -t[2])[:a.max]:
            print(f"#   [{coll}] {q!r}  (x{cnt})")
        print()

    if not cands:
        print(f"# no eval candidates (need >= {a.min_count}x and not already in evalset.yaml)")
        return 0

    print(f"# {len(cands)} eval candidate(s) from real usage (>= {a.min_count}x). Review before adding:")
    blocks = []
    for cnt, q, coll, expect, loc in cands[:a.max]:
        block = (f'  - query: "{q}"\n'
                 f'    collection: {coll}\n'
                 f'    expect: ["{expect}"]   # x{cnt}, top={loc}')
        blocks.append(block)
        print(block)

    if a.append and blocks:
        with open(HERE / "evalset.yaml", "a", encoding="utf-8") as f:
            f.write("\n  # --- mined from query log ---\n" + "\n".join(blocks) + "\n")
        print(f"\n✓ appended {len(blocks)} case(s) to evalset.yaml — review & tighten `expect`")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="vs-cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("find", help="hybrid semantic search")
    pf.add_argument("query")
    pf.add_argument("--collection", default=DEFAULT_COLLECTION)
    pf.add_argument("-k", "--k", type=int, default=5)
    pf.add_argument("--tag", default=None)
    pf.add_argument("--env", default=None, help="dev / stage / prod / ops / global")
    pf.add_argument("--src", default=None, help="filter by source repo label")
    pf.add_argument("--no-rerank", action="store_true")
    pf.add_argument("--full", action="store_true", help="print whole texts")
    pf.add_argument("--all", action="store_true", help="include superseded notes")
    pf.set_defaults(func=cmd_find)

    pn = sub.add_parser("note", help="store a quick note")
    pn.add_argument("text")
    pn.add_argument("--collection", default=DEFAULT_COLLECTION)
    pn.add_argument("--source", default="cli")
    pn.add_argument("--tags", nargs="*", default=[])
    pn.add_argument("--supersedes", nargs="*", default=[], metavar="ID", help="notes this one replaces")
    pn.add_argument("--env", default=None, help="dev / stage / prod / ops / global")
    pn.add_argument("--allow-duplicate", action="store_true")
    pn.set_defaults(func=cmd_note)

    pr = sub.add_parser("retire", help="hide a wrong note that has no replacement")
    pr.add_argument("id")
    pr.add_argument("reason")
    pr.add_argument("--collection", default=DEFAULT_COLLECTION)
    pr.set_defaults(func=cmd_retire)

    plog = sub.add_parser("log", help="what the store has been doing")
    plog.add_argument("kind", nargs="?", default="all",
                      choices=["all", "find", "store", "sync", "backup", "eval", "impact", "maintain", "mcp", "errors"])
    plog.add_argument("-n", type=int, default=20)
    plog.add_argument("--json", action="store_true")
    plog.add_argument("--trace", action="store_true", help="show tracebacks")
    plog.set_defaults(func=cmd_log)

    pl = sub.add_parser("ls", help="list collections")
    pl.set_defaults(func=cmd_ls)

    pd = sub.add_parser("drop", help="delete a collection")
    pd.add_argument("name")
    pd.add_argument("--yes", action="store_true")
    pd.set_defaults(func=cmd_drop)

    pw = sub.add_parser("watch", help="periodic re-ingest of a path")
    pw.add_argument("path")
    pw.add_argument("--collection", default=DEFAULT_COLLECTION)
    pw.add_argument("--tags", nargs="*", default=[])
    pw.add_argument("--interval", type=int, default=60)
    pw.set_defaults(func=cmd_watch)

    pa = sub.add_parser("audit", help="near-duplicate / stale note report")
    pa.add_argument("--collection", default="knowledge")
    pa.add_argument("--threshold", type=float, default=0.90)
    pa.add_argument("--max-pairs", type=int, default=30)
    pa.add_argument("--stale", action="store_true", help="temporary-state notes and broken paths instead")
    pa.add_argument("--days", type=int, default=30, help="with --stale: minimum age")
    pa.set_defaults(func=cmd_audit)

    pdoc = sub.add_parser("doctor", help="health + state report")
    pdoc.set_defaults(func=cmd_doctor)

    pw = sub.add_parser("warmup", help="preload sparse + reranker models")
    pw.set_defaults(func=cmd_warmup)

    pm = sub.add_parser("mine", help="mine query log into eval candidates + gaps")
    pm.add_argument("--min-count", type=int, default=2, help="min occurrences to propose a case")
    pm.add_argument("--max", type=int, default=25, help="max candidates/gaps to print")
    pm.add_argument("--append", action="store_true", help="append candidates to evalset.yaml")
    pm.set_defaults(func=cmd_mine)

    args = p.parse_args()
    # Preflight: fail cleanly instead of dumping a connection-refused traceback.
    # `doctor` reports the down-state itself; `watch` delegates to load.py.
    if args.cmd in {"find", "note", "retire", "ls", "drop", "audit"}:
        require_qdrant(f"vs {args.cmd}")
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
