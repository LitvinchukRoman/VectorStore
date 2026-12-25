#!/usr/bin/env bash
# ~/VectorStore/docs/refresh.sh
#
# Pulls (or sparse-clones) the docs subdir of well-known projects into
# ~/VectorStore/docs/<name>/, then indexes each into its own collection.
#
# Usage:
#   ./refresh.sh                      # everything below
#   ./refresh.sh karpenter argocd     # only the listed sources
#   FETCH_ONLY=1 ./refresh.sh         # download but don't run `vs load`
#
# Add a new source: copy the karpenter() function, change the variables,
# and add the function name to SOURCES.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VS="${VS:-$HOME/VectorStore/vs}"

# Give up on a dead connection (e.g. after the Mac slept) instead of hanging.
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4}"
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60

# Preflight: if we're going to embed (not FETCH_ONLY), Qdrant must be up — else
# every `vs load` below crashes with a connection-refused traceback per source.
if [[ -z "${FETCH_ONLY:-}" ]] && ! curl -fsS --max-time 2 "http://localhost:6333/healthz" >/dev/null 2>&1; then
  echo "✗ Qdrant is not running — run 'vs up' first, then re-run refresh." >&2
  echo "  (or 'FETCH_ONLY=1 $0 ...' to only download/update the mirrors)." >&2
  exit 2
fi

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

# sparse-clone or pull only a subdirectory of a git repo into ./<name>/
# usage: sparse_clone <name> <git_url> <subdir-in-repo> [branch]
sparse_clone() {
  local name="$1" url="$2" subdir="$3" branch="${4:-}"
  local dir="$HERE/$name"

  if [[ -d "$dir/.git" ]]; then
    echo "→ $name: update"
    # fetch+reset instead of pull: shallow clones choke on upstream force-pushes
    local head
    head="$(git -C "$dir" rev-parse --abbrev-ref HEAD)"
    git -C "$dir" fetch --depth=1 origin "$head"
    git -C "$dir" reset --hard FETCH_HEAD --quiet
    return
  fi

  echo "→ $name: sparse-clone $url ($subdir)"
  rm -rf "$dir"
  git clone --filter=blob:none --no-checkout --depth=1 ${branch:+--branch "$branch"} "$url" "$dir"
  git -C "$dir" sparse-checkout init --cone
  git -C "$dir" sparse-checkout set "$subdir"
  git -C "$dir" checkout
}

# shallow-clone the WHOLE repo into ./<name>/ — for sources whose content is not
# confined to a single subdir (single-file repos, code repos organised by topic).
# usage: full_clone <name> <git_url> [branch]
full_clone() {
  local name="$1" url="$2" branch="${3:-}"
  local dir="$HERE/$name"

  if [[ -d "$dir/.git" ]]; then
    echo "→ $name: update"
    local head
    head="$(git -C "$dir" rev-parse --abbrev-ref HEAD)"
    git -C "$dir" fetch --depth=1 origin "$head"
    git -C "$dir" reset --hard FETCH_HEAD --quiet
    return
  fi

  echo "→ $name: clone $url"
  rm -rf "$dir"
  git clone --depth=1 ${branch:+--branch "$branch"} "$url" "$dir"
}

ingest() {
  local name="$1" collection="$2"; shift 2
  if [[ -n "${FETCH_ONLY:-}" ]]; then
    echo "  (FETCH_ONLY=1, skipping vs load)"
    return
  fi
  "$VS" load "$HERE/$name" --collection "$collection" --tags "$@"
}

# --------------------------------------------------------------------------
# sources (add your own below)
# --------------------------------------------------------------------------

karpenter() {
  # Only the current docs: website/content/en also carries preview/ and one
  # copy per released version (v1.11, v1.12, ...) — 3-4x duplicate chunks that
  # crowd out top-K diversity.
  sparse_clone karpenter \
    https://github.com/aws/karpenter-provider-aws.git \
    website/content/en/docs
  ingest karpenter docs-karpenter karpenter eks aws k8s
}

terraform_core() {
  sparse_clone terraform-core \
    https://github.com/hashicorp/terraform.git \
    website/docs
  ingest terraform-core docs-terraform terraform hashicorp
}

