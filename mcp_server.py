#!/usr/bin/env python3
"""
MCP server: Qdrant hybrid search (dense OpenAI + sparse BM25) with reranking.

Tools exposed to MCP clients (Cursor, Claude Desktop, ...):

  - qdrant_find:   hybrid search (RRF fusion) -> cross-encoder rerank -> top-K.
                   Supports structured filters: tag, env, source.
                   Every note comes back with its id, date, age and status.
  - qdrant_store:  embed `content` (dense + sparse) and upsert it into Qdrant.
                   Can replace older notes (`supersedes`), blocks near-duplicates.
  - qdrant_retire: hide a wrong/obsolete note that has no replacement.
  - qdrant_list_collections: list collections with point counts.

Run standalone (for local debugging):
    uv run --project ~/VectorStore python ~/VectorStore/mcp_server.py
"""
from __future__ import annotations

import functools
from typing import Any, Callable

import anyio
from mcp.server.fastmcp import FastMCP

from vslog import log_error, log_event
from vstore import (
    DEFAULT_COLLECTION, hybrid_find, log_query, qdrant, qdrant_alive, retire_note,
    store_note, warmup,
)

# Do NOT touch Qdrant at import time. If Qdrant is down when Cursor spawns this
# MCP server, an import-time call (e.g. ensure_collection) crashes the whole
# server and every tool shows up as a namespace *error* until a manual restart.
# Collections are created lazily on first write (store_note -> ensure_collection),
# qdrant_find tolerates a missing collection, and each tool below fails soft with
# a clear message while Qdrant is unavailable — so the server boots fine either
# way and self-heals the moment Qdrant is back (no Cursor restart needed).
_DOWN_MSG = "Qdrant is unreachable — start it with `vs up` (or enable `vs autostart`), then retry."

mcp = FastMCP("vectorstore")


