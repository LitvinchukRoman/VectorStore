# ~/VectorStore

Local Qdrant with **hybrid retrieval** (OpenAI dense embeddings + BM25 sparse,
RRF fusion, cross-encoder rerank), exposed to Cursor via MCP.

```
┌──────────┐  stdio  ┌─────────────────────────┐  HTTP  ┌────────┐
│  Cursor  │ ──────► │ mcp_server.py           │ ─────► │ Qdrant │
│  Agent   │         │ dense+sparse, RRF,      │        │ Docker │
└──────────┘         │ rerank (vstore.py)      │        └────────┘
                     └─────────────────────────┘
                            ▲
                            │  load.py — logical chunking + contextual headers
                            │
                      files / repos / docs mirrors / notes
```

Retrieval pipeline per query: embed dense (OpenAI) + sparse (BM25) → Qdrant
Query API prefetch on both named vectors → RRF fusion of top-40 → cross-encoder
rerank (`jinaai/jina-reranker-v2-base-multilingual`, local ONNX) → top-K.
Dense catches meaning ("nodepool для GPU"), sparse catches exact identifiers
(`gpu-build-nodepool`, ARNs, chart names) — both matter for infra text.

## Layout

| File                | Role                                                                |
| ------------------- | ------------------------------------------------------------------- |
| `docker-compose.yaml` | Runs Qdrant on `:6333` (REST + Dashboard) and `:6334` (gRPC)      |
| `.env.example`      | Template — copy to `.env` and put your real `OPENAI_API_KEY` there  |
| `pyproject.toml`    | Python deps (managed by `uv`)                                       |
| `vstore.py`         | Shared core: chunking, embeddings (dense+sparse), hybrid search, rerank |
| `mcp_server.py`     | MCP server with `qdrant_store`, `qdrant_find`, `qdrant_list_collections` |
| `load.py`           | Incremental bulk ingester (logical chunks, contextual headers, env/kind metadata) |
| `eval.py` + `evalset.yaml` | Retrieval quality harness — recall@K over real queries (`vs eval`) |
| `sync_code.sh`      | Incremental re-index of all code repos (`vs sync-code`)             |
| `install_git_hooks.sh` | Installs git post-merge hooks that auto-run sync-code (`vs hooks-install`) |
| `docs/refresh.sh`   | Mirrors upstream docs of DevOps tools and indexes them (`vs refresh`) |
| `.manifests/`       | Per-source ingest manifests: md5 + chunk count per file (gitignored) |
| `qdrant_storage/`   | Qdrant data on disk (gitignored)                                    |

## Collection schema (v2, hybrid)

Every collection has two named vectors per point — `dense` (OpenAI, cosine) and
`sparse` (BM25 term weights, IDF applied by Qdrant via `Modifier.IDF`) — and
keyword payload indexes on `source`, `env`, `kind`, `tags`.

Chunking is logical, not fixed-window: HCL top-level blocks, YAML documents,
markdown/asciidoc sections; token windows only as fallback. Every chunk gets a
contextual header baked into its text:

```
[source:infrastructure | path:forma/prod/eks/analytics/manifests/templates/karpenter/gpu-nodepool.yaml | env:prod | kind:helm-template]
```

`env` is inferred from path segments (dev/stage/prod/ops/global), `kind` from
the file type (terraform / yaml / helm-template / workflow / dockerfile / ...).
Both are also stored as filterable payload fields.

## One-time setup

```bash
cd ~/VectorStore
cp .env.example .env
# edit .env and put your real OPENAI_API_KEY in there

docker compose up -d
open http://localhost:6333/dashboard

# Pre-create the uv environment so the first MCP call is fast.
uv sync
```

Then add this to `~/.cursor/mcp.json` (merge with what you already have):

```json
{
  "mcpServers": {
    "vectorstore": {
      "command": "uv",
      "args": [
        "run",
        "--project",
        "/Users/litvinchuk.roman/VectorStore",
        "python",
        "/Users/litvinchuk.roman/VectorStore/mcp_server.py"
      ]
    }
  }
}
```

Restart Cursor → Settings → MCP → `vectorstore` should be green with three tools.

## Loading data

```bash
# Personal notes into the default 'knowledge' collection.
vs load ~/notes

# Infra repo into a dedicated collection.
vs load ~/WebstormProjects/infrastructure --collection infra --tags terraform eks ops

# Only specific file kinds from a big monorepo.
vs load ~/WebstormProjects/services --collection services-meta \
    --include "README*" "Dockerfile*" "*.yaml" "*.yml"

# Refresh all upstream docs mirrors (git pull + incremental re-index).
vs refresh
```

Ingest is **incremental**: `load.py` keeps a manifest per `(collection, source)`
in `.manifests/` with an md5 per file. Unchanged files are skipped (zero OpenAI
calls), changed files are re-embedded in place, files deleted from disk have
their points pruned from Qdrant. Use `--full` to force a complete re-embed.
Chunk ids are deterministic from `(collection, path, chunk_index)`, so re-runs
upsert in place and never duplicate. Bumping `CHUNKER_VERSION` in `load.py`
invalidates manifests and forces a re-chunk on the next run.

## Quality & hygiene

```bash
vs eval                 # recall@5 + MRR over evalset.yaml (run after any retrieval change)
vs eval --no-rerank     # isolate the reranker's contribution
vs audit                # near-duplicate pairs in knowledge (monthly memory GC)
vs sync-code            # incremental re-index of all code repos
vs hooks-install        # git post-merge hooks → sync-code runs on every git pull
```

A Cursor `sessionStart` hook (`~/.cursor/hooks/vectorstore-context.sh`) injects
the live collection registry + retrieval protocol into every agent session, so
the agent always knows what memory exists. (Cursor's `beforeSubmitPrompt` event
can only block/allow a prompt — per-prompt context injection is only supported
on `sessionStart`.)

## Switching models

Edit `.env`:

| Goal                  | `EMBEDDING_MODEL`         | `EMBEDDING_DIM` |
| --------------------- | ------------------------- | --------------- |
| Best quality (default)| `text-embedding-3-large`  | `1536`          |
| Maximum quality       | `text-embedding-3-large`  | `3072`          |
| Cheapest              | `text-embedding-3-small`  | `1536`          |

Changing model or dimension invalidates the existing vector space — drop the collection (Dashboard or `qdrant_list_collections` + delete) and re-ingest.

## Costs (rough)

`text-embedding-3-large` is $0.13 / 1M tokens. A 100 MB markdown corpus is ~25M tokens → ~$3.25 for a full re-ingest. Search calls are billed identically per query (a query is just an embedding).

## Useful commands

```bash
# Stop / start Qdrant
docker compose -f ~/VectorStore/docker-compose.yaml down
docker compose -f ~/VectorStore/docker-compose.yaml up -d

# Tail logs
docker compose -f ~/VectorStore/docker-compose.yaml logs -f

# Run the MCP server manually (for debugging)
uv run --project ~/VectorStore python ~/VectorStore/mcp_server.py

# Quick search from CLI
uv run --project ~/VectorStore python -c "
from qdrant_client import QdrantClient
from openai import OpenAI
import os
from dotenv import load_dotenv
load_dotenv('/Users/litvinchuk.roman/VectorStore/.env')
o = OpenAI()
q = QdrantClient(url='http://localhost:6333')
v = o.embeddings.create(model=os.environ['EMBEDDING_MODEL'], input=['karpenter gpu nodepool'], dimensions=int(os.environ['EMBEDDING_DIM'])).data[0].embedding
for h in q.search('infra', query_vector=v, limit=5):
    print(round(h.score,3), h.payload.get('path'))
"
```