terraform_aws() {
  sparse_clone terraform-aws \
    https://github.com/hashicorp/terraform-provider-aws.git \
    website/docs
  ingest terraform-aws docs-terraform terraform aws provider
}

terramate() {
  sparse_clone terramate \
    https://github.com/terramate-io/terramate.git \
    docs
  ingest terramate docs-terraform terramate terraform
}

kubernetes() {
  sparse_clone kubernetes \
    https://github.com/kubernetes/website.git \
    content/en/docs
  ingest kubernetes docs-k8s kubernetes k8s
}

argocd() {
  sparse_clone argocd \
    https://github.com/argoproj/argo-cd.git \
    docs
  ingest argocd docs-argocd argocd gitops
}

helm() {
  # helm-www moved to Docusaurus: English docs live in docs/ now.
  sparse_clone helm \
    https://github.com/helm/helm-www.git \
    docs
  ingest helm docs-helm helm k8s
}

github_actions() {
  sparse_clone github-actions \
    https://github.com/github/docs.git \
    content/actions
  ingest github-actions docs-github-actions github-actions ci cd
}

actionlint() {
  # Linter for GitHub Actions. `docs/checks.md` lists every rule with rationale
  # ("this is bad because..."). Best source of GA antipatterns.
  sparse_clone actionlint \
    https://github.com/rhysd/actionlint.git \
    docs
  ingest actionlint docs-github-actions actionlint github-actions ci linter antipatterns
}

docker_docs() {
  # Official mirror of docs.docker.com. Covers Dockerfile reference, build
  # best practices, BuildKit, multi-stage, caching.
  sparse_clone docker-docs \
    https://github.com/docker/docs.git \
    content
  ingest docker-docs docs-docker docker dockerfile build buildkit best-practices
}

hadolint_wiki() {
  # GitHub wikis live in a separate `<repo>.wiki.git` repo; no sparse-checkout
  # needed (it's tiny). Each rule (DL3007, DL3025, ...) is a page that
  # explains "why this is bad and how to fix it".
  local name=hadolint-wiki
  full_clone "$name" https://github.com/hadolint/hadolint.wiki.git
  ingest "$name" docs-docker hadolint dockerfile linter antipatterns
}

aws_lambda_powertools() {
  sparse_clone aws-lambda-powertools \
    https://github.com/aws-powertools/powertools-lambda-python.git \
    docs
  ingest aws-lambda-powertools docs-aws aws lambda python powertools
}

victoriametrics() {
  sparse_clone victoriametrics \
    https://github.com/VictoriaMetrics/VictoriaMetrics.git \
    docs
  ingest victoriametrics docs-observability vm victoriametrics observability
}

ollama() {
  sparse_clone ollama \
    https://github.com/ollama/ollama.git \
    docs
  ingest ollama docs-ai ollama llm ai
}

eks_best_practices() {
  # Official EKS Best Practices Guide. Source moved to AsciiDoc under latest/bpg
  # (published on docs.aws.amazon.com/eks/latest/best-practices/).
  sparse_clone eks-best-practices \
    https://github.com/aws/aws-eks-best-practices.git \
    latest/bpg
  ingest eks-best-practices docs-aws eks aws best-practices
}

eksctl() {
  sparse_clone eksctl \
    https://github.com/eksctl-io/eksctl.git \
    userdocs/src
  ingest eksctl docs-aws eksctl eks aws
}

aws_lb_controller() {
  sparse_clone aws-load-balancer-controller \
    https://github.com/kubernetes-sigs/aws-load-balancer-controller.git \
    docs
  ingest aws-load-balancer-controller docs-k8s alb aws k8s ingress
}

external_dns() {
  sparse_clone external-dns \
    https://github.com/kubernetes-sigs/external-dns.git \
    docs
  ingest external-dns docs-k8s external-dns dns k8s
}

cert_manager() {
  sparse_clone cert-manager \
    https://github.com/cert-manager/website.git \
    content/docs
  ingest cert-manager docs-k8s cert-manager tls k8s
}

grafana() {
  sparse_clone grafana \
    https://github.com/grafana/grafana.git \
    docs/sources
  ingest grafana docs-observability grafana observability
}

prometheus() {
  sparse_clone prometheus \
    https://github.com/prometheus/prometheus.git \
    docs
  ingest prometheus docs-observability prometheus observability
}

