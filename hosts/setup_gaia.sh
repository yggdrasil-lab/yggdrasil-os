#!/usr/bin/env bash
set -euo pipefail

# Yggdrasil OS - Gaia Host Setup & Directory Provisioning (Zero-Clone Shim)
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/yggdrasil-lab/yggdrasil-os/main/hosts/setup_gaia.sh | sudo bash

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
fi

RUN_ROOT=""
TMP_DIR=""
cleanup_tmp_dir() {
    if [ -n "${TMP_DIR}" ] && [ -d "${TMP_DIR}" ]; then
        rm -rf "${TMP_DIR}"
    fi
}
trap cleanup_tmp_dir EXIT

if [ -n "${SCRIPT_DIR}" ] && [ -f "${SCRIPT_DIR}/../yggdrasil_os/__init__.py" ]; then
    RUN_ROOT="$(cd "${SCRIPT_DIR}/.." >/dev/null 2>&1 && pwd)"
elif [ -n "${YGGDRASIL_OS_ROOT:-}" ]; then
    if [ ! -f "${YGGDRASIL_OS_ROOT}/yggdrasil_os/__init__.py" ]; then
        echo "Error: YGGDRASIL_OS_ROOT=${YGGDRASIL_OS_ROOT} does not contain yggdrasil_os/__init__.py" >&2
        exit 1
    fi
    RUN_ROOT="${YGGDRASIL_OS_ROOT}"
else
    TMP_DIR="$(mktemp -d)"
    ARCHIVE_URL="${YGGDRASIL_OS_ARCHIVE_URL:-https://github.com/yggdrasil-lab/yggdrasil-os/archive/refs/heads/${YGGDRASIL_OS_REF:-main}.tar.gz}"
    curl -fsSL "${ARCHIVE_URL}" -o "${TMP_DIR}/yggdrasil-os.tar.gz"
    tar -xzf "${TMP_DIR}/yggdrasil-os.tar.gz" -C "${TMP_DIR}"
    INIT_PATH="$(find "${TMP_DIR}" -maxdepth 3 -path "*/yggdrasil_os/__init__.py" | head -n 1 || true)"
    if [ -z "${INIT_PATH}" ]; then
        echo "Error: Downloaded archive from ${ARCHIVE_URL} lacks yggdrasil_os/__init__.py" >&2
        exit 1
    fi
    RUN_ROOT="$(cd "$(dirname "${INIT_PATH}")/.." >/dev/null 2>&1 && pwd)"
fi

PYTHONPATH="${RUN_ROOT}${PYTHONPATH:+:${PYTHONPATH}}" python3 -m yggdrasil_os provision gaia "$@"

FORGE_ROOT="/opt/atlas/vault/Forge"
if command -v git >/dev/null 2>&1 && [ -d "${FORGE_ROOT}" ]; then
    for repo in "${FORGE_ROOT}"/*; do
        if [ -d "${repo}/.git" ] || [ -f "${repo}/.git" ]; then
            origin_url="$(git -c safe.directory="${repo}" -C "${repo}" remote get-url origin 2>/dev/null || true)"
            if [[ "${origin_url}" =~ ^(git@github\.com:|ssh://git@github\.com/)yggdrasil-lab/([^/]+\.git)$ ]]; then
                https_url="https://github.com/yggdrasil-lab/${BASH_REMATCH[2]}"
                git -c safe.directory="${repo}" -C "${repo}" remote set-url origin "${https_url}"
                echo "Normalized origin remote to HTTPS: ${repo} -> ${https_url}"
            fi
        fi
    done
fi