def in_thread(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a blocking tool off the event loop and log its failures.

    FastMCP calls sync tools directly on the loop, so three parallel searches
    from the agent used to run strictly one after another."""
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
        except Exception as e:
            log_error(f"mcp.{fn.__name__}", e, args={k: v for k, v in kwargs.items() if k != "content"})
            raise
    return wrapper


@mcp.tool()
@in_thread
def qdrant_store(
    content: str,
    source: str = "cursor",
    tags: list[str] | None = None,
    collection: str | None = None,
    supersedes: list[str] | None = None,
    env: str | None = None,
    allow_duplicate: bool = False,
) -> str:
    """Save a piece of knowledge to long-term vector memory.

    Use this whenever you learn or decide something worth remembering across
    sessions: architectural decisions, gotchas, runbooks, code patterns,
    debugging conclusions, infra quirks, etc. Be concise and self-contained
    so the note is useful out of context.

    One system or topic = one current note. Search first; if a note on the topic
    already exists, write the merged, corrected text and pass the old id(s) in
    `supersedes` instead of adding another note next to it.

    Args:
        content: The text to remember. The date is added automatically.
        source: Short label of where this came from (e.g. 'cursor', 'incident-2026-05-27').
        tags: Optional list of tags for later filtering (e.g. ['terraform', 'eks']).
        collection: Override the target Qdrant collection. Defaults to env COLLECTION_NAME.
        supersedes: Ids of older notes this one replaces (as returned by qdrant_find).
            They stop appearing in search but are kept for history.
        env: Set only when the note is true for one environment:
            dev / stage / prod / ops / global.
        allow_duplicate: Store even though a near-duplicate exists. Only when it is
            really a separate fact (e.g. the same setup for another service).

    Quality gate: secrets are scrubbed, junk (too short) is rejected, and a
    near-duplicate blocks the write. Read the returned message: if it says NOT
    stored, follow it and call again.
    """
    if not qdrant_alive():
        return _DOWN_MSG
    coll = collection or DEFAULT_COLLECTION
    res = store_note(content, source=source, tags=tags, collection=coll,
                     supersedes=supersedes, env=env, allow_duplicate=allow_duplicate)
    if not res.get("stored"):
        msg = "NOT stored (quality gate): " + "; ".join(res.get("problems", []))
        dup = res.get("duplicate_of")
        if dup:
            msg += (f"\n\nExisting note {dup['id']}:\n{dup['text']}\n\n"
                    f"→ Same topic: merge both texts and call again with supersedes=[\"{dup['id']}\"]. "
                    "Nothing new to add: do nothing. Really a separate fact: allow_duplicate=true.")
        return msg
    msg = f"stored in '{res['collection']}' (id={res['id']})"
    if res.get("superseded"):
        msg += " | superseded: " + ", ".join(res["superseded"])
    if res.get("warnings"):
        msg += " | " + "; ".join(res["warnings"])
    return msg


@mcp.tool()
@in_thread
def qdrant_retire(id: str, reason: str, collection: str | None = None) -> str:
    """Hide a note that turned out to be wrong or obsolete and has NO replacement.

    If you know the correct fact, use qdrant_store(..., supersedes=[id]) instead.
    The note is not deleted: it is marked superseded with your reason and stops
    appearing in search.

    Args:
        id: Note id as returned by qdrant_find.
        reason: What is wrong and how you verified it.
        collection: Defaults to env COLLECTION_NAME.
    """
    if not qdrant_alive():
        return _DOWN_MSG
    res = retire_note(id, reason, collection)
    return f"retired {res['id']}" if res["retired"] else f"NOT retired: {res['problem']}"


@mcp.tool()
@in_thread
def qdrant_find(
    query: str,
    limit: int = 5,
    tag: str | None = None,
    collection: str | None = None,
    env: str | None = None,
    source: str | None = None,
    rerank: bool = True,
    include_superseded: bool = False,
) -> list[dict[str, Any]]:
    """Hybrid semantic + keyword search across long-term vector memory.

    Use this BEFORE answering non-trivial questions or starting tasks, to pull
    in any prior decisions, runbooks, snippets, or context already stored.
    Dense embeddings catch meaning, sparse BM25 catches exact identifiers
    (resource names, ARNs, chart names) — so exact-name queries work well too.

    Notes come back with `id`, `created_at`, `age_days` and `status`. A `verify`
    field means the note describes a temporary state (not applied, open PR, ...)
    and is old: check the live system before relying on it. If a note is wrong,
    fix it with qdrant_store(supersedes=[id]) or qdrant_retire(id).

    Args:
        query: What you are looking for. Short noun phrases or exact identifiers both work.
        limit: Number of results to return (default 5, max practical ~20).
        tag: Optional tag to restrict the search to (e.g. 'karpenter').
        collection: Override the source Qdrant collection.
        env: Optional environment filter: dev / stage / prod / ops / global.
             Use when debugging a specific environment to cut cross-env noise.
             Most notes in `knowledge` have no env, so do not use it there.
        source: Optional source-repo filter (e.g. 'infrastructure', 'grafana',
                'eks-best-practices') for collections that mix several sources.
        rerank: Cross-encoder reranking of candidates (default True). Set False
                only if you need the fastest possible response.
        include_superseded: Also return replaced/retired notes (history).
    """
    if not qdrant_alive():
        return [{"error": _DOWN_MSG}]
    coll = collection or DEFAULT_COLLECTION
    timings: dict[str, int] = {}
    hits = hybrid_find(
        coll, query, limit=limit, tag=tag, env=env, source=source, rerank=rerank,
        include_superseded=include_superseded, timings=timings,
    )
    log_query(query, coll, hits, tag=tag, env=env, source=source, via="mcp",
              timings=timings, rerank=rerank)
    return hits


@mcp.tool()
@in_thread
def qdrant_list_collections() -> list[dict[str, Any]]:
    """List all collections in Qdrant with their vector counts."""
    if not qdrant_alive():
        return [{"error": _DOWN_MSG}]
    cols = qdrant.get_collections().collections
    out = []
    for c in cols:
        info = qdrant.get_collection(c.name)
        out.append({"name": c.name, "points": info.points_count, "status": info.status})
    return out


if __name__ == "__main__":
    # Warm the local sparse + reranker models in the background so the first
    # real qdrant_find is fast. Daemon thread, fully fail-safe.
    import threading

    def _warm() -> None:
        try:
            log_event("mcp", event="start", **warmup())
        except Exception as e:  # noqa: BLE001
            log_error("mcp.warmup", e)

    threading.Thread(target=_warm, daemon=True).start()
    mcp.run()
