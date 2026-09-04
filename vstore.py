#!/usr/bin/env python3
"""
Shared core for ~/VectorStore: config, clients, chunking, embeddings, search.

Used by load.py (ingest), cli.py (CLI), mcp_server.py (MCP), eval.py (quality
harness) and the Cursor retrieval hook.

Collection schema (v2, hybrid):
  - named dense vector  "dense"  — OpenAI text-embedding-3-large @ EMBEDDING_DIM
  - named sparse vector "sparse" — BM25 term weights (fastembed Qdrant/bm25),
    IDF applied server-side via Modifier.IDF
  - payload indexes on: source, env, kind, tags (keyword)

Search = hybrid (dense + sparse prefetch, RRF fusion) -> optional cross-encoder
rerank -> top-k.
"""
from __future__ import annotations

import hashlib
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import tiktoken
from dotenv import load_dotenv
from openai import OpenAI
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    Fusion,
    FusionQuery,
    MatchValue,
    Modifier,
    PayloadSchemaType,
    Prefetch,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")

OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]
QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
DEFAULT_COLLECTION = os.environ.get("COLLECTION_NAME", "knowledge")
MODEL = os.environ.get("EMBEDDING_MODEL", "text-embedding-3-large")
DIM = int(os.environ.get("EMBEDDING_DIM", "1536"))
SPARSE_MODEL = os.environ.get("SPARSE_MODEL", "Qdrant/bm25")
RERANK_MODEL = os.environ.get("RERANK_MODEL", "jinaai/jina-reranker-v2-base-multilingual")
RERANK_ENABLED = os.environ.get("RERANK", "1") not in {"0", "false", "no"}
FETCH_K = int(os.environ.get("FETCH_K", "40"))
# Cross-encoder input is truncated to this many chars per doc: latency scales
# with token count (40 full 400-token chunks ≈ 14s, 40x1000 chars ≈ 6s) and the
# contextual header + opening lines carry most of the relevance signal.
RERANK_DOC_CHARS = int(os.environ.get("RERANK_DOC_CHARS", "1000"))

MANIFEST_DIR = HERE / ".manifests"

EMBED_BATCH = 96
UPSERT_BATCH = 256
DELETE_BATCH = 512

enc = tiktoken.get_encoding("cl100k_base")
openai_client = OpenAI(api_key=OPENAI_API_KEY)
qdrant = QdrantClient(url=QDRANT_URL, timeout=60)


# ---------------------------------------------------------------------------
# lazy fastembed models (import is cheap, model load is not)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _sparse_model():
    from fastembed import SparseTextEmbedding
    return SparseTextEmbedding(model_name=SPARSE_MODEL)


@lru_cache(maxsize=1)
def _reranker():
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder(model_name=RERANK_MODEL)


# ---------------------------------------------------------------------------
# embeddings
# ---------------------------------------------------------------------------

def embed_dense(texts: list[str]) -> list[list[float]]:
    resp = openai_client.embeddings.create(model=MODEL, input=texts, dimensions=DIM)
    return [d.embedding for d in resp.data]


def embed_sparse(texts: list[str]) -> list[SparseVector]:
    out = []
    for emb in _sparse_model().embed(texts):
        out.append(SparseVector(indices=emb.indices.tolist(), values=emb.values.tolist()))
    return out


def embed_sparse_query(query: str) -> SparseVector:
    emb = next(_sparse_model().query_embed(query))
    return SparseVector(indices=emb.indices.tolist(), values=emb.values.tolist())


# ---------------------------------------------------------------------------
# collection management
# ---------------------------------------------------------------------------

INDEXED_PAYLOAD_FIELDS = ("source", "env", "kind", "tags")


def ensure_collection(name: str) -> None:
    """Create a v2 hybrid collection if missing, with payload indexes."""
    if not qdrant.collection_exists(name):
        qdrant.create_collection(
            name,
            vectors_config={"dense": VectorParams(size=DIM, distance=Distance.COSINE)},
            sparse_vectors_config={"sparse": SparseVectorParams(modifier=Modifier.IDF)},
        )
        for field in INDEXED_PAYLOAD_FIELDS:
            qdrant.create_payload_index(name, field, PayloadSchemaType.KEYWORD)


def is_hybrid_collection(name: str) -> bool:
    info = qdrant.get_collection(name)
    return isinstance(info.config.params.vectors, dict) and "dense" in info.config.params.vectors


def stable_id(*parts: str) -> int:
    return int(hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()[:15], 16)


