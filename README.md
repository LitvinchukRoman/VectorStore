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
| `mcp_server.py`     | MCP server with `qdrant_find`, `qdrant_store`, `qdrant_retire`, `qdrant_list_collections` |
| `load.py`           | Incremental bulk ingester (logical chunks, contextual headers, env/kind metadata) |
| `eval.py` + `evalset*.yaml` | Search quality benchmark (`vs eval`). `evalset.knowledge.yaml` is private (gitignored) |
| `gen_evalset.py`    | Builds the `knowledge` benchmark cases                              |
| `impact.py`         | Does the agent use what it finds? Passive, from chats (`vs impact`) |
| `vslog.py`          | Structured logs with rotation, metrics history (`vs log`)           |
| `doctor.py`         | Health report (`vs doctor`)                                         |
| `backup.py`         | Backup / restore of notes (`vs backup`, `vs restore`)               |
| `maintain.py`       | Hourly scheduler: sync, backup, impact, docs, log cleanup (`vs maintain`) |
| `migrate_dates.py`  | One-off: gave old notes their dates                                 |
| `scan.py`           | Security gate — gitleaks + trivy + semgrep → PASS/FAIL verdict (`vs scan`) |
| `sync_repos.conf`   | Which repos to index (gitignored; template: `sync_repos.example.conf`) |
| `sync_code.sh`      | Incremental re-index of all code repos (`vs sync-code`)             |
| `install_git_hooks.sh` | Installs git post-merge hooks that auto-run sync-code (`vs hooks-install`) |
| `docs/refresh.sh`   | Mirrors upstream docs of DevOps tools and indexes them (`vs refresh`) |
| `.manifests/`       | Per-source ingest manifests: md5 + chunk count per file (gitignored) |
| `logs/` `metrics/` `backups/` | Runtime data (gitignored)                                 |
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

Restart Cursor → Settings → MCP → `vectorstore` should be green with four tools.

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

## Notes: dates and lifecycle

Every note in `knowledge` has `created_at`, `updated_at`, `status` (`active` /
`superseded`) and optionally `env`, `supersedes`, `superseded_by`.

- The date is set on write. Search returns `id`, `created_at`, `age_days`, `status`.
- `supersedes=[id]` (CLI: `--supersedes ID`) replaces old notes: they stop showing
  up in search but stay in the store (`vs find --all`).
- `qdrant_retire` / `vs retire <id> "<why>"` hides a wrong note without replacement.
- A near-duplicate (cosine >= 0.92) is not stored; the tool returns the existing note.
- A `verify` field in a hit = the note describes a temporary state and is older than
  14 days: check the live system.

## Backup

```bash
vs backup               # all notes → iCloud Drive/Backups/VectorStore (and ./backups)
vs backup --list
vs restore latest --collection knowledge --missing-only   # only notes that are gone
vs restore latest --collection knowledge_test             # full copy to look at
```

About 1 MB per copy: text and metadata, no vectors (restore re-embeds, costs cents).
Kept: 14 daily, 8 weekly, 12 monthly. Another folder: `VS_BACKUP_DIR`. Without iCloud
Drive the copy stays in `./backups` and `vs doctor` warns. `.env` is never copied.

## Logs

```bash
vs log                  # last 20 events
vs log find -n 50       # searches: query, hits, time per stage
vs log errors --trace   # failures with tracebacks
vs doctor               # backup age, index lag per repo, latency, errors, benchmarks
```

`logs/events.jsonl` rotates at 5 MB (4 files), `logs/query/YYYY-MM.jsonl` keeps 12
months, Qdrant container logs are capped at 30 MB.

## Schedule

`vs maintain install` adds an hourly LaunchAgent that runs only what is due: code
sync every 3 h, backup daily, `vs impact` and docs refresh weekly, log cleanup
monthly. The Cursor `stop` hook also re-indexes the repos the agent has just edited,
so uncommitted local changes are searchable. All syncs share one lock.

## Quality & hygiene

```bash
vs eval --compare       # search quality vs the previous run (run after any search change)
vs eval --history       # all past runs
vs impact --weeks 12    # share of searches whose notes the agent really used
vs audit                # near-duplicate notes
vs audit --stale        # old temporary-state notes, paths that no longer exist
vs sync-code            # incremental re-index of all code repos
vs hooks-install        # git post-merge hooks → sync-code runs on every git pull
```

### Tuning the reranker

