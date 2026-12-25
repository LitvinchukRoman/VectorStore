# ~/VectorStore/docs

Local mirror of upstream documentation, indexed into Qdrant.

Each subdir = one source. Layout:

```
docs/
├── refresh.sh                       # download + index orchestrator
├── karpenter/                       # ← aws/karpenter-provider-aws (website/content/en)
├── terraform-core/                  # ← hashicorp/terraform (website/docs)
├── terraform-aws/                   # ← hashicorp/terraform-provider-aws (website/docs)
├── terramate/                       # ← terramate-io/terramate (docs)
├── kubernetes/                      # ← kubernetes/website (content/en/docs)
├── argocd/                          # ← argoproj/argo-cd (docs)
├── helm/                            # ← helm/helm-www (content/en/docs)
├── github-actions/                  # ← github/docs (content/actions)
├── actionlint/                      # ← rhysd/actionlint (docs) — GA antipatterns
├── docker-docs/                     # ← docker/docs (content)
├── hadolint-wiki/                   # ← hadolint/hadolint.wiki — Dockerfile antipatterns
├── aws-lambda-powertools/           # ← aws-powertools/powertools-lambda-python (docs)
├── victoriametrics/                 # ← VictoriaMetrics/VictoriaMetrics (docs, incl. VictoriaLogs)
├── eks-best-practices/              # ← aws/aws-eks-best-practices (latest/bpg, AsciiDoc)
├── eksctl/                          # ← eksctl-io/eksctl (userdocs/src)
├── aws-load-balancer-controller/    # ← kubernetes-sigs/aws-load-balancer-controller (docs)
├── external-dns/                    # ← kubernetes-sigs/external-dns (docs)
├── cert-manager/                    # ← cert-manager/website (content/docs)
├── grafana/                         # ← grafana/grafana (docs/sources)
├── prometheus/                      # ← prometheus/prometheus (docs)
└── alertmanager/                    # ← prometheus/alertmanager (doc)
```

Why git sparse-clone? Almost every modern project keeps its docs as Markdown in
the same repo as code. Sparse-clone pulls only that folder (a few MB) instead of
the full repo (hundreds of MB).

## Usage

```bash
# Download + index everything in the default list (preferred entry point)
vs refresh

# Only a few sources (function names from refresh.sh)
vs refresh karpenter argocd

# Only download, do not index yet
FETCH_ONLY=1 vs refresh
```

The script is idempotent: a second run does a git fetch+reset instead of
re-cloning, and indexing is **incremental** — `load.py` keeps a per-source
manifest in `~/VectorStore/.manifests/` and only re-embeds files whose content
changed; files deleted upstream are pruned from Qdrant. A no-change refresh
costs $0 in OpenAI calls.

## Collections produced

| Collection             | Sources                                                                                       |
| ---------------------- | --------------------------------------------------------------------------------------------- |
| `docs-karpenter`       | karpenter                                                                                     |
| `docs-terraform`       | terraform-core, terraform-aws, terramate                                                      |
| `docs-k8s`             | kubernetes, aws-load-balancer-controller, external-dns, cert-manager                          |
| `docs-argocd`          | argocd                                                                                        |
| `docs-helm`            | helm                                                                                          |
| `docs-github-actions`  | github-actions, actionlint                                                                    |
| `docs-docker`          | docker-docs, hadolint-wiki                                                                    |
| `docs-aws`             | aws-lambda-powertools, eks-best-practices, eksctl                                             |
| `docs-observability`   | victoriametrics (incl. VictoriaLogs), grafana, prometheus, alertmanager                       |
| `docs-algorithms`      | cp-algorithms, the-algorithms-python, the-algorithms-typescript                               |
| `docs-distributed`     | distsys-class, etcd, cockroach-rfcs, redis, awesome-database-learning                         |
| `docs-security`        | owasp-cheatsheets, owasp-asvs, bandit, eslint-plugin-security                                 |
| `docs-typescript`      | typescript-website, nodejs                                                                    |
| `docs-react`           | react-dev, nextjs                                                                             |
| `docs-python`          | cpython (Doc/library)                                                                         |

## Adding a new source

1. Find the repo and the path to its docs (usually `docs/`, `website/docs/`, or `content/`).
2. Edit `refresh.sh`, add a function like:
   ```bash
   karpenter_core() {
     sparse_clone karpenter-core \
       https://github.com/kubernetes-sigs/karpenter.git \
       website/content/en
     ingest karpenter-core docs-karpenter karpenter k8s
   }
   ```
3. Add the function name to `SOURCES=(…)`.
4. Run `vs refresh <function_name>`.
5. Add a row to `~/.cursor/rules/vectorstore.mdc` so the Cursor agent knows
   what's inside the new collection.

## Other download strategies (when there is no docs in the repo)

If a project's docs only live on a website (no markdown source), use one of:

- **Static site mirror** — `wget --mirror --convert-links --adjust-extension --page-requisites --no-parent <URL>`. Produces HTML, which `load.py` will also ingest, but the noise/quality ratio is worse than markdown. Strip nav/footer first if you can.
- **HTML → markdown** — pipe through `pandoc -f html -t markdown_strict` after `wget`.
- **API/SDK reference** — many SDKs have a Sphinx/MkDocs source repo. Search GitHub for `<project>/docs`.
- **PDF** — convert with `pdftotext file.pdf file.txt` then drop into `docs/<name>/`.

For most popular DevOps tooling, the GitHub source path approach in `refresh.sh`
is enough.
