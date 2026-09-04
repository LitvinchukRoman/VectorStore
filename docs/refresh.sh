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
  local dir="$HERE/$name"
  if [[ -d "$dir/.git" ]]; then
    echo "→ $name: pull"
    git -C "$dir" pull --depth=1 --ff-only
  else
    echo "→ $name: clone hadolint.wiki"
    rm -rf "$dir"
    git clone --depth=1 https://github.com/hadolint/hadolint.wiki.git "$dir"
  fi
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
)

if [[ $# -gt 0 ]]; then
  SOURCES=("$@")
fi

for s in "${SOURCES[@]}"; do
  if declare -F "$s" >/dev/null; then
    "$s"
  else
    echo "unknown source: $s" >&2
    exit 1
  fi
done

echo "done."
