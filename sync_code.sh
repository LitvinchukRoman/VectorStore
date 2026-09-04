#!/usr/bin/env bash
# sync_code.sh — incremental re-index of the user's code repos.
#
# Usage:
#   ./sync_code.sh              # all repos below
#   ./sync_code.sh <repo-path>  # only the repo containing/equal to this path
#
# Cheap by design: load.py skips unchanged files via md5 manifests, so a
# no-change run costs zero OpenAI calls. Safe to run from git post-merge hooks.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
VS="$HERE/vs"
W="$HOME/WebstormProjects"

# repo|collection|extra-args (tags etc). One line per source.
REPOS=$(cat <<EOF
$W/infrastructure|infra|--tags aws terramate terraform eks
$W/gitops|gitops|--tags argocd gitops
$W/infrastructure-ovh|infra-ovh|--tags ovh k8s helm terramate
$W/github-actions|github-actions|--tags ci cd github-actions
$W/services/pdfguru-automation|pdfguru-automation|--tags playwright e2e tests pdfguru
$W/services|services-meta|--tags services microservices --include README* Dockerfile* *.yaml *.yml
EOF
)

filter="${1:-}"

while IFS='|' read -r repo collection extra; do
  [[ -z "$repo" ]] && continue
  if [[ -n "$filter" ]]; then
    # match if the filter path is inside this repo or vice versa
    case "$filter" in
      "$repo"|"$repo"/*) ;;
      *) [[ "$repo" == "$filter"* ]] || continue ;;
    esac
  fi
  if [[ ! -d "$repo" ]]; then
    echo "skip $repo: not on disk" >&2
    continue
  fi
  echo "→ sync $repo → $collection"
  # shellcheck disable=SC2086
  "$VS" load "$repo" --collection "$collection" $extra
done <<< "$REPOS"

echo "sync-code done."
