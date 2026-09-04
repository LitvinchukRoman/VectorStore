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
    DEFAULT_COLLECTION, HERE, hybrid_find, qdrant, store_note,
)


def cmd_find(a: argparse.Namespace) -> int:
    hits = hybrid_find(
        a.collection, a.query, limit=a.k, tag=a.tag, env=a.env, source=a.src,
        rerank=not a.no_rerank,
    )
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
        text = (h.get("text") or "").strip().replace("\n", " ")
        snippet = text[:280] + ("…" if len(text) > 280 else "")
        print(f"\n[{i}] score={h['score']:.3f}  {loc}")
        if meta or h.get("tags"):
            print(f"    {meta}  tags: {h.get('tags', [])}")
        print(f"    {snippet}")
    return 0


def cmd_note(a: argparse.Namespace) -> int:
    text = a.text.strip()
    if not text:
        print("empty note", file=sys.stderr)
        return 2
    pid = store_note(text, source=a.source, tags=a.tags, collection=a.collection)
    print(f"stored in '{a.collection}' (id={pid})")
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


def cmd_audit(a: argparse.Namespace) -> int:
    """Report near-duplicate pairs in a collection (default: knowledge).

    Prints pairs with cosine similarity above --threshold so the user can
    merge or delete stale notes. Read-only: nothing is deleted automatically.
    """
    coll = a.collection
    if not qdrant.collection_exists(coll):
        print(f"collection '{coll}' does not exist")
        return 2

    points, offset = [], None
    while True:
        batch, offset = qdrant.scroll(
            coll, limit=256, offset=offset, with_payload=True, with_vectors=["dense"],
        )
        points.extend(batch)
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
    print("Delete a point:  curl -X POST %s/collections/%s/points/delete "
          "-H 'Content-Type: application/json' -d '{\"points\": [<id>]}'"
          % ("http://localhost:6333", coll))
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
    pf.set_defaults(func=cmd_find)

    pn = sub.add_parser("note", help="store a quick note")
    pn.add_argument("text")
    pn.add_argument("--collection", default=DEFAULT_COLLECTION)
    pn.add_argument("--source", default="cli")
    pn.add_argument("--tags", nargs="*", default=[])
    pn.set_defaults(func=cmd_note)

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

    pa = sub.add_parser("audit", help="near-duplicate note report")
    pa.add_argument("--collection", default="knowledge")
    pa.add_argument("--threshold", type=float, default=0.90)
    pa.add_argument("--max-pairs", type=int, default=30)
    pa.set_defaults(func=cmd_audit)

    args = p.parse_args()
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
