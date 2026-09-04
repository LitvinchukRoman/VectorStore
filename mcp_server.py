#!/usr/bin/env python3
"""
MCP server: Qdrant hybrid search (dense OpenAI + sparse BM25) with reranking.

Tools exposed to MCP clients (Cursor, Claude Desktop, ...):

  - qdrant_find:   hybrid search (RRF fusion) -> cross-encoder rerank -> top-K.
                   Supports structured filters: tag, env, source.
  - qdrant_store:  embed `content` (dense + sparse) and upsert it into Qdrant.
  - qdrant_list_collections: list collections with point counts.

Run standalone (for local debugging):
    uv run --project ~/VectorStore python ~/VectorStore/mcp_server.py
"""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from vstore import DEFAULT_COLLECTION, ensure_collection, hybrid_find, qdrant, store_note

ensure_collection(DEFAULT_COLLECTION)

mcp = FastMCP("vectorstore")


@mcp.tool()
def qdrant_store(
    content: str,
    source: str = "cursor",
    tags: list[str] | None = None,
    collection: str | None = None,
) -> str:
    """Save a piece of knowledge to long-term vector memory.

    Use this whenever you learn or decide something worth remembering across
    sessions: architectural decisions, gotchas, runbooks, code patterns,
    debugging conclusions, infra quirks, etc. Be concise and self-contained
    so the note is useful out of context.

    Args:
        content: The text to remember.
        source: Short label of where this came from (e.g. 'cursor', 'incident-2026-05-27').
        tags: Optional list of tags for later filtering (e.g. ['terraform', 'eks']).
        collection: Override the target Qdrant collection. Defaults to env COLLECTION_NAME.
    """
    coll = collection or DEFAULT_COLLECTION
    pid = store_note(content, source=source, tags=tags, collection=coll)
    return f"stored in '{coll}' (id={pid})"


@mcp.tool()
def qdrant_find(
    query: str,
    limit: int = 5,
    tag: str | None = None,
    collection: str | None = None,
    env: str | None = None,
    source: str | None = None,
    rerank: bool = True,
) -> list[dict[str, Any]]:
    """Hybrid semantic + keyword search across long-term vector memory.

    Use this BEFORE answering non-trivial questions or starting tasks, to pull
    in any prior decisions, runbooks, snippets, or context already stored.
    Dense embeddings catch meaning, sparse BM25 catches exact identifiers
    (resource names, ARNs, chart names) — so exact-name queries work well too.

    Args:
        query: What you are looking for. Short noun phrases or exact identifiers both work.
        limit: Number of results to return (default 5, max practical ~20).
        tag: Optional tag to restrict the search to (e.g. 'karpenter').
        collection: Override the source Qdrant collection.
        env: Optional environment filter: dev / stage / prod / ops / global.
             Use when debugging a specific environment to cut cross-env noise.
        source: Optional source-repo filter (e.g. 'infrastructure', 'grafana',
                'eks-best-practices') for collections that mix several sources.
        rerank: Cross-encoder reranking of candidates (default True). Set False
                only if you need the fastest possible response.
    """
    coll = collection or DEFAULT_COLLECTION
    return hybrid_find(
        coll, query, limit=limit, tag=tag, env=env, source=source, rerank=rerank
    )


@mcp.tool()
def qdrant_list_collections() -> list[dict[str, Any]]:
    """List all collections in Qdrant with their vector counts."""
    cols = qdrant.get_collections().collections
    out = []
    for c in cols:
        info = qdrant.get_collection(c.name)
        out.append({"name": c.name, "points": info.points_count, "status": info.status})
    return out


if __name__ == "__main__":
    mcp.run()
