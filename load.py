#!/usr/bin/env python3
"""
Bulk ingester for ~/VectorStore — incremental, hybrid (dense+sparse).

Walks a file or directory, splits files into logical-unit chunks (HCL blocks,
YAML documents, markdown/asciidoc sections; token windows otherwise), prepends
a contextual header ([source | path | env | kind]) to every chunk, embeds with
OpenAI (dense) + BM25 (sparse), and upserts into Qdrant.

Incremental behaviour (per collection+source manifest in .manifests/):
  - unchanged file (same md5, same chunker version) -> skipped, zero API calls
  - changed file with fewer chunks                  -> tail point ids deleted
  - file deleted from disk                          -> all its points deleted
  - --full                                          -> re-embed everything

Examples:
    vs load ~/WebstormProjects/infrastructure --collection infra --tags terraform eks
    vs load ~/WebstormProjects/services --collection services-meta \\
        --include "README*" "Dockerfile*" "*.yaml" "*.yml"
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

from qdrant_client.models import PointIdsList, PointStruct

from vstore import (
    DELETE_BATCH, DEFAULT_COLLECTION, DIM, EMBED_BATCH, MANIFEST_DIR, MODEL,
    UPSERT_BATCH, build_chunks, embed_dense, embed_sparse, ensure_collection,
    iter_batches, qdrant, stable_id,
)

# Bump when chunking / header / payload logic changes: forces re-embed on next run.
CHUNKER_VERSION = 2

EXTENSIONS = {
    ".md", ".markdown", ".txt", ".rst", ".adoc", ".asciidoc",
    ".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".rb", ".php",
    ".sh", ".bash", ".zsh",
    ".tf", ".hcl", ".tm.hcl",
    ".yaml", ".yml", ".json", ".toml", ".ini",
    ".sql",
    ".dockerfile", ".env.example",
}

# Hard ignores applied everywhere, even inside git repos. `.terraform` holds
# vendored module clones (which carry their own .git, defeating check-ignore).
ALWAYS_IGNORE_DIRS = {
    ".git", "qdrant_storage", "node_modules", "__pycache__",
    ".terraform", ".terragrunt-cache",
    # bundler output; committed in GitHub Actions repos but pure noise
    "dist",
}
# Fallback ignores for paths NOT under a git repo (git-tracked trees use
# `git check-ignore` instead, so a legitimately tracked `build/` dir survives).
FALLBACK_IGNORE_DIRS = {
    "build", ".venv", "venv", ".next", ".nuxt", ".cache", "target",
    ".idea", ".vscode",
}
# Lock files and other tracked-but-noise files.
IGNORE_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock",
    "poetry.lock", "cargo.lock", "go.sum", "composer.lock", "gemfile.lock",
}


def is_hard_ignored(p: Path) -> bool:
    return any(part in ALWAYS_IGNORE_DIRS for part in p.parts) or p.name.lower() in IGNORE_FILES


def looks_minified(text: str) -> bool:
    """Bundled/minified JS/CSS: enormous lines carry no retrievable signal."""
    head = text[:20000]
    lines = head.splitlines() or [""]
    return max(len(l) for l in lines) > 2000


@lru_cache(maxsize=4096)
def _git_root(directory: str) -> str | None:
    """Nearest ancestor (incl. self) containing .git, or None."""
    d = Path(directory)
    for candidate in (d, *d.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return None


def _filter_gitignored(files: list[Path]) -> list[Path]:
    """Drop files that git considers ignored; apply fallback dirs elsewhere."""
    by_repo: dict[str | None, list[Path]] = {}
    for f in files:
        by_repo.setdefault(_git_root(str(f.parent)), []).append(f)

    kept: list[Path] = []
    for repo, group in by_repo.items():
        if repo is None:
            kept.extend(
                f for f in group
                if not any(part in FALLBACK_IGNORE_DIRS for part in f.parts)
            )
            continue
        rels = [str(f.relative_to(repo)) for f in group]
        try:
            proc = subprocess.run(
                ["git", "-C", repo, "check-ignore", "--stdin", "-z"],
                input="\0".join(rels), capture_output=True, text=True,
            )
            ignored = set(proc.stdout.split("\0")) if proc.stdout else set()
        except Exception:
            ignored = set()
        kept.extend(f for f, rel in zip(group, rels) if rel not in ignored)
    return kept


def looks_textual(p: Path) -> bool:
    suffix = p.suffix.lower()
    if suffix in EXTENSIONS:
        return True
    if "".join(p.suffixes).lower() in EXTENSIONS:
        return True
    if p.name.lower() in {"dockerfile", "makefile", "readme"}:
        return True
    return False


def matches_include(p: Path, patterns: list[str]) -> bool:
    if not patterns:
        return True
    return any(fnmatch.fnmatch(p.name, pat) for pat in patterns)


def collect_files(root: Path, since_days: float | None, include: list[str]) -> list[Path]:
    if root.is_file():
        return [root]
    cutoff = time.time() - since_days * 86400 if since_days else None
    found: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file() or is_hard_ignored(p) or not looks_textual(p):
            continue
        if not matches_include(p, include):
            continue
        if cutoff is not None and p.stat().st_mtime < cutoff:
            continue
        found.append(p)
    return _filter_gitignored(found)


# ---------------------------------------------------------------------------
# manifest: {path: {"md5": str, "n_chunks": int, "mtime": float, "v": int}}
# ---------------------------------------------------------------------------

def manifest_path(collection: str, source: str) -> Path:
    safe = f"{collection}--{source}".replace("/", "_")
    return MANIFEST_DIR / f"{safe}.json"


def load_manifest(collection: str, source: str) -> dict:
    mp = manifest_path(collection, source)
    if mp.exists():
        try:
            return json.loads(mp.read_text())
        except Exception:
            return {}
    return {}


def save_manifest(collection: str, source: str, manifest: dict) -> None:
    MANIFEST_DIR.mkdir(exist_ok=True)
    manifest_path(collection, source).write_text(json.dumps(manifest, indent=0, sort_keys=True))


def delete_points(collection: str, ids: list[int]) -> None:
    for batch in iter_batches(ids, DELETE_BATCH):
        qdrant.delete(collection, points_selector=PointIdsList(points=batch))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="File or directory to ingest")
    ap.add_argument("--collection", default=DEFAULT_COLLECTION)
    ap.add_argument("--source", default=None, help="Override 'source' label (default: top-level dir name)")
    ap.add_argument("--tags", nargs="*", default=[], help="Tags attached to every chunk")
    ap.add_argument("--since", type=float, default=None, help="Only files modified within last N days")
    ap.add_argument("--include", nargs="*", default=[], help="Only files whose name matches one of these globs")
    ap.add_argument("--max-tokens", type=int, default=400)
    ap.add_argument("--overlap", type=int, default=50)
    ap.add_argument("--full", action="store_true", help="Ignore manifest, re-embed everything")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = Path(args.path).expanduser().resolve()
    if not root.exists():
        print(f"path not found: {root}", file=sys.stderr)
        return 2

    source = args.source or root.name
    coll = args.collection

    print(f"→ collection={coll}  model={MODEL}  dim={DIM}  chunker=v{CHUNKER_VERSION}")
    print(f"→ root={root}  source={source}  tags={args.tags}")

    ensure_collection(coll)

    manifest = {} if args.full else load_manifest(coll, source)
    new_manifest: dict = {}

    files = collect_files(root, args.since, args.include)
    print(f"→ files on disk: {len(files)}")

    to_embed: list[dict] = []   # payload dicts (text carries contextual header)
    stale_ids: list[int] = []
    skipped = changed = 0

    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except Exception as e:
            print(f"  skip {f}: {e}", file=sys.stderr)
            continue
        if looks_minified(text):
            continue
        path_key = str(f)
        md5 = hashlib.md5(text.encode("utf-8")).hexdigest()
        prev = manifest.get(path_key)

        if prev and prev.get("md5") == md5 and prev.get("v") == CHUNKER_VERSION:
            new_manifest[path_key] = prev
            skipped += 1
            continue

        payloads = build_chunks(text, f, root, source, args.tags, args.max_tokens, args.overlap)
        entry = {"md5": md5, "n_chunks": len(payloads), "mtime": f.stat().st_mtime, "v": CHUNKER_VERSION}

        if prev:
            changed += 1
            if prev.get("n_chunks", 0) > len(payloads):
                stale_ids += [
                    stable_id(coll, path_key, str(i))
                    for i in range(len(payloads), prev["n_chunks"])
                ]

        to_embed.extend(payloads)
        new_manifest[path_key] = entry

    # files in the manifest but not collected this time -> delete their points
    # (file deleted from disk OR no longer eligible, e.g. newly ignored).
    # Only on full scans; partial scans (--since / --include) carry entries over.
    deleted_files = 0
    if args.since is None and not args.include:
        seen = set(new_manifest)
        for path_key, prev in manifest.items():
            if path_key in seen:
                continue
            stale_ids += [
                stable_id(coll, path_key, str(i))
                for i in range(prev.get("n_chunks", 0))
            ]
            deleted_files += 1
    else:
        for path_key, prev in manifest.items():
            new_manifest.setdefault(path_key, prev)

    new_files = len({p["path"] for p in to_embed}) - changed
    print(f"→ unchanged: {skipped}  changed: {changed}  new: {new_files}  deleted: {deleted_files}")
    print(f"→ chunks to embed: {len(to_embed)}  stale points to delete: {len(stale_ids)}")

    if args.dry_run:
        return 0

    if stale_ids:
        delete_points(coll, stale_ids)
        print(f"  deleted {len(stale_ids)} stale points")

    points: list[PointStruct] = []
    for batch in iter_batches(to_embed, EMBED_BATCH):
        texts = [p["text"] for p in batch]
        dense_vecs = embed_dense(texts)
        sparse_vecs = embed_sparse(texts)
        for dense, sparse, payload in zip(dense_vecs, sparse_vecs, batch):
            pid = stable_id(coll, payload["path"], str(payload["chunk"]))
            points.append(PointStruct(id=pid, vector={"dense": dense, "sparse": sparse}, payload=payload))
        print(f"  embedded {len(points)}/{len(to_embed)}")

    for batch in iter_batches(points, UPSERT_BATCH):
        qdrant.upsert(coll, points=batch)

    save_manifest(coll, source, new_manifest)
    print(f"✓ upserted {len(points)} points → '{coll}'  (manifest: {manifest_path(coll, source).name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