alertmanager() {
  sparse_clone alertmanager \
    https://github.com/prometheus/alertmanager.git \
    doc
  ingest alertmanager docs-observability alertmanager prometheus observability
}

# ==========================================================================
# DEV base: algorithms & data structures, distributed systems, security, langs
# ==========================================================================

# --- algorithms & data structures (docs-algorithms) -----------------------

cp_algorithms() {
  # The single strongest markdown source of algorithm/DS theory WITH use cases
  # and complexity analysis (Dijkstra, max-flow, DP, strings, geometry, ...).
  # MathJax formulas survive as text; content lives in src/<topic>/*.md.
  sparse_clone cp-algorithms \
    https://github.com/cp-algorithms/cp-algorithms.git \
    src
  ingest cp-algorithms docs-algorithms algorithms dsa data-structures theory
}

the_algorithms_python() {
  # Reference implementations organised by topic — "how do I implement X".
  # Code-aware chunking (vstore._split_code) keeps functions whole.
  full_clone the-algorithms-python https://github.com/TheAlgorithms/Python.git
  ingest the-algorithms-python docs-algorithms algorithms python implementation
}

the_algorithms_typescript() {
  full_clone the-algorithms-typescript https://github.com/TheAlgorithms/TypeScript.git
  ingest the-algorithms-typescript docs-algorithms algorithms typescript implementation
}

# --- distributed systems / durability / CS fundamentals (docs-distributed) -

distsys_class() {
  # Kyle Kingsbury (Jepsen) "An Introduction to Distributed Systems" — the
  # theoretical framework: time, ordering, clocks, faults, CAP, consistency,
  # consensus. One long README.markdown; content is at repo root.
  full_clone distsys-class https://github.com/aphyr/distsys-class.git
  ingest distsys-class docs-distributed distributed fundamentals theory consensus
}

etcd_docs() {
  # Only the current docs (content/en/docs/{next} + versioned copies bloat top-K,
  # same problem as karpenter). Raft, leases, MVCC store, durability guarantees.
  sparse_clone etcd \
    https://github.com/etcd-io/website.git \
    content/en/docs/next
  ingest etcd docs-distributed etcd raft consensus durability
}

cockroach_rfcs() {
  # CockroachDB design RFCs — production-grade rationale for Raft, MVCC,
  # distributed transactions, parallel commits, follower reads, durability.
  sparse_clone cockroach-rfcs \
    https://github.com/cockroachdb/cockroach.git \
    docs/RFCS
  ingest cockroach-rfcs docs-distributed cockroachdb distributed-sql raft mvcc durability
}

redis_docs() {
  # redis-doc is archived; docs now live in redis/docs. content/operate covers
  # persistence (RDB/AOF), replication, cluster — the durability surface.
  sparse_clone redis \
    https://github.com/redis/docs.git \
    content/operate
  ingest redis docs-distributed redis persistence replication durability
}

db_learning() {
  # pingcap/awesome-database-learning — curated map of DB internals & the
  # seminal papers/theorists (Lamport, Raft, Dynamo, Bigtable, Spanner, ...).
  full_clone awesome-database-learning https://github.com/pingcap/awesome-database-learning.git
  ingest awesome-database-learning docs-distributed databases internals theory papers
}

# --- application security (docs-security) ---------------------------------

owasp_cheatsheets() {
  # OWASP Cheat Sheet Series — the canonical "how to do it securely" reference.
  sparse_clone owasp-cheatsheets \
    https://github.com/OWASP/CheatSheetSeries.git \
    cheatsheets
  ingest owasp-cheatsheets docs-security security owasp
}

owasp_asvs() {
  # Application Security Verification Standard 5.0 — requirement chapters.
  sparse_clone owasp-asvs \
    https://github.com/OWASP/ASVS.git \
    5.0/en
  ingest owasp-asvs docs-security security owasp asvs
}

bandit_docs() {
  # Python SAST: each plugin page explains a vulnerability class + fix.
  sparse_clone bandit \
    https://github.com/PyCQA/bandit.git \
    docs
  ingest bandit docs-security security python linter antipatterns
}