def iter_batches(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


# ---------------------------------------------------------------------------
# metadata inference
# ---------------------------------------------------------------------------

_ENV_TOKENS = {
    "prod": "prod", "production": "prod",
    "stage": "stage", "staging": "stage",
    "dev": "dev", "development": "dev",
    "ops": "ops",
    "global": "global",
}


def infer_env(rel_path: str) -> str | None:
    """forma/prod/eks/... -> prod, argocd-dev-manifests/... -> dev."""
    for part in rel_path.split("/"):
        for token in re.split(r"[-_.]", part):
            if token in _ENV_TOKENS:
                return _ENV_TOKENS[token]
    return None


_KIND_BY_SUFFIX = {
    ".tf": "terraform", ".hcl": "terraform",
    ".yaml": "yaml", ".yml": "yaml",
    ".md": "markdown", ".markdown": "markdown", ".rst": "markdown",
    ".adoc": "asciidoc", ".asciidoc": "asciidoc",
    ".py": "python", ".go": "go", ".rs": "rust", ".java": "java", ".rb": "ruby",
    ".ts": "typescript", ".tsx": "typescript", ".js": "javascript", ".jsx": "javascript",
    ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".json": "json", ".toml": "toml", ".ini": "config", ".sql": "sql",
    ".txt": "text", ".php": "php",
}


def infer_kind(path: Path, rel_path: str) -> str:
    name = path.name.lower()
    if name == "dockerfile" or name.endswith(".dockerfile"):
        return "dockerfile"
    if name == "makefile":
        return "makefile"
    if ".github/workflows" in rel_path:
        return "workflow"
    if name.endswith((".yaml.tpl", ".yml.tpl", ".tpl")):
        return "helm-template"
    if ("/templates/" in f"/{rel_path}" or rel_path.startswith("templates/")) and path.suffix in {".yaml", ".yml"}:
        return "helm-template"
    return _KIND_BY_SUFFIX.get(path.suffix.lower(), "text")


# ---------------------------------------------------------------------------
# logical chunking
# ---------------------------------------------------------------------------

_HCL_TOP = re.compile(
    r"^(resource|module|data|provider|variable|output|locals|terraform|import|moved|check|"
    r"stack|generate_hcl|generate_file|globals|script|import_block)\b"
)
_MD_HEADING = re.compile(r"^#{1,4}\s")
_ADOC_HEADING = re.compile(r"^={1,4}\s")


def _split_hcl(text: str) -> list[str]:
    """Split HCL into top-level blocks; leading comments stick to their block."""
    units, buf, depth = [], [], 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if depth == 0 and buf and _HCL_TOP.match(stripped):
            # flush previous unit, keep trailing comment lines with the new one
            tail = []
            while buf and buf[-1].strip().startswith(("#", "//")):
                tail.insert(0, buf.pop())
            if any(s.strip() for s in buf):
                units.append("".join(buf))
            buf = tail
        buf.append(line)
        depth += line.count("{") - line.count("}")
        depth = max(depth, 0)
    if any(s.strip() for s in buf):
        units.append("".join(buf))
    return units


def _split_on_pattern(text: str, pattern: re.Pattern) -> list[str]:
    units, buf = [], []
    for line in text.splitlines(keepends=True):
        if buf and pattern.match(line):
            units.append("".join(buf))
            buf = []
        buf.append(line)
    if buf:
        units.append("".join(buf))
    return units


def _split_yaml_docs(text: str) -> list[str]:
    units, buf = [], []
    for line in text.splitlines(keepends=True):
        if line.rstrip() == "---" and buf:
            units.append("".join(buf))
            buf = []
            continue
        buf.append(line)
    if buf:
        units.append("".join(buf))
    return [u for u in units if u.strip()]


def split_units(text: str, path: Path) -> list[str] | None:
    """Split file into logical units, or None to fall back to token windows."""
    suffix = path.suffix.lower()
    if suffix in {".tf", ".hcl"} or path.name.endswith(".tm.hcl"):
        return _split_hcl(text)
    if suffix in {".yaml", ".yml"}:
        return _split_yaml_docs(text)
    if suffix in {".md", ".markdown"}:
        return _split_on_pattern(text, _MD_HEADING)
    if suffix in {".adoc", ".asciidoc"}:
        return _split_on_pattern(text, _ADOC_HEADING)
    return None


def _token_windows(text: str, max_tokens: int, overlap: int) -> list[str]:
    tokens = enc.encode(text)
    if not tokens:
        return []
    out: list[str] = []
    step = max_tokens - overlap
    for i in range(0, len(tokens), step):
        out.append(enc.decode(tokens[i : i + max_tokens]))
        if i + max_tokens >= len(tokens):
            break
    return out


def chunk_file(text: str, path: Path, max_tokens: int = 400, overlap: int = 50) -> list[str]:
    """Logical-unit chunking: pack whole units up to max_tokens, split oversized."""
    units = split_units(text, path)
    if units is None:
        return _token_windows(text, max_tokens, overlap)

    chunks: list[str] = []
    buf: list[str] = []
    buf_tokens = 0
    for unit in units:
        n = len(enc.encode(unit))
        if n > max_tokens:
            if buf:
                chunks.append("".join(buf))
                buf, buf_tokens = [], 0
            chunks.extend(_token_windows(unit, max_tokens, overlap))
            continue
        if buf_tokens + n > max_tokens and buf:
            chunks.append("".join(buf))
            buf, buf_tokens = [], 0
        buf.append(unit)
        buf_tokens += n
    if buf:
        chunks.append("".join(buf))
    return [c for c in chunks if c.strip()]


def contextual_header(source: str, rel_path: str, env: str | None, kind: str) -> str:
    parts = [f"source:{source}", f"path:{rel_path}"]
    if env:
        parts.append(f"env:{env}")
    parts.append(f"kind:{kind}")
    return "[" + " | ".join(parts) + "]\n"


def build_chunks(
    text: str,
    path: Path,
    root: Path,
    source: str,
    tags: list[str],
    max_tokens: int = 400,
    overlap: int = 50,
) -> list[dict[str, Any]]:
    """Chunk a file and return payload dicts (text includes contextual header)."""
    try:
        rel_path = str(path.relative_to(root))
    except ValueError:
        rel_path = path.name
    env = infer_env(rel_path)
    kind = infer_kind(path, rel_path)
    header = contextual_header(source, rel_path, env, kind)

    payloads = []
    for idx, chunk in enumerate(chunk_file(text, path, max_tokens, overlap)):
        payloads.append({
            "text": header + chunk,
            "path": str(path),
            "rel_path": rel_path,
            "chunk": idx,
            "source": source,
            "env": env,
            "kind": kind,
            "tags": list(tags),
        })
    return payloads


# ---------------------------------------------------------------------------
# hybrid search
# ---------------------------------------------------------------------------

def build_filter(
    tag: str | None = None,
    env: str | None = None,
    source: str | None = None,
) -> Filter | None:
    must = []
    if tag:
        must.append(FieldCondition(key="tags", match=MatchValue(value=tag)))
    if env:
        must.append(FieldCondition(key="env", match=MatchValue(value=env)))
    if source:
        must.append(FieldCondition(key="source", match=MatchValue(value=source)))
    return Filter(must=must) if must else None


def hybrid_find(
    collection: str,
    query: str,
    limit: int = 5,
    tag: str | None = None,
    env: str | None = None,
    source: str | None = None,
    rerank: bool = True,
    fetch_k: int | None = None,
) -> list[dict[str, Any]]:
    """dense+sparse RRF -> optional cross-encoder rerank -> top-`limit` hits."""
    fetch_k = fetch_k or FETCH_K
    flt = build_filter(tag, env, source)
    dense_vec = embed_dense([query])[0]

    if not qdrant.collection_exists(collection):
        return []

    if is_hybrid_collection(collection):
        prefetch = [
            Prefetch(query=dense_vec, using="dense", limit=fetch_k, filter=flt),
            Prefetch(query=embed_sparse_query(query), using="sparse", limit=fetch_k, filter=flt),
        ]
        points = qdrant.query_points(
            collection,
            prefetch=prefetch,
            query=FusionQuery(fusion=Fusion.RRF),
            limit=fetch_k,
            with_payload=True,
        ).points
    else:  # legacy unnamed-vector collection: dense-only
        points = qdrant.query_points(
            collection, query=dense_vec, limit=fetch_k, query_filter=flt, with_payload=True
        ).points

    if not points:
        return []

    use_rerank = rerank and RERANK_ENABLED and len(points) > limit
    if use_rerank:
        try:
            docs = [(p.payload or {}).get("text", "")[:RERANK_DOC_CHARS] for p in points]
            scores = list(_reranker().rerank(query, docs))
            order = sorted(range(len(points)), key=lambda i: scores[i], reverse=True)
            ranked = [(points[i], float(scores[i])) for i in order[:limit]]
        except Exception:
            ranked = [(p, p.score) for p in points[:limit]]
    else:
        ranked = [(p, p.score) for p in points[:limit]]

    out = []
    for p, score in ranked:
        pl = p.payload or {}
        out.append({
            "score": round(score, 4),
            "text": pl.get("text", ""),
            "source": pl.get("source"),
            "path": pl.get("path"),
            "rel_path": pl.get("rel_path"),
            "chunk": pl.get("chunk"),
            "env": pl.get("env"),
            "kind": pl.get("kind"),
            "tags": pl.get("tags", []),
        })
    return out


# ---------------------------------------------------------------------------
# note storage (used by MCP qdrant_store and `vs note`)
# ---------------------------------------------------------------------------

def store_note(
    content: str,
    source: str = "cursor",
    tags: list[str] | None = None,
    collection: str | None = None,
) -> int:
    from qdrant_client.models import PointStruct

    coll = collection or DEFAULT_COLLECTION
    ensure_collection(coll)
    dense = embed_dense([content])[0]
    sparse = embed_sparse([content])[0]
    pid = stable_id(f"{coll}:{content}")
    qdrant.upsert(
        coll,
        points=[PointStruct(
            id=pid,
            vector={"dense": dense, "sparse": sparse},
            payload={"text": content, "source": source, "tags": tags or [], "kind": "note"},
        )],
    )
    return pid
