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

import datetime as dt
import hashlib
import os
import re
import threading
import time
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

from vslog import append_query, log_error, log_event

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
# Rerank knobs. All of them are measured by `vs eval`; change defaults only with
# numbers in hand (see README, "Tuning the reranker").
#   RERANK_TOP_N     how many of the FETCH_K fused candidates the cross-encoder reads
#   RERANK_DOC_CHARS characters per candidate it reads
#   RERANK_WINDOW    head  = the first N characters
#                    smart = opening lines + the fragment richest in query terms
RERANK_TOP_N = int(os.environ.get("RERANK_TOP_N", "20"))
RERANK_DOC_CHARS = int(os.environ.get("RERANK_DOC_CHARS", "1000"))
RERANK_WINDOW = os.environ.get("RERANK_WINDOW", "smart")
RERANK_BATCH = int(os.environ.get("RERANK_BATCH", "1"))
RERANK_THREADS = int(os.environ.get("RERANK_THREADS", "0")) or None
RERANK_PROVIDER = os.environ.get("RERANK_PROVIDER", "cpu")  # cpu | coreml

MANIFEST_DIR = HERE / ".manifests"

EMBED_BATCH = 96
UPSERT_BATCH = 256
DELETE_BATCH = 512

enc = tiktoken.get_encoding("cl100k_base")
openai_client = OpenAI(api_key=OPENAI_API_KEY)
# check_compatibility=False silences the noisy "Failed to obtain server version"
# warning that qdrant-client prints on every call when the server is unreachable.
qdrant = QdrantClient(url=QDRANT_URL, timeout=60, check_compatibility=False)


