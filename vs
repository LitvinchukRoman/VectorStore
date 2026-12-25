#!/usr/bin/env bash
# vs — convenience wrapper around the ~/VectorStore stack.
#
# Add to PATH:
#   echo 'export PATH="$HOME/VectorStore:$PATH"' >> ~/.zshrc
#   source ~/.zshrc
#
# Quick start:
#   vs up && vs status
#   vs load ~/notes --collection knowledge
#   vs find "anything"
#
# Full help:    vs help
# Per command:  vs help <command>   (e.g. vs help load)

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
COMPOSE=(docker compose -f "$HERE/docker-compose.yaml")
PY=(uv run --project "$HERE" python)
VERSION="0.3.0"

# ---------- colors ----------------------------------------------------------
if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  B=$'\033[1m'; D=$'\033[2m'; R=$'\033[0m'
  CY=$'\033[36m'; YE=$'\033[33m'; GR=$'\033[32m'; RD=$'\033[31m'; MA=$'\033[35m'
else
  B=""; D=""; R=""; CY=""; YE=""; GR=""; RD=""; MA=""
fi

# ---------- env snapshot ----------------------------------------------------
_envline() {
  # Read a single key from .env without sourcing (handles missing .env safely)
  local key="$1" default="$2"
  if [[ -f "$HERE/.env" ]]; then
    local v
    v="$(grep -E "^${key}=" "$HERE/.env" | head -n1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//')"
    [[ -n "$v" ]] && { printf '%s' "$v"; return; }
  fi
  printf '%s' "$default"
}

QDRANT_URL_VAL="$(_envline QDRANT_URL http://localhost:6333)"
COLLECTION_VAL="$(_envline COLLECTION_NAME knowledge)"
MODEL_VAL="$(_envline EMBEDDING_MODEL text-embedding-3-large)"
DIM_VAL="$(_envline EMBEDDING_DIM 1536)"

# ---------- help text -------------------------------------------------------
_header() {
  cat <<EOF
${B}vs${R} ${D}v${VERSION}${R} — VectorStore wrapper (Qdrant + OpenAI embeddings, MCP for Cursor)

${B}USAGE${R}
  vs ${CY}<command>${R} [args]
  vs ${CY}help${R} [command]

EOF
}

_footer() {
  cat <<EOF

${B}CURRENT CONFIG${R}  ${D}(read from $HERE/.env)${R}
  ${D}Qdrant URL:${R}     ${YE}${QDRANT_URL_VAL}${R}
  ${D}Collection:${R}     ${YE}${COLLECTION_VAL}${R}        ${D}(default when --collection is omitted)${R}
  ${D}Embedding:${R}      ${YE}${MODEL_VAL}${R} @ ${YE}${DIM_VAL}${R} dims

${B}DOCS${R}
  ${D}Project README:${R}  $HERE/README.md
  ${D}MCP config:${R}      ~/.cursor/mcp.json
  ${D}Cursor rule:${R}     ~/.cursor/rules/vectorstore.mdc
  ${D}Dashboard:${R}       ${CY}http://localhost:6333/dashboard${R}
EOF
}