Knobs (env or `.env`): `RERANK_TOP_N`, `RERANK_DOC_CHARS`, `RERANK_WINDOW`, `RERANK_BATCH`,
`RERANK_MODEL`. Try one: `RERANK_TOP_N=30 vs eval --label n30 --against after`.

Measured 2026-12-25 on 222 cases (M3 Pro, CPU):

| config | knowledge recall@5 / MRR | code+docs MRR | p50 |
| --- | --- | --- | --- |
| old: 40 candidates, first 1000 chars, batch 64 | 0.938 / 0.784 | 0.902 | 8.4 s |
| no reranker | 0.960 / 0.827 | 0.897 | 0.2 s |
| **current: 20 candidates, smart window, batch 1** | 0.972 / 0.843 | 0.906 | 2.6 s |

- Reading only the first 1000 characters was worse than no reranker: long notes lost
  facts from their second half. The smart window reads the opening plus the fragment
  richest in query words.
- `bge-reranker-base` scored higher on `knowledge` (MRR 0.859, 15 candidates) but only through the 15
  stale cases, and lower on code and docs (0.824). MiniLM-L-12: 0.817.
- CoreML fails on the jina model (onnxruntime 1.27).

### Continuous improvement & performance

```bash
vs mine                 # turn real logged queries into eval candidates + find zero-hit gaps
vs mine --append        # append the candidates straight into evalset.yaml (then tighten)
vs warmup               # preload sparse + reranker models (also auto-warmed on MCP start)
vs index-chats          # index Cursor chat transcripts into the `chats` collection
vs index-chats --project foo   # only projects whose dir name contains "foo"
```

Every `qdrant_find` (MCP + CLI) is appended to `logs/query/`; `vs mine`
aggregates it into `evalset.yaml` candidates and surfaces retrieval gaps. Chat
transcripts are extracted (text only, secrets scrubbed) to `~/.vectorstore/chats`
and indexed as `chats`, so the agent can recall "what did we do about X before".

A Cursor `sessionStart` hook (`~/.cursor/hooks/vectorstore-context.sh`) injects
the live collection registry + retrieval protocol into every agent session, so
the agent always knows what memory exists. (Cursor's `beforeSubmitPrompt` event
can only block/allow a prompt — per-prompt context injection is only supported
on `sessionStart`.)

## Security gate (`vs scan`)

Walk into any repo, run one command, get a professional **PASS/FAIL** verdict on
whether it is safe to ship — a local twin of a CI security gate. It orchestrates
three best-in-class open-source scanners (no wheel reinvented):

```bash
vs scan                    # scan current repo (gate = fail-on high)
vs scan ~/path/to/repo     # scan another repo
vs scan --strict --explain # medium + WARNINGs fail too; print every finding
vs scan --fail-on critical --json   # CI-friendly (exit 0/1/2, JSON report)
vs scan --install          # brew/uv-install the native scanners once
```

| scanner    | catches                                             | resolution order          |
| ---------- | --------------------------------------------------- | ------------------------- |
| `gitleaks` | committed secrets (tokens, keys, passwords)         | binary → docker           |
| `trivy`    | dependency CVEs (SCA) + IaC misconfig + secrets     | binary → docker           |
| `semgrep`  | deep SAST — dangerous constructs / OWASP antipatterns | binary → `uvx` → docker |

A committed secret is always a hard fail; everything else is gated by
`--fail-on` (default `high`). Missing tools are **skipped, not failed**, so the
command works on a fresh machine and gets deeper as you install more. Pair its
findings with the `docs-security` collection (`tag="antipatterns"`) to explain
*why* each finding is dangerous.

## Dev knowledge base (algorithms, distributed systems, security)

Beyond the DevOps/infra collections, `docs-*` now also covers software
engineering, so Cursor can reason about application code and system design:

- **`docs-algorithms`** — `cp-algorithms` (theory + use cases, incl. Dijkstra) +
  `TheAlgorithms/{Python,TypeScript}` (reference implementations).
- **`docs-distributed`** — `aphyr/distsys-class` (fundamentals) + etcd (Raft) +
  CockroachDB RFCs (MVCC, distributed txns, durability) + Redis (persistence) +
  `pingcap/awesome-database-learning` (seminal papers).
- **`docs-security`** — OWASP Cheat Sheets + ASVS + bandit + eslint-security.
- **`docs-typescript` / `docs-react` / `docs-python`** — language/framework docs.

Populate them with `vs refresh` (see the table in `docs/README.md`). The
ingester now understands `.mdx` (React/Next) and chunks source code on
function/class boundaries, not blind token windows.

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
