#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Yggdrasil OS - Mark Tailscale Forwarded Traffic in DOCKER-USER
# ==============================================================================

command -v iptables >/dev/null 2>&1 || { echo "Error: iptables command not found." >&2; exit 1; }
iptables -n -L DOCKER-USER >/dev/null 2>&1 || { echo "Error: DOCKER-USER chain does not exist (is docker.service running?)." >&2; exit 1; }

RULE=(-i tailscale0 -j MARK --set-xmark 0x40000/0xff0000)
if ! iptables -C DOCKER-USER "${RULE[@]}" 2>/dev/null; then
    iptables -I DOCKER-USER 1 "${RULE[@]}"
fi