_help_main() {
  _header
  cat <<EOF
${B}STACK${R}        ${D}lifecycle of the Qdrant container${R}
  ${CY}up${R}                 start Qdrant in the background
  ${CY}down${R}               stop Qdrant
  ${CY}restart${R}            restart Qdrant
  ${CY}ps${R}                 show container status
  ${CY}status${R}             health probe + container status
  ${CY}logs${R}               tail Qdrant logs (Ctrl+C to exit)
  ${CY}ui${R}                 open the Qdrant dashboard in your browser
  ${CY}sync${R}               run \`uv sync\` to (re)install python deps
  ${CY}warmup${R}             preload sparse + reranker models (fast first query)
  ${CY}autostart${R}          install/remove a login LaunchAgent that boots Qdrant
                       ${D}[install|uninstall|status] (starts on laptop login)${R}

${B}INGEST${R}       ${D}put data into the vector store${R}
  ${CY}load${R}  ${MA}<path>${R}      bulk-ingest a file or directory (incremental: unchanged
                       files are skipped, deleted files are pruned)
                       ${D}[--collection X] [--tags T...] [--include G...] [--full] [--dry-run]${R}
  ${CY}refresh${R} [${MA}src...${R}]  git-pull upstream docs mirrors + re-index changes only
                       ${D}(sources live in docs/refresh.sh; no args = all)${R}
  ${CY}watch${R} ${MA}<path>${R}      ingest a path and keep re-ingesting it every N seconds
                       ${D}[--collection X] [--tags T...] [--interval 60]${R}
  ${CY}index-chats${R}        extract Cursor chat transcripts → 'chats' collection
                       ${D}[--project SUBSTR] [--min-chars 200] (retrieve "what did we do before")${R}

${B}USE${R}          ${D}search and write from CLI${R}
  ${CY}find${R}  ${MA}"<query>"${R}   hybrid search (dense+BM25, RRF, rerank) → pretty results
                       ${D}[--collection X] [-k 5] [--tag T] [--env E] [--src S] [--no-rerank]${R}
  ${CY}note${R}  ${MA}"<text>"${R}    save a quick self-contained note
                       ${D}[--tags T...] [--source S] [--supersedes ID...] [--env E]${R}
  ${CY}retire${R} ${MA}<id> "<why>"${R} hide a wrong note that has no replacement

${B}QUALITY${R}      ${D}retrieval health${R}
  ${CY}eval${R}               search quality benchmark: recall, MRR, latency
                       ${D}[--compare] [--only COLLECTION] [--history] [--no-rerank]${R}
  ${CY}audit${R}              near-duplicate report for knowledge (memory GC helper)
                       ${D}[--threshold 0.9] | --stale [--days 30] (temporary state, broken paths)${R}
  ${CY}impact${R}             is the store useful? share of searches whose notes the agent used
                       ${D}[--weeks 12] (passive: reads chats + query log, costs nothing)${R}
  ${CY}doctor${R}             health report: backup, index lag, latency, errors, benchmarks
  ${CY}log${R}   ${MA}[kind]${R}      what happened: find|store|sync|backup|eval|impact|maintain|errors
                       ${D}[-n 20] [--json] [--trace]${R}
  ${CY}mine${R}               mine the query log → eval candidates + retrieval gaps
                       ${D}[--min-count 2] [--max 25] [--append]${R}

${B}SECURITY${R}     ${D}repo safety gate (the DevOps script)${R}
  ${CY}scan${R}  ${MA}[path]${R}      deep security scan (gitleaks + trivy + semgrep) → PASS/FAIL
                       ${D}[--fail-on critical|high|medium] [--strict] [--explain] [--json] [--install]${R}

${B}ADMIN${R}        ${D}collections / cleanup${R}
  ${CY}ls${R}                 list collections with point counts + status
  ${CY}drop${R}  ${MA}<name>${R}      delete a collection ${D}[--yes to skip prompt]${R}
  ${CY}sync-code${R}          incremental re-index of all code repos (cheap, manifest-based)
  ${CY}backup${R}             save all notes to iCloud Drive/Backups/VectorStore ${D}[--list]${R}
  ${CY}restore${R} ${MA}<file|latest>${R}  restore notes ${D}--collection X [--missing-only] [--yes]${R}
  ${CY}maintain${R}           run whatever is due: sync, backup, impact, docs, log cleanup
                       ${D}[--force JOB] | install | uninstall | status (hourly schedule)${R}
  ${CY}hooks-install${R}      install git post-merge hooks that auto-run sync-code

${B}META${R}
  ${CY}help${R}  [${MA}command${R}]    show this screen, or detailed help for one command
  ${CY}version${R}            print version
EOF
  _footer
}

_help_command() {
  local cmd="$1"
  case "$cmd" in
    up) cat <<EOF
${B}vs up${R} — start Qdrant container

  Starts the \`qdrant\` service from $HERE/docker-compose.yaml in detached mode.
  Idempotent: re-running while already up is a no-op.

${B}Example${R}
  vs up

${B}See also${R}
  vs status, vs logs, vs down
EOF
;;
    down) cat <<EOF
${B}vs down${R} — stop Qdrant container

  Stops and removes the container. Data in ./qdrant_storage is preserved.

${B}Example${R}
  vs down
EOF
;;
    restart) cat <<EOF
${B}vs restart${R} — restart Qdrant container

${B}Example${R}
  vs restart
EOF
;;
    ps) cat <<EOF
${B}vs ps${R} — show docker container status

${B}Example${R}
  vs ps
EOF
;;
    status) cat <<EOF
${B}vs status${R} — health probe + container status

  Hits ${CY}${QDRANT_URL_VAL}/healthz${R} and then runs \`docker compose ps\`.
  Use this as the first thing when something feels off.

${B}Example${R}
  vs status
EOF
;;
    logs) cat <<EOF
${B}vs logs${R} — tail Qdrant logs

  Equivalent to \`docker compose logs -f\` for the qdrant service. Ctrl+C to exit.

${B}Example${R}
  vs logs
EOF
;;
    ui) cat <<EOF
${B}vs ui${R} — open the Qdrant dashboard

  Opens ${CY}${QDRANT_URL_VAL}/dashboard${R} in your default browser.
  In the dashboard you can: browse points, filter by payload, snapshot a
  collection, run REST commands in the Console, and visualise vectors in 2D.

${B}Example${R}
  vs ui
EOF
;;
    sync) cat <<EOF
${B}vs sync${R} — re-install python dependencies

  Runs \`uv sync --project $HERE\`. Use after editing pyproject.toml or after
  pulling changes to mcp_server.py / load.py / cli.py.

${B}Example${R}
  vs sync
EOF
;;
    load) cat <<EOF
${B}vs load${R} ${MA}<path>${R} — bulk-ingest a file or directory

  Walks ${MA}<path>${R}, splits text files into ~400-token chunks (50-token overlap),
  embeds them with OpenAI, and upserts into Qdrant. Chunk ids are deterministic
  from (collection, file path, chunk index) — re-runs upsert in place, no dupes.

  Skips binary files, ${YE}.git${R}, ${YE}node_modules${R}, ${YE}.terraform${R}, ${YE}.venv${R}, ${YE}dist${R}, etc.

${B}Options${R}
  ${CY}--collection${R} ${MA}NAME${R}   target collection ${D}(default: ${COLLECTION_VAL})${R}
  ${CY}--tags${R}       ${MA}T...${R}   tags attached to every chunk's payload
  ${CY}--source${R}     ${MA}S${R}      override the "source" label ${D}(default: directory name)${R}
  ${CY}--since${R}      ${MA}N${R}      only files modified within the last N days
  ${CY}--max-tokens${R} ${MA}N${R}      chunk size in tokens ${D}(default 400)${R}
  ${CY}--overlap${R}    ${MA}N${R}      chunk overlap in tokens ${D}(default 50)${R}
  ${CY}--dry-run${R}            show what would be ingested without writing

${B}Examples${R}
  ${D}# Personal notes into the default collection${R}
  vs load ~/notes

  ${D}# Infra repo into a dedicated collection with tags${R}
  vs load ~/WebstormProjects/infrastructure --collection infra --tags aws terramate eks

  ${D}# Only files changed in the last 7 days${R}
  vs load ~/notes --since 7

  ${D}# Preview without writing${R}
  vs load ~/WebstormProjects/helm-charts --collection k8s --dry-run

${B}See also${R}
  vs refresh — update the upstream docs mirrors and re-index them
  vs watch — the same, but on a recurring interval
EOF
;;
    refresh) cat <<EOF
${B}vs refresh${R} [${MA}source...${R}] — update docs mirrors + re-index

  Runs $HERE/docs/refresh.sh: sparse-clones / git-pulls the upstream docs of
  well-known projects (karpenter, kubernetes, terraform, argocd, grafana, ...)
  and re-indexes them into their docs-* collections. Indexing is incremental —
  only files whose content changed since the last run are re-embedded, so a
  no-change refresh costs \$0 in OpenAI calls.

  Prints the collection table when done.

${B}Options${R}
  ${MA}source...${R}          only refresh the listed sources (function names in refresh.sh)
  ${CY}FETCH_ONLY=1${R}       env var: download only, skip indexing

${B}Examples${R}
  vs refresh                       ${D}# everything${R}
  vs refresh karpenter argocd      ${D}# just two sources${R}
  FETCH_ONLY=1 vs refresh          ${D}# download without embedding${R}

${B}Adding a source${R}
  Edit $HERE/docs/refresh.sh: copy an existing function, add it to SOURCES,
  then add a row to ~/.cursor/rules/vectorstore.mdc so the agent knows about it.
EOF
;;
    watch) cat <<EOF
${B}vs watch${R} ${MA}<path>${R} — periodic incremental ingest

  Re-runs \`vs load\` on ${MA}<path>${R} every ${MA}--interval${R} seconds, restricted to files
  modified within that window (\`--since interval/86400\` days). Naive but
  reliable. Ctrl+C to stop. For a true background daemon use launchd.

${B}Options${R}
  ${CY}--collection${R} ${MA}NAME${R}     target collection ${D}(default: ${COLLECTION_VAL})${R}
  ${CY}--tags${R}       ${MA}T...${R}     tags attached to every chunk
  ${CY}--interval${R}   ${MA}SECONDS${R}  re-scan interval ${D}(default 60)${R}

${B}Examples${R}
  ${D}# Every 5 min, reindex anything that changed in the infra repo${R}
  vs watch ~/WebstormProjects/infrastructure --collection infra --interval 300 --tags terramate

  ${D}# Drag-and-drop inbox: drop files here, they appear in memory within 30 s${R}
  mkdir -p ~/VectorStore/inbox
  vs watch ~/VectorStore/inbox --collection knowledge --interval 30
EOF
;;
    find) cat <<EOF
${B}vs find${R} ${MA}"<query>"${R} — semantic search

  Embeds the query with OpenAI and runs vector search against the chosen
  collection. Pretty-prints top-K hits with score, path#chunk, tags, and a
  ~280-char snippet.

${B}Options${R}
  ${CY}--collection${R} ${MA}NAME${R}   collection to search ${D}(default: ${COLLECTION_VAL})${R}
  ${CY}-k${R}, ${CY}--k${R}      ${MA}N${R}      number of results ${D}(default 5)${R}
  ${CY}--tag${R}        ${MA}T${R}      restrict to chunks containing this tag

${B}Examples${R}
  vs find "karpenter gpu nodepool"
  vs find "github runners scale set" --collection infra -k 10
  vs find "argocd appset" --collection gitops --tag argocd
  vs find "incident postmortem db" --collection knowledge --tag runbook

${B}Tip${R}
  Phrase the query like a search engine query, not a question. Short noun
  phrases beat long sentences.
EOF
;;
    note) cat <<EOF
${B}vs note${R} ${MA}"<text>"${R} — save a quick note

  Embeds and stores a single self-contained piece of text. The id is a stable
  md5 of (collection, text), so saving the exact same note twice is a no-op.

${B}Options${R}
  ${CY}--collection${R} ${MA}NAME${R}   target collection ${D}(default: ${COLLECTION_VAL})${R}
  ${CY}--tags${R}       ${MA}T...${R}   tags for later filtering
  ${CY}--source${R}     ${MA}S${R}      free-form origin label ${D}(default: cli)${R}

${B}Examples${R}
  vs note "AWS NLB target health check requires SG on instances, not on the NLB itself" \\
    --tags aws gotcha networking --source "lesson-2026-05-27"

  vs note "ADR: chose VictoriaLogs over Loki because of compression ratio" \\
    --tags decision adr observability

${B}Tip${R}
  Make the note self-contained — a future agent reading it will not see this
  chat's context.
EOF
;;
    ls) cat <<EOF
${B}vs ls${R} — list collections

  Prints all Qdrant collections with their point counts and status.
  Status \`green\` = ready. \`yellow\` = optimising. \`red\` = trouble (check \`vs logs\`).

${B}Example${R}
  vs ls
EOF
;;
    drop) cat <<EOF
${B}vs drop${R} ${MA}<name>${R} — delete a collection

  Permanently removes a collection and its vectors. Asks for confirmation
  unless ${CY}--yes${R} is passed. Use this when changing embedding model/dim, or
  when rebuilding an index from scratch.

${B}Options${R}
  ${CY}--yes${R}    skip the confirmation prompt

${B}Examples${R}
  vs drop test_collection
  vs drop infra --yes      ${D}# in scripts${R}

${B}Followup${R}
  Re-ingest with: vs load <path> --collection <name> [--tags ...]
EOF
;;
    scan) cat <<EOF
${B}vs scan${R} ${MA}[path]${R} — local security gate for a repository

  Walk into any repo, run one command, get a professional ${B}PASS/FAIL${R} verdict on
  whether it is safe to ship. A local twin of a CI security gate.
  Orchestrates three scanners:

    ${CY}gitleaks${R}   committed secrets (tokens, keys, passwords) — always a hard fail
    ${CY}trivy${R}      dependency CVEs + IaC misconfig + secrets + licenses
    ${CY}semgrep${R}    deep SAST: dangerous constructs / OWASP antipatterns

  Each tool resolves to: local binary → ${YE}uvx${R} (semgrep) → docker image. Missing
  tools are skipped (not failed), so it works on a fresh machine and gets deeper
  as you install more. Exit code 0=PASS, 1=FAIL, 2=error — drops into CI as-is.

${B}Options${R}
  ${CY}--fail-on${R} ${MA}LEVEL${R}    min severity that fails the gate: critical|high|medium ${D}(default high)${R}
  ${CY}--strict${R}         also fail on medium / semgrep WARNING
  ${CY}--explain${R}        print every finding, not just the worst 12
  ${CY}--json${R}           machine-readable report to stdout (for CI)
  ${CY}--install${R}        brew/uv-install the missing native scanners and exit
  ${CY}--no-gitleaks${R} / ${CY}--no-trivy${R} / ${CY}--no-semgrep${R}   disable one scanner

${B}Examples${R}
  ${D}# New repo triage: can I trust this code?${R}
  cd ~/some-cloned-repo && vs scan

  ${D}# Strictest gate before importing a dependency-heavy project${R}
  vs scan --strict --explain

  ${D}# CI usage${R}
  vs scan --fail-on critical --json > scan.json || echo "gate failed"

${B}First run${R}
  trivy downloads its vuln DB and semgrep fetches rule packs (network, cached
  after). Install the fast path once: ${YE}vs scan --install${R}
EOF
;;
    doctor) cat <<EOF
${B}vs doctor${R} — health + state report

  One glance to know the store is healthy: Qdrant up/down, every collection's
  point count + status, registry drift (expected-but-absent collections), empty
  collections, memory-hygiene hints, and manifest freshness.

${B}Example${R}
  vs doctor

${B}Reads as${R}
  Qdrant UP → table of collections → totals → ⚠ absent/empty → hygiene + manifest age.
  Exit 1 if Qdrant is down.

${B}See also${R}
  vs ls (bare list), vs audit (dedup), vs eval (retrieval recall@K)
EOF
;;
    autostart) cat <<EOF
${B}vs autostart${R} [${MA}install|uninstall|status${R}] — boot Qdrant at login

  Installs a macOS LaunchAgent (${YE}com.vectorstore.up${R}, RunAtLoad) that runs
  ${D}autostart/vs-up-boot.sh${R} at every login: launches Docker Desktop if the daemon
  is down, waits for it, then \`docker compose up -d\`. Idempotent and fail-open.
  A Cursor \`workspaceOpen\` hook calls the same script as a fallback when you open
  a project, so the store is up before you need it.

${B}Subcommands${R}
  ${CY}install${R}     write + load the LaunchAgent ${D}(default)${R}
  ${CY}uninstall${R}   unload + remove it
  ${CY}status${R}      show whether it is installed/loaded

${B}Examples${R}
  vs autostart install
  vs autostart status
  bash ~/VectorStore/autostart/vs-up-boot.sh   ${D}# run it once by hand${R}

${B}Log${R}
  /tmp/vectorstore-autostart.log
EOF
;;
    help|"") _help_main ;;
    version) printf 'vs %s\n' "$VERSION" ;;
    *)
      printf '%sunknown command:%s %s\n\n' "$RD" "$R" "$cmd"
      _help_main
      return 2
      ;;
  esac
}

# ---------- chat indexing ---------------------------------------------------
_index_chats() {
  # 1) extract Cursor transcripts -> ~/.cache/vectorstore-chats/*.md
  # 2) incrementally load them into the `chats` collection (reuses load.py)
  local staging="$HOME/.vectorstore/chats"
  "${PY[@]}" "$HERE/chat_index.py" "$@" || return $?
  if compgen -G "$staging/*.md" >/dev/null 2>&1; then
    "${PY[@]}" "$HERE/load.py" "$staging" --collection chats --tags chat --source chats
  else
    echo "no chats extracted — nothing to index."
  fi
}

# ---------- autostart (login LaunchAgent) -----------------------------------
_autostart() {
  local action="${1:-install}"
  local label="com.vectorstore.up"
  local plist="$HOME/Library/LaunchAgents/${label}.plist"
  local boot="$HERE/autostart/vs-up-boot.sh"
  local uid; uid="$(id -u)"
  case "$action" in
    install)
      if [[ ! -x "$boot" ]]; then
        printf '%sboot script missing/not executable:%s %s\n' "$RD" "$R" "$boot"; return 1
      fi
      mkdir -p "$HOME/Library/LaunchAgents"
      cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${boot}</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>/tmp/vectorstore-autostart.out</string>
  <key>StandardErrorPath</key><string>/tmp/vectorstore-autostart.err</string>
</dict>
</plist>
PLIST
      launchctl bootout "gui/${uid}/${label}" 2>/dev/null || true
      launchctl bootstrap "gui/${uid}" "$plist" && launchctl enable "gui/${uid}/${label}"
      printf '%s✓ installed%s LaunchAgent %s (RunAtLoad)\n' "$GR" "$R" "$label"
      printf '  %splist:%s %s\n  %sboot: %s %s\n' "$D" "$R" "$plist" "$D" "$R" "$boot"
      printf '  test now: %sbash %s%s   log: /tmp/vectorstore-autostart.log\n' "$CY" "$boot" "$R"
      ;;
    uninstall)
      launchctl bootout "gui/${uid}/${label}" 2>/dev/null || true
      rm -f "$plist"
      printf '%s✓ removed%s LaunchAgent %s\n' "$GR" "$R" "$label"
      ;;
    status)
      if [[ -f "$plist" ]]; then
        printf '%sinstalled:%s %s\n' "$GR" "$R" "$plist"
        launchctl print "gui/${uid}/${label}" 2>/dev/null | grep -E 'state =|runatload|program =' || true
      else
        printf 'not installed. Run: %svs autostart install%s\n' "$CY" "$R"
      fi
      ;;
    *) printf 'usage: vs autostart [install|uninstall|status]\n'; return 2 ;;
  esac
}

# ---------- maintain (hourly LaunchAgent) -----------------------------------
_maintain_agent() {
  local label="com.vectorstore.maintain" uid; uid="$(id -u)"
  local plist="$HOME/Library/LaunchAgents/${label}.plist"
  case "$1" in
    install)
      mkdir -p "$HOME/Library/LaunchAgents" "$HERE/logs"
      cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${HERE}/.venv/bin/python</string>
    <string>${HERE}/maintain.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>${PATH}</string>
    <key>VS_VIA</key><string>schedule</string>
  </dict>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Background</string>
  <key>LowPriorityIO</key><true/>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>${HERE}/logs/maintain.err</string>
</dict>
</plist>
PLIST
      launchctl bootout "gui/${uid}/${label}" 2>/dev/null || true
      launchctl bootstrap "gui/${uid}" "$plist"
      printf '%s✓ installed%s %s (hourly). Log: vs log maintain\n' "$GR" "$R" "$label"
      ;;
    uninstall)
      launchctl bootout "gui/${uid}/${label}" 2>/dev/null || true
      rm -f "$plist"
      printf '%s✓ removed%s %s\n' "$GR" "$R" "$label"
      ;;
    status)
      if [[ -f "$plist" ]]; then
        launchctl print "gui/${uid}/${label}" 2>/dev/null | grep -E 'state =|runs =|last exit code' || echo "installed but not loaded"
      else
        printf 'not installed. Run: %svs maintain install%s\n' "$CY" "$R"
      fi
      ;;
  esac
}

# ---------- dispatch --------------------------------------------------------
cmd="${1:-help}"; shift || true
case "$cmd" in
  up)        "${COMPOSE[@]}" up -d ;;
  down)      "${COMPOSE[@]}" down ;;
  restart)   "${COMPOSE[@]}" restart ;;
  logs)      "${COMPOSE[@]}" logs -f ;;
  ps)        "${COMPOSE[@]}" ps ;;
  status)
    printf '%s\n' "${B}→ ${QDRANT_URL_VAL}/healthz${R}"
    if curl -fsS "${QDRANT_URL_VAL}/healthz"; then
      printf '\n%shealthy%s\n\n' "$GR" "$R"
    else
      printf '%sunhealthy or unreachable%s\n\n' "$RD" "$R"
    fi
    "${COMPOSE[@]}" ps
    ;;
  ui)        open "${QDRANT_URL_VAL}/dashboard" ;;
  sync)      uv sync --project "$HERE" ;;

  load)      "${PY[@]}" "$HERE/load.py" "$@" ;;
  refresh)
    "$HERE/docs/refresh.sh" "$@"
    printf '\n'
    "${PY[@]}" "$HERE/cli.py" ls
    ;;
  eval)      "${PY[@]}" "$HERE/eval.py" "$@" ;;
  scan)      "${PY[@]}" "$HERE/scan.py" "$@" ;;
  sync-code) "$HERE/sync_code.sh" "$@" ;;
  hooks-install) "$HERE/install_git_hooks.sh" "$@" ;;
  find|note|retire|ls|drop|watch|audit|doctor|warmup|mine|log)
             "${PY[@]}" "$HERE/cli.py" "$cmd" "$@" ;;
  backup)    "${PY[@]}" "$HERE/backup.py" backup "$@" ;;
  restore)   "${PY[@]}" "$HERE/backup.py" restore "$@" ;;
  impact)    "${PY[@]}" "$HERE/impact.py" "$@" ;;
  maintain)
    case "${1:-}" in
      install|uninstall|status) _maintain_agent "$1" ;;
      *) "${PY[@]}" "$HERE/maintain.py" "$@" ;;
    esac
    ;;
  index-chats) _index_chats "$@" ;;
  autostart) _autostart "$@" ;;

  help|-h|--help)
    if [[ $# -gt 0 ]]; then
      _help_command "$1"
    else
      _help_main
    fi
    ;;
  version|--version|-V) printf 'vs %s\n' "$VERSION" ;;

  "")        _help_main ;;
  *)
    printf '%sunknown command:%s %s\n\n' "$RD" "$R" "$cmd"
    _help_main
    exit 2
    ;;
esac
