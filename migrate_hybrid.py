#!/usr/bin/env python3
"""One-off: migrate a collection from the legacy unnamed-vector schema to the
hybrid schema (named dense + sparse BM25), preserving ids and payloads.

Dense vectors are re-embedded from payload text (cheap for note collections);
sparse vectors are computed locally. Intended for `knowledge`, whose content
is not reproducible from disk.

Usage: uv run --project ~/VectorStore python migrate_hybrid.py knowledge
"""
from __future__ import annotations

import sys

from qdrant_client.models import PointStruct

from vstore import (
    EMBED_BATCH, embed_dense, embed_sparse, ensure_collection, iter_batches, qdrant,
)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    coll = sys.argv[1]
    if not qdrant.collection_exists(coll):
        print(f"collection '{coll}' does not exist")
        return 2

    info = qdrant.get_collection(coll)
    if isinstance(info.config.params.vectors, dict):
        print(f"'{coll}' is already hybrid, nothing to do")
        return 0

    points, offset = [], None
    while True:
        batch, offset = qdrant.scroll(coll, limit=256, offset=offset, with_payload=True)
        points.extend(batch)
        if offset is None:
            break
    print(f"→ '{coll}': {len(points)} points to migrate")

    tmp = f"{coll}__hybrid_tmp"
    if qdrant.collection_exists(tmp):
        qdrant.delete_collection(tmp)
    ensure_collection(tmp)

    migrated = 0
    for batch in iter_batches(points, EMBED_BATCH):
        texts = [(p.payload or {}).get("text", "") for p in batch]
        dense_vecs = embed_dense(texts)
        sparse_vecs = embed_sparse(texts)
        new_points = [
            PointStruct(id=p.id, vector={"dense": d, "sparse": s}, payload=p.payload)
            for p, d, s in zip(batch, dense_vecs, sparse_vecs)
        ]
        qdrant.upsert(tmp, points=new_points)
        migrated += len(new_points)
        print(f"  migrated {migrated}/{len(points)}")

    tmp_count = qdrant.get_collection(tmp).points_count
    if tmp_count != len(points):
        print(f"count mismatch: tmp has {tmp_count}, expected {len(points)} — aborting, '{coll}' untouched")
        return 1

    qdrant.delete_collection(coll)
    ensure_collection(coll)
    # copy tmp -> coll with vectors
    offset = None
    while True:
        batch, offset = qdrant.scroll(tmp, limit=256, offset=offset, with_payload=True, with_vectors=True)
        qdrant.upsert(coll, points=[
            PointStruct(id=p.id, vector=p.vector, payload=p.payload) for p in batch
        ])
        if offset is None:
            break
    qdrant.delete_collection(tmp)
    print(f"✓ '{coll}' migrated to hybrid schema ({len(points)} points)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
