#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Yggdrasil OS - Host QMD CLI and MCP Wrapper
# ==============================================================================
# Executes the QMD CLI inside the running odin_qmd Swarm container, retrying
# briefly across rolling Swarm updates and failing loudly when no running
# container is available.
# Always runs `docker exec -i` (never `-t`) for `mcp` or non-TTY streams so
# stdio JSON-RPC MCP clients receive clean, uncorrupted output.
# ==============================================================================

DOCKER_BIN="${DOCKER_BIN:-docker}"
CONTAINER_NAME="${CONTAINER_NAME:-odin_qmd}"
WAIT_RETRIES="${QMD_WAIT_RETRIES:-5}"
WAIT_SLEEP="${QMD_WAIT_SLEEP:-2}"

print_usage() {
    cat <<'EOF'
QMD - Host CLI and MCP Wrapper (runs inside odin_qmd Swarm container)

Usage:
  qmd <command> [args...]

Common Commands:
  update                        Re-index configured markdown collections
  embed                         Compute vector embeddings for indexed documents
  search <query>                Run BM25 lexical search
  vsearch <query>               Run vector semantic search
  query <query>                 Run hybrid BM25 + semantic search
  mcp                           Run stdio MCP server (forces -i, never -t)

Environment:
  CONTAINER_NAME                Target container filter (default: odin_qmd)
  QMD_WAIT_RETRIES              Container lookup retries (default: 5)
  QMD_WAIT_SLEEP                Seconds between retries (default: 2)
EOF
}

if [ "$#" -eq 0 ]; then
    print_usage
    exit 0
fi

case "$1" in
    -h|--help|help)
        print_usage
        exit 0
        ;;
esac

find_running_container() {
    local output=""
    if output="$(timeout 5 "${DOCKER_BIN}" ps -q -f "name=${CONTAINER_NAME}" -f status=running 2>/dev/null)"; then
        if [ -n "${output}" ]; then
            printf '%s\n' "${output}" | head -n 1
        fi
    fi
}

CONTAINER=""
attempt=0
while true; do
    CONTAINER="$(find_running_container)"
    if [ -n "${CONTAINER}" ]; then
        break
    fi
    if [ "${attempt}" -ge "${WAIT_RETRIES}" ]; then
        break
    fi
    attempt=$((attempt + 1))
    sleep "${WAIT_SLEEP}"
done

if [ -z "${CONTAINER}" ]; then
    echo "Error: no running ${CONTAINER_NAME} container found after $((attempt + 1)) attempt(s)." >&2
    echo "Check Swarm service status: timeout 5 docker service ps ${CONTAINER_NAME}" >&2
    exit 1
fi

if [ "$1" != "mcp" ] && [ -t 0 ] && [ -t 1 ]; then
    exec "${DOCKER_BIN}" exec -it "${CONTAINER}" qmd "$@"
else
    exec "${DOCKER_BIN}" exec -i "${CONTAINER}" qmd "$@"
fi