eslint_security() {
  # JS/TS security lint: docs/rules/*.md, each rule explained.
  sparse_clone eslint-plugin-security \
    https://github.com/eslint-community/eslint-plugin-security.git \
    docs
  ingest eslint-plugin-security docs-security security javascript typescript antipatterns
}

# --- language / framework docs (docs-typescript / docs-react / docs-python) -

typescript_handbook() {
  sparse_clone typescript-website \
    https://github.com/microsoft/TypeScript-Website.git \
    packages/documentation/copy/en v2
  ingest typescript-website docs-typescript typescript
}

nodejs_api() {
  sparse_clone nodejs \
    https://github.com/nodejs/node.git \
    doc/api
  ingest nodejs docs-typescript node runtime
}

react_docs() {
  # react.dev content is .mdx (needs load.py EXTENSIONS + vstore .mdx routing).
  sparse_clone react-dev \
    https://github.com/reactjs/react.dev.git \
    src/content
  ingest react-dev docs-react react frontend
}

nextjs_docs() {
  # Next.js docs are .mdx on the canary branch.
  sparse_clone nextjs \
    https://github.com/vercel/next.js.git \
    docs canary
  ingest nextjs docs-react nextjs frontend
}

python_stdlib() {
  # CPython stdlib reference (reStructuredText). Doc/library only, to skip the
  # C-API / build docs that carry little app-dev signal.
  sparse_clone cpython \
    https://github.com/python/cpython.git \
    Doc/library
  ingest cpython docs-python python stdlib
}

# Add more sources here. Example:
#   karpenter_core() { sparse_clone karpenter-core https://github.com/kubernetes-sigs/karpenter.git website/content/en; ingest karpenter-core docs-karpenter karpenter k8s ; }

# --------------------------------------------------------------------------
# Default set (override via positional args)
# --------------------------------------------------------------------------

SOURCES=(
  karpenter
  terraform_core
  terraform_aws
  terramate
  kubernetes
  argocd
  helm
  github_actions
  actionlint
  docker_docs
  hadolint_wiki
  aws_lambda_powertools
  victoriametrics
  eks_best_practices
  eksctl
  aws_lb_controller
  external_dns
  cert_manager
  grafana
  prometheus
  alertmanager
  # --- dev base: algorithms & data structures ---
  cp_algorithms
  the_algorithms_python
  the_algorithms_typescript
  # --- dev base: distributed systems / durability / CS fundamentals ---
  distsys_class
  etcd_docs
  cockroach_rfcs
  redis_docs
  db_learning
  # --- dev base: application security ---
  owasp_cheatsheets
  owasp_asvs
  bandit_docs
  eslint_security
  # --- dev base: language / framework docs ---
  typescript_handbook
  nodejs_api
  react_docs
  nextjs_docs
  python_stdlib
)

if [[ $# -gt 0 ]]; then
  SOURCES=("$@")
fi

# One broken source must not stop the others: each runs in its own subshell, and
# the script exits 1 at the end with the list of failures. (`"$s" || ...` would
# switch `set -e` off inside the function, hence the explicit set +e / rc.)
#
# DOCS_RESUME_HOURS=N skips sources refreshed successfully in the last N hours,
# so the hourly retry of `vs maintain` repeats only what failed.
STAMPS="$HERE/../logs/docs-stamps"
mkdir -p "$STAMPS"
failed=()

for s in "${SOURCES[@]}"; do
  if ! declare -F "$s" >/dev/null; then
    echo "unknown source: $s" >&2
    exit 1
  fi
  if [[ -n "${DOCS_RESUME_HOURS:-}" && -n "$(find "$STAMPS/$s" -mmin "-$((DOCS_RESUME_HOURS * 60))" 2>/dev/null)" ]]; then
    echo "→ $s: fresh, skipped"
    continue
  fi
  set +e
  ( set -e; "$s" )
  rc=$?
  set -e
  if [[ $rc -eq 0 ]]; then
    [[ -n "${FETCH_ONLY:-}" ]] || touch "$STAMPS/$s"
  else
    echo "✗ $s failed (exit $rc)" >&2
    failed+=("$s")
  fi
done

if [[ ${#failed[@]} -gt 0 ]]; then
  echo "failed sources: ${failed[*]}" >&2
  exit 1
fi
echo "done."
