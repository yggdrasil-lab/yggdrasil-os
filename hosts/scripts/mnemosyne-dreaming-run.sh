#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Yggdrasil OS - Host Mnemosyne Dreaming Consolidation Runner
# ==============================================================================
# Invokes the nightly Mnemosyne dreaming consolidation daemon inside the
# running odin_mnemosyne Swarm container, retrying briefly across rolling
# Swarm updates and failing loudly when no running container is available.
# ==============================================================================

DOCKER_BIN="${DOCKER_BIN:-docker}"
CONTAINER_NAME="${CONTAINER_NAME:-odin_mnemosyne}"
WAIT_RETRIES="${MNEMOSYNE_WAIT_RETRIES:-5}"
WAIT_SLEEP="${MNEMOSYNE_WAIT_SLEEP:-2}"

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

exec "${DOCKER_BIN}" exec -i "${CONTAINER}" python3 /app/scripts/mnemosyne_consolidate_daemon.py --batch-size 50 --notify-discord "$@"