def qdrant_alive(timeout: float = 2.0) -> bool:
    """Fast liveness probe (plain HTTP, no client machinery/warnings)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"{QDRANT_URL}/healthz", timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def require_qdrant(action: str = "This command") -> None:
    """Preflight for CLI entrypoints: exit cleanly (not with a 400-line traceback)
    when Qdrant is down."""
    if not qdrant_alive():
        import sys
        print(
            f"✗ Qdrant is not reachable at {QDRANT_URL} — {action} needs it running.\n"
            f"  start it:   vs up            (or enable boot autostart: vs autostart install)\n"
            f"  check:      vs status / vs doctor",
            file=sys.stderr,
        )
        raise SystemExit(2)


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
    providers = (["CoreMLExecutionProvider", "CPUExecutionProvider"]
                 if RERANK_PROVIDER == "coreml" else ["CPUExecutionProvider"])
    return TextCrossEncoder(model_name=RERANK_MODEL, threads=RERANK_THREADS, providers=providers)


# One rerank at a time: it already uses every core, so parallel runs only
# fight each other. Embedding and Qdrant calls stay concurrent.
_rerank_lock = threading.Lock()

_TERM = re.compile(r"[^\W_]{3,}", re.UNICODE)


def rerank_view(text: str, query: str, chars: int, window: str) -> str:
    """The part of `text` the cross-encoder reads."""
    if len(text) <= chars:
        return text
    if window != "smart":
        return text[:chars]
    terms = {t.lower() for t in _TERM.findall(query)}
    head = min(300, chars // 3)
    size = chars - head
    low = text.lower()
    hits = sorted((m.start(), t) for t in terms for m in re.finditer(re.escape(t), low))
    best, best_key = head, (0, 0)
    for start in range(head, max(head + 1, len(text) - size + 100), 100):
        inside = [t for pos, t in hits if start <= pos < start + size]
        key = (len(set(inside)), len(inside))
        if key > best_key:
            best, best_key = start, key
    best = min(best, len(text) - size)
    return text[:head] + (" … " if best > head else "") + text[best:best + size]


def rerank_scores(query: str, docs: list[str]) -> list[float]:
    """Cross-encoder scores in input order. Similar lengths share a batch, so
    short documents are not padded to the longest one."""
    order = sorted(range(len(docs)), key=lambda i: len(docs[i]))
    with _rerank_lock:
        raw = list(_reranker().rerank(query, [docs[i] for i in order], batch_size=RERANK_BATCH))
    out = [0.0] * len(docs)
    for i, sc in zip(order, raw):
        out[i] = float(sc)
    return out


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

INDEXED_PAYLOAD_FIELDS = ("source", "env", "kind", "tags", "status")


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
    ".md": "markdown", ".markdown": "markdown", ".mdx": "markdown", ".rst": "markdown",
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

# Source-code declaration boundaries. Coarse on purpose: chunk_file re-packs the
# resulting units up to max_tokens, so over-splitting (e.g. every top-level
# const) is harmless, while a boundary that lands on a real function/class/method
# keeps that unit whole instead of a blind token window cutting through it.
_CODE_SUFFIXES = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".rb", ".php",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".scala", ".swift",
}
_CODE_TOP = re.compile(
    r"^(export\s+)?(export\s+default\s+)?(async\s+)?"
    r"(function|class|interface|enum|namespace|type|const|let|var)\b"  # ts / js top-level
    r"|^\s{0,4}(async\s+)?def\s"          # python def (module fn or one-level method)
    r"|^\s{0,4}class\s"                   # python / other class
    r"|^func\s|^\s{0,4}func\s"            # go func / method
    r"|^\s*(pub\s+)?(async\s+)?fn\s|^\s*(pub\s+)?(struct|enum|impl|trait)\b"  # rust
)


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


def _split_code(text: str) -> list[str]:
    """Split source code on top-level declaration boundaries (leading imports
    stay in the first unit). Falls back to token windows inside chunk_file when
    a single unit (a huge function) exceeds max_tokens."""
    return _split_on_pattern(text, _CODE_TOP)


def split_units(text: str, path: Path) -> list[str] | None:
    """Split file into logical units, or None to fall back to token windows."""
    suffix = path.suffix.lower()
    if suffix in {".tf", ".hcl"} or path.name.endswith(".tm.hcl"):
        return _split_hcl(text)
    if suffix in {".yaml", ".yml"}:
        return _split_yaml_docs(text)
    if suffix in {".md", ".markdown", ".mdx"}:
        return _split_on_pattern(text, _MD_HEADING)
    if suffix in {".adoc", ".asciidoc"}:
        return _split_on_pattern(text, _ADOC_HEADING)
    if suffix in _CODE_SUFFIXES:
        return _split_code(text)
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
    include_superseded: bool = True,
) -> Filter | None:
    must = []
    if tag:
        must.append(FieldCondition(key="tags", match=MatchValue(value=tag)))
    if env:
        must.append(FieldCondition(key="env", match=MatchValue(value=env)))
    if source:
        must.append(FieldCondition(key="source", match=MatchValue(value=source)))
    must_not = [] if include_superseded else [
        FieldCondition(key="status", match=MatchValue(value="superseded"))]
    return Filter(must=must or None, must_not=must_not or None) if must or must_not else None


# Text that describes a temporary state ("not applied yet") rather than lasting
# knowledge. Such notes go stale silently, so old ones carry a warning.
VOLATILE_RX = re.compile(
    r"(?i)\bnot (?:yet )?(?:been )?(?:applied|merged|pushed|deployed|installed|released)\b"
    r"|\b(?:is|are|was|were|still|left|kept|stays?) uncommitted\b|\blocal(?:ly)? only\b|\bprepared locally\b"
    r"|\bpending (?:apply|merge|review|approval|deploy|push|user)\b"
    r"|\b(?:open|draft) PR\b|\bPR\b[^.\n]{0,60}\b(?:is|still) open\b|\buntil (?:the )?(?:merge|apply)\b"
    r"|\bstill (?:manual|open|missing|waiting|needs? (?:to be|hand|a manual))\b|\bwaiting for (?:the )?(?:user|merge|apply|approval|review)\b"
    r"|\bне (?:застосован|змердж|запуш|закоміч|задепло)\w*"
)
VERIFY_AFTER_DAYS = 14


def age_days(date: str | None) -> int | None:
    try:
        return (dt.date.today() - dt.date.fromisoformat(str(date)[:10])).days
    except ValueError:
        return None


def note_fields(pl: dict[str, Any]) -> dict[str, Any]:
    """Lifecycle fields shown to the agent for notes (points without a file path)."""
    if pl.get("path"):
        return {}
    created, updated = pl.get("created_at"), pl.get("updated_at")
    age = age_days(updated or created)
    out: dict[str, Any] = {"created_at": created or "unknown", "age_days": age,
                           "status": pl.get("status", "active")}
    if updated and updated != created:
        out["updated_at"] = updated
    if pl.get("superseded_by"):
        out["superseded_by"] = str(pl["superseded_by"])
    if pl.get("status_reason"):
        out["status_reason"] = pl["status_reason"]
    if VOLATILE_RX.search(pl.get("text", "")) and (age is None or age > VERIFY_AFTER_DAYS):
        out["verify"] = ("describes a temporary state and is "
                         f"{'undated' if age is None else f'{age} days old'}: check the live system before relying on it")
    return out


def hybrid_find(
    collection: str,
    query: str,
    limit: int = 5,
    tag: str | None = None,
    env: str | None = None,
    source: str | None = None,
    rerank: bool = True,
    fetch_k: int | None = None,
    include_superseded: bool = False,
    timings: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """dense+sparse RRF -> optional cross-encoder rerank -> top-`limit` hits.

    Pass a dict as `timings` to receive per-stage milliseconds."""
    t0 = time.perf_counter()
    marks = timings if timings is not None else {}

    def lap(name: str, since: float) -> float:
        now = time.perf_counter()
        marks[name] = round((now - since) * 1000)
        return now

    fetch_k = fetch_k or FETCH_K
    flt = build_filter(tag, env, source, include_superseded)
    dense_vec = embed_dense([query])[0]
    t = lap("embed", t0)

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

    t = lap("qdrant", t)
    if not points:
        lap("total", t0)
        return []

    use_rerank = rerank and RERANK_ENABLED and len(points) > limit
    if use_rerank:
        try:
            cand = points[:max(RERANK_TOP_N, limit)]
            docs = [rerank_view((p.payload or {}).get("text", ""), query, RERANK_DOC_CHARS, RERANK_WINDOW)
                    for p in cand]
            scores = rerank_scores(query, docs)
            order = sorted(range(len(cand)), key=lambda i: scores[i], reverse=True)
            ranked = [(cand[i], scores[i]) for i in order[:limit]]
        except Exception as e:  # noqa: BLE001 — degrade to fusion order, but say so in the log
            log_error("rerank", e, q=query, collection=collection)
            ranked = [(p, p.score) for p in points[:limit]]
        lap("rerank", t)
    else:
        ranked = [(p, p.score) for p in points[:limit]]

    out = []
    for p, score in ranked:
        pl = p.payload or {}
        out.append({
            "id": str(p.id),  # string: 60-bit ids lose digits in JSON numbers on the JS side
            "score": round(score, 4),
            **note_fields(pl),
            "text": pl.get("text", ""),
            "source": pl.get("source"),
            "path": pl.get("path"),
            "rel_path": pl.get("rel_path"),
            "chunk": pl.get("chunk"),
            "env": pl.get("env"),
            "kind": pl.get("kind"),
            "tags": pl.get("tags", []),
        })
    lap("total", t0)
    return out


# ---------------------------------------------------------------------------
# write-path quality gate — keeps the store self-maintaining: scrub secrets,
# reject junk, flag near-duplicates. So the agent "doesn't write bad stuff" and
# conclusions stay high quality.
# ---------------------------------------------------------------------------

# Obvious credential shapes. Conservative: high precision so we don't mangle
# legitimate prose. Applied only on the note write-path, never to doc ingest.
_SECRET_RX = re.compile(
    r"AKIA[0-9A-Z]{16}"                                        # AWS access key id
    r"|ASIA[0-9A-Z]{16}"                                       # AWS STS key id
    r"|gh[pousr]_[A-Za-z0-9]{20,}"                             # GitHub tokens
    r"|sk-[A-Za-z0-9]{20,}"                                    # OpenAI-style keys
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"                           # Slack tokens
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"  # JWT
    r"|(?i:aws_secret_access_key|secret[_-]?key|api[_-]?key|password|passwd|token|bearer)"
    r"\s*[:=]\s*['\"]?[A-Za-z0-9/+_\-\.]{12,}"                 # key = <value>
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----"
)

NOTE_MIN_CHARS = 40
DUP_THRESHOLD = 0.92


def scrub_secrets(text: str) -> tuple[str, int]:
    """Redact obvious secrets. Returns (clean_text, n_redactions)."""
    n = 0

    def _sub(_m):
        nonlocal n
        n += 1
        return "***REDACTED***"

    return _SECRET_RX.sub(_sub, text), n


def note_quality_problems(content: str, tags: list[str] | None) -> list[str]:
    """Hard/soft quality checks for a note. Hard problems block the write."""
    problems = []
    stripped = content.strip()
    if len(stripped) < NOTE_MIN_CHARS:
        problems.append(f"HARD: too short ({len(stripped)}<{NOTE_MIN_CHARS} chars) — make it self-contained")
    if not tags:
        problems.append("soft: no tags — add at least one topical tag (e.g. runbook/gotcha/decision + domain)")
    return problems


# ---------------------------------------------------------------------------
# note storage (used by MCP qdrant_store and `vs note`)
# ---------------------------------------------------------------------------

ENVS = ("dev", "stage", "prod", "ops", "global")


def iter_notes(collection: str) -> Iterable[tuple[int, dict[str, Any]]]:
    """All (id, payload) of a collection, without vectors."""
    offset = None
    while True:
        batch, offset = qdrant.scroll(collection, limit=512, offset=offset, with_payload=True, with_vectors=False)
        for p in batch:
            yield int(p.id), (p.payload or {})
        if offset is None:
            return


def get_notes(collection: str, ids: Iterable[str | int]) -> dict[int, dict[str, Any]]:
    """{id: payload} for the ids that exist."""
    want = [int(str(i).strip()) for i in ids]
    if not want:
        return {}
    return {int(p.id): (p.payload or {}) for p in qdrant.retrieve(collection, ids=want, with_payload=True)}


def store_note(
    content: str,
    source: str = "cursor",
    tags: list[str] | None = None,
    collection: str | None = None,
    check_quality: bool = True,
    supersedes: list[str] | None = None,
    env: str | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """Store a note through the quality gate.

    Returns {stored, id?, collection, warnings[], problems[], duplicate_of?, superseded[]}.
    Blocks the write (stored=False) when the note is too short, when a `supersedes`
    id does not exist, or when a near-duplicate exists that is neither superseded
    nor explicitly allowed. Secrets are always scrubbed. The date is set here.
    """
    coll = collection or DEFAULT_COLLECTION
    res = _store_note(content, source, tags, coll, check_quality, supersedes or [], env, allow_duplicate)
    log_event("store", ok=bool(res.get("stored")), collection=coll, id=str(res.get("id") or "") or None,
              source=source, tags=tags, chars=len(content), problems=res.get("problems") or None,
              duplicate_of=(res.get("duplicate_of") or {}).get("id"),
              superseded=res.get("superseded") or None, redacted=res.get("redacted") or None)
    return res


def _store_note(content: str, source: str, tags: list[str] | None, coll: str, check_quality: bool,
                supersedes: list[str], env: str | None, allow_duplicate: bool) -> dict[str, Any]:
    from qdrant_client.models import PointStruct

    ensure_collection(coll)
    clean, n_redacted = scrub_secrets(content)
    warnings: list[str] = []
    if n_redacted:
        warnings.append(f"redacted {n_redacted} probable secret(s) before storing")
    base = {"collection": coll, "warnings": warnings, "redacted": n_redacted}

    problems = note_quality_problems(clean, tags) if check_quality else []
    hard = [p[6:].strip() for p in problems if p.startswith("HARD:")]
    if env and env not in ENVS:
        hard.append(f"env must be one of {', '.join(ENVS)}")
    try:
        old = get_notes(coll, supersedes)
    except ValueError:
        old = {}
        hard.append("supersedes must contain note ids exactly as returned by the search")
    absent = [i for i in supersedes if str(i).strip().isdigit() and int(str(i).strip()) not in old]
    if absent:
        hard.append(f"supersedes: no such note(s): {', '.join(map(str, absent))}")
    if hard:
        return {**base, "stored": False, "problems": hard}
    warnings += [p[5:].strip() for p in problems if p.startswith("soft:")]

    dense = embed_dense([clean])[0]
    pid = stable_id(f"{coll}:{clean}")

    duplicate_of = None
    try:
        for p in qdrant.query_points(coll, query=dense, using="dense", limit=3 + len(old), with_payload=True,
                                     query_filter=build_filter(include_superseded=False)).points:
            if p.id == pid or int(p.id) in old:
                continue
            if float(p.score) >= DUP_THRESHOLD:
                pl = p.payload or {}
                duplicate_of = {"id": str(p.id), "score": round(float(p.score), 4),
                                "created_at": pl.get("created_at"), "text": pl.get("text", "")}
            break
    except Exception as e:  # noqa: BLE001 — a failed check must not lose the note
        log_error("store.duplicate_check", e)
    if duplicate_of and check_quality and not allow_duplicate:
        return {**base, "stored": False, "duplicate_of": duplicate_of, "problems": [
            f"near-duplicate of note {duplicate_of['id']} (similarity {duplicate_of['score']}, "
            f"{duplicate_of['created_at'] or 'undated'})"]}

    today = dt.date.today().isoformat()
    prev = get_notes(coll, [pid]).get(pid, {})
    created = prev.get("created_at") or today
    payload: dict[str, Any] = {
        "text": clean, "source": source, "tags": tags or [], "kind": "note", "status": "active",
        "created_at": created, "updated_at": today,
        "date_source": prev.get("date_source") or "write",
    }
    if env:
        payload["env"] = env
    if old:
        payload["supersedes"] = [str(i) for i in old]
    qdrant.upsert(coll, wait=True, points=[PointStruct(
        id=pid, vector={"dense": dense, "sparse": embed_sparse([clean])[0]}, payload=payload)])
    done = [i for i in old if i != pid]
    if done:
        qdrant.set_payload(coll, points=done, wait=True, payload={
            "status": "superseded", "superseded_by": str(pid), "superseded_at": today})
    return {**base, "stored": True, "id": pid, "duplicate_of": duplicate_of,
            "superseded": [str(i) for i in done]}


def retire_note(note_id: str, reason: str, collection: str | None = None) -> dict[str, Any]:
    """Hide a wrong / obsolete note that has no replacement. Nothing is deleted."""
    coll = collection or DEFAULT_COLLECTION
    problem = None
    try:
        found = get_notes(coll, [note_id])
        if not found:
            problem = f"no such note: {note_id}"
    except ValueError:
        problem = f"not a note id: {note_id!r}"
    if len(reason.strip()) < 10:
        problem = problem or "give a real reason (what is wrong and how you know)"
    if not problem:
        qdrant.set_payload(coll, points=[int(str(note_id).strip())], wait=True, payload={
            "status": "superseded", "status_reason": scrub_secrets(reason)[0],
            "superseded_at": dt.date.today().isoformat()})
    log_event("store", ok=not problem, op="retire", collection=coll, id=str(note_id), reason=reason, problems=problem)
    return {"retired": not problem, "id": str(note_id), "problem": problem}


# ---------------------------------------------------------------------------
# query logging — record real retrievals so `vs mine` can grow the eval set
# from actual usage and surface retrieval gaps (zero-hit / low-score queries).
# ---------------------------------------------------------------------------

def rerank_config() -> str:
    if not RERANK_ENABLED:
        return "off"
    return (f"{RERANK_MODEL.split('/')[-1]} n={RERANK_TOP_N} chars={RERANK_DOC_CHARS} "
            f"{RERANK_WINDOW} batch={RERANK_BATCH} {RERANK_PROVIDER}")


def log_query(
    query: str,
    collection: str,
    hits: list[dict[str, Any]],
    tag: str | None = None,
    env: str | None = None,
    source: str | None = None,
    via: str = "mcp",
    timings: dict[str, int] | None = None,
    rerank: bool = True,
) -> None:
    """Record one retrieval: a compact line in the monthly query log (input of
    `vs mine` / `vs impact`) and a detailed `find` event. Never raises."""
    try:
        q, _ = scrub_secrets(query)
        top = [{"id": h.get("id"), "score": h.get("score"),
                "loc": h.get("rel_path") or h.get("path") or h.get("source")} for h in hits[:5]]
        append_query({"ts": round(time.time(), 1), "via": via, "q": q, "collection": collection,
                      "tag": tag, "env": env, "source": source, "n": len(hits), "top": top,
                      "ms": (timings or {}).get("total")})
        log_event("find", via=via, q=q, collection=collection, tag=tag, env=env, source=source,
                  n=len(hits), top=top, ms=timings, rerank=rerank_config() if rerank else "off",
                  verify=sum("verify" in h for h in hits) or None)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# model warmup — the sparse (BM25) and cross-encoder reranker models load
# lazily on first query (several seconds). Warm them so the first REAL query is
# fast. Called in a background thread on MCP startup and by `vs warmup`.
# ---------------------------------------------------------------------------

def warmup() -> dict[str, float]:
    """Force-load the local sparse + reranker models. Returns per-model seconds."""
    out: dict[str, float] = {}
    t0 = time.time()
    try:
        _ = embed_sparse_query("warmup ping")     # loads Qdrant/bm25
        out["sparse_s"] = round(time.time() - t0, 2)
    except Exception as e:  # noqa: BLE001
        log_error("warmup.sparse", e)
        out["sparse_s"] = -1.0
    t1 = time.time()
    try:
        rerank_scores("warmup", ["a warmup document about kubernetes"])
        out["rerank_s"] = round(time.time() - t1, 2)
    except Exception as e:  # noqa: BLE001
        log_error("warmup.rerank", e)
        out["rerank_s"] = -1.0
    return out
