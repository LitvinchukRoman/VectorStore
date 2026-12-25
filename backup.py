#!/usr/bin/env python3
"""
Backup / restore of the irreplaceable part of ~/VectorStore: the notes.

Code and docs collections can be re-indexed from disk; `knowledge` cannot.
A backup is one gzipped JSONL file with every note (id + full payload), without
vectors — restore re-embeds them (cents).

    vs backup                      write knowledge-YYYY-MM-DD.jsonl.gz
    vs backup --list               show copies, local and in iCloud
    vs restore <file|latest> --collection knowledge_restore_test

Where: always a local copy in backups/, plus the synced folder (VS_BACKUP_DIR,
default: iCloud Drive/Backups/VectorStore). If iCloud Drive is off the backup
still succeeds locally and `vs doctor` warns; once the folder appears, the next
run copies everything over.

Retention: 14 daily, 8 weekly, 12 monthly. With a working cloud copy only the
3 newest files are kept locally.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import re
import shutil
import sys
from pathlib import Path

from vslog import METRICS, QUERY_DIR, get_state, log_error, log_event, set_state
from vstore import (
    DEFAULT_COLLECTION, EMBED_BATCH, HERE, embed_dense, embed_sparse, ensure_collection,
    iter_batches, qdrant, require_qdrant,
)

LOCAL_DIR = HERE / "backups"
ICLOUD_ROOT = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs"
CLOUD_DIR = Path(os.environ.get("VS_BACKUP_DIR") or ICLOUD_ROOT / "Backups/VectorStore").expanduser()
KEEP_LOCAL = 3
NAME = re.compile(r"^(?P<coll>[\w-]+?)-(?P<date>\d{4}-\d{2}-\d{2})\.jsonl\.gz$")


def cloud_available() -> bool:
    """The synced root must already exist: never fake an iCloud folder with mkdir."""
    root = ICLOUD_ROOT if ICLOUD_ROOT in CLOUD_DIR.parents else CLOUD_DIR.parent
    return root.is_dir() and os.access(root, os.W_OK)


def dump(coll: str) -> list[dict]:
    rows, offset = [], None
    while True:
        batch, offset = qdrant.scroll(coll, limit=500, offset=offset, with_payload=True, with_vectors=False)
        rows += [{"id": p.id, "payload": p.payload} for p in batch]
        if offset is None:
            return rows


def read_rows(p: Path) -> list[dict]:
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_atomic(rows: list[dict], target: Path) -> None:
    tmp = target.with_name("." + target.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if len(read_rows(tmp)) != len(rows):
        tmp.unlink(missing_ok=True)
        raise RuntimeError("verification failed: row count in the file differs")
    os.replace(tmp, target)


def copy_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name("." + dst.name + ".tmp")
    shutil.copyfile(src, tmp)
    if tmp.stat().st_size != src.stat().st_size:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"copy of {src.name} is incomplete")
    os.replace(tmp, dst)


def backups_in(d: Path, coll: str) -> list[tuple[dt.date, Path]]:
    out = []
    for p in d.glob(f"{coll}-*.jsonl.gz") if d.is_dir() else []:
        m = NAME.match(p.name)
        if m and m["coll"] == coll:
            out.append((dt.date.fromisoformat(m["date"]), p))
    return sorted(out, reverse=True)


def to_keep(dates: list[dt.date], daily: int = 14, weekly: int = 8, monthly: int = 12) -> set[dt.date]:
    dates = sorted(set(dates), reverse=True)
    keep = set(dates[:daily])
    for key, n in ((lambda d: d.isocalendar()[:2], weekly), (lambda d: (d.year, d.month), monthly)):
        seen: dict = {}
        for d in dates:  # newest of each week / month
            seen.setdefault(key(d), d)
        keep |= set(list(seen.values())[:n])
    return keep


def prune(d: Path, coll: str, keep_last: int | None = None) -> int:
    items = backups_in(d, coll)
    keep = {x for x, _ in items[:keep_last]} if keep_last else to_keep([x for x, _ in items])
    n = 0
    for date, p in items:
        if date not in keep:
            p.unlink()
            n += 1
    return n


def run_backup(coll: str = DEFAULT_COLLECTION, quiet: bool = False) -> int:
    def say(s: str) -> None:
        if not quiet:
            print(s)

    try:
        rows = dump(coll)
        if not rows:
            raise RuntimeError(f"collection '{coll}' is empty, refusing to write an empty backup")
        prev = get_state().get("backup_notes", 0)
        shrunk = prev and len(rows) < prev * 0.8
        LOCAL_DIR.mkdir(exist_ok=True)
        name = f"{coll}-{dt.date.today().isoformat()}.jsonl.gz"
        local = LOCAL_DIR / name
        write_atomic(rows, local)
        say(f"✓ {len(rows)} notes → {local} ({local.stat().st_size / 1024:.0f} KB, verified)")

        cloud, cloud_err = False, None
        if cloud_available():
            try:
                for _, p in backups_in(LOCAL_DIR, coll):  # also catches up after iCloud was off
                    dst = CLOUD_DIR / p.name
                    if p == local or not dst.exists():
                        copy_atomic(p, dst)
                for p in sorted(QUERY_DIR.glob("*.jsonl*")) if QUERY_DIR.exists() else []:
                    if p.suffix != ".tmp":
                        copy_atomic(p, CLOUD_DIR / "query" / p.name)
                if METRICS.exists():
                    copy_atomic(METRICS, CLOUD_DIR / "metrics-history.jsonl")
                cloud = True
                say(f"✓ copied to {CLOUD_DIR}")
            except Exception as e:  # noqa: BLE001 — local copy is already safe
                cloud_err = f"{type(e).__name__}: {e}"
                log_error("backup.cloud", e)
        else:
            cloud_err = "synced folder is missing (iCloud Drive is off)"
        if cloud_err:
            print(f"⚠ only a LOCAL copy: {cloud_err}\n  expected: {CLOUD_DIR}", file=sys.stderr)
        if shrunk:
            print(f"⚠ note count dropped {prev} → {len(rows)}; old backups are NOT pruned this time",
                  file=sys.stderr)

        pruned = 0
        if not shrunk:
            pruned = prune(LOCAL_DIR, coll, KEEP_LOCAL if cloud else None)
            if cloud:
                pruned += prune(CLOUD_DIR, coll)
        log_event("backup", ok=not cloud_err, notes=len(rows), file=name,
                  kb=round(local.stat().st_size / 1024), cloud=cloud, cloud_error=cloud_err, pruned=pruned)
        import time
        set_state(backup_ts=time.time(), backup_notes=len(rows), backup_cloud=cloud, backup_error=cloud_err)
        return 0
    except Exception as e:  # noqa: BLE001
        log_error("backup", e)
        print(f"✗ backup failed: {e}", file=sys.stderr)
        return 1


def cmd_restore(a: argparse.Namespace) -> int:
    from qdrant_client.models import PointStruct

    if a.file == "latest":
        items = backups_in(LOCAL_DIR, DEFAULT_COLLECTION) + backups_in(CLOUD_DIR, DEFAULT_COLLECTION)
        if not items:
            print("no backups found", file=sys.stderr)
            return 2
        path = max(items)[1]
    else:
        path = Path(a.file).expanduser()
    rows = read_rows(path)
    exists = qdrant.collection_exists(a.collection)
    have: set = set()
    if exists:
        have = {r["id"] for r in dump(a.collection)}
        if have and not a.missing_only and not a.yes:
            print(f"'{a.collection}' already has {len(have)} points. Use --missing-only to add only absent "
                  f"notes, or --yes to overwrite notes with the same id.", file=sys.stderr)
            return 2
    ensure_collection(a.collection)
    todo = [r for r in rows if not (a.missing_only and r["id"] in have)]
    print(f"{path.name}: {len(rows)} notes, restoring {len(todo)} → '{a.collection}'")
    done = 0
    for batch in iter_batches(todo, EMBED_BATCH):
        texts = [r["payload"]["text"] for r in batch]
        pts = [PointStruct(id=r["id"], vector={"dense": d, "sparse": s}, payload=r["payload"])
               for r, d, s in zip(batch, embed_dense(texts), embed_sparse(texts))]
        qdrant.upsert(a.collection, points=pts, wait=True)
        done += len(pts)
        print(f"  {done}/{len(todo)}")
    n = qdrant.count(a.collection, exact=True).count
    log_event("backup", op="restore", file=path.name, collection=a.collection, restored=done, total=n)
    print(f"✓ '{a.collection}' now has {n} points")
    return 0


def cmd_list() -> int:
    for label, d in (("local", LOCAL_DIR), ("cloud", CLOUD_DIR)):
        items = backups_in(d, DEFAULT_COLLECTION)
        print(f"{label}: {d}  ({len(items)} copies)")
        for date, p in items:
            print(f"  {date}  {p.stat().st_size / 1024:.0f} KB")
    if not cloud_available():
        print("⚠ iCloud Drive folder is missing — turn on iCloud Drive in System Settings")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="vs backup")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--list", action="store_true")
    b.add_argument("--quiet", action="store_true")
    r = sub.add_parser("restore")
    r.add_argument("file", help="path to a backup, or 'latest'")
    r.add_argument("--collection", required=True)
    r.add_argument("--missing-only", action="store_true", help="add only notes that are absent")
    r.add_argument("--yes", action="store_true", help="overwrite notes with the same id")
    a = ap.parse_args()
    if a.cmd == "backup" and a.list:
        return cmd_list()
    require_qdrant(f"vs {a.cmd}")
    return run_backup(quiet=a.quiet) if a.cmd == "backup" else cmd_restore(a)


if __name__ == "__main__":
    sys.exit(main())
