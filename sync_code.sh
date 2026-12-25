#!/usr/bin/env bash
# sync_code.sh — incremental re-index of the user's code repos.
#
# Usage:
#   ./sync_code.sh              # all repos below
#   ./sync_code.sh <repo-path>  # only the repo containing/equal to this path
#   ./sync_code.sh --list       # print the table below
#
# Cheap by design: load.py skips unchanged files via md5 manifests, so a
# no-change run costs zero OpenAI calls. Safe to run from git post-merge hooks.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
VS="$HERE/vs"

# repo|collection|extra-args (tags etc). One line per source, kept out of git.
CONF="${VS_REPOS_CONF:-$HERE/sync_repos.conf}"
if [[ ! -f "$CONF" ]]; then
  echo "no $CONF: copy sync_repos.example.conf and list your repos" >&2
  exit 2
fi
REPOS=$(sed -e '/^[[:space:]]*#/d' -e '/^[[:space:]]*$/d' -e "s|^~/|$HOME/|" "$CONF")

if [[ "${1:-}" == "--list" ]]; then  # used by `vs doctor`
  printf '%s\n' "$REPOS"
  exit 0
fi

filter="${1:-}"
failed=0

while IFS='|' read -r repo collection extra; do
  [[ -z "$repo" ]] && continue
  if [[ -n "$filter" ]]; then
    # match if the filter path is inside this repo or vice versa
    case "$filter" in
      "$repo"|"$repo"/*) ;;
      *) [[ "$repo" == "$filter"/* ]] || continue ;;
    esac
  fi
  if [[ ! -d "$repo" ]]; then
    echo "skip $repo: not on disk" >&2
    continue
  fi
  echo "→ sync $repo → $collection"
  # set -f: patterns like README* must reach load.py unexpanded.
  set -f
  # shellcheck disable=SC2086
  "$VS" load "$repo" --collection "$collection" $extra || failed=1
  set +f
done <<< "$REPOS"

echo "sync-code done."
exit "$failed"
