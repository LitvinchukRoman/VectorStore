#!/usr/bin/env bash
# install_git_hooks.sh — drop a post-merge hook into each indexed code repo so
# that `git pull` automatically re-indexes the repo (incremental, background).
#
# Usage: ./install_git_hooks.sh
#
# The hook is additive: if a post-merge hook already exists it is left alone
# (a warning is printed) unless it was installed by this script.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
W="$HOME/WebstormProjects"
MARKER="# vectorstore-sync-hook"

# gitops/ and services/ are folders of nested git repos, not repos themselves —
# hooks go into the nested repos that matter. sync_code.sh maps any nested path
# back to the right collection via its prefix match.
REPOS=(
  "$W/infrastructure"
  "$W/gitops/argocd-dev-manifests"
  "$W/gitops/argocd-prod-manifests"
  "$W/gitops/argocd-gpu-manifests"
  "$W/infrastructure-ovh"
  "$W/github-actions"
  "$W/services/pdfguru-automation"
)

for repo in "${REPOS[@]}"; do
  gitdir="$repo/.git"
  if [[ ! -d "$gitdir" ]]; then
    echo "skip $repo: not a git repo"
    continue
  fi
  hook="$gitdir/hooks/post-merge"
  if [[ -f "$hook" ]] && ! grep -q "$MARKER" "$hook"; then
    echo "WARN $repo: post-merge hook already exists and is not ours — skipping"
    continue
  fi
  cat > "$hook" <<EOF
#!/usr/bin/env bash
$MARKER
# Re-index this repo into VectorStore after every git pull/merge.
# Incremental (md5 manifests): a no-change run is free. Runs in background
# so it never slows down the pull.
nohup "$HERE/sync_code.sh" "$repo" >> /tmp/vectorstore-sync.log 2>&1 &
EOF
  chmod +x "$hook"
  echo "installed post-merge hook → $repo"
done

echo "done. Sync log: /tmp/vectorstore-sync.log"
