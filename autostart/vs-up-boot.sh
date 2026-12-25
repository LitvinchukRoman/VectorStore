#!/usr/bin/env bash
# vs-up-boot.sh — bring the VectorStore Qdrant stack up at login.
#
# Invoked by the LaunchAgent `com.vectorstore.up` (installed via `vs autostart`)
# and, as a Cursor-native fallback, by the `workspaceOpen` hook. Idempotent and
# fail-open: it launches Docker Desktop if the daemon is down, waits for it,
# then `docker compose up -d`. Never errors out the caller.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
COMPOSE="$HERE/docker-compose.yaml"
LOG="${TMPDIR:-/tmp}/vectorstore-autostart.log"

exec >>"$LOG" 2>&1
echo "=== $(date '+%Y-%m-%d %H:%M:%S') vs-up-boot ==="

# Already healthy? nothing to do.
if curl -fsS --max-time 2 http://localhost:6333/healthz >/dev/null 2>&1; then
  echo "qdrant already healthy — noop"
  exit 0
fi

# Ensure the Docker daemon is running (launch Docker Desktop if needed).
if ! docker info >/dev/null 2>&1; then
  echo "docker daemon down — launching Docker Desktop"
  open -a Docker 2>/dev/null || true
  for _ in $(seq 1 60); do          # up to ~5 min
    docker info >/dev/null 2>&1 && break
    sleep 5
  done
fi

if ! docker info >/dev/null 2>&1; then
  echo "docker still unavailable after wait — giving up (will retry next login/workspace open)"
  exit 0
fi

echo "bringing up qdrant via docker compose"
docker compose -f "$COMPOSE" up -d || echo "compose up failed (non-fatal)"

# Best-effort readiness log.
for _ in $(seq 1 12); do
  if curl -fsS --max-time 2 http://localhost:6333/healthz >/dev/null 2>&1; then
    echo "qdrant healthy ✓"
    break
  fi
  sleep 2
done
echo "done"
exit 0
