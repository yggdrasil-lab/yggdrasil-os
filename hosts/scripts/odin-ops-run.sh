#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Yggdrasil OS - Host Odin Ops Scheduled Job Runner
# ==============================================================================
# Invokes scheduled odin_ops jobs inside the running Swarm container, collecting
# host telemetry JSON on Gaia for briefing jobs and retrying briefly across
# rolling Swarm updates. Fails loudly on invalid job names, missing containers,
# or telemetry/docker execution failures.
# ==============================================================================

DOCKER_BIN="${DOCKER_BIN:-docker}"
CONTAINER_NAME="${CONTAINER_NAME:-odin_ops}"
WAIT_RETRIES="${ODIN_OPS_WAIT_RETRIES:-5}"
WAIT_SLEEP="${ODIN_OPS_WAIT_SLEEP:-2}"
VAULT_PATH="${VAULT_PATH:-/opt/atlas/vault}"
ODIN_ROOT="${ODIN_ROOT:-/opt/odin}"

usage() {
    echo "Usage: odin-ops-run <executive-briefing|daily-briefing|topic-watch|backlog-triage> [extra-args...]" >&2
}

if [ "$#" -lt 1 ]; then
    usage
    exit 2
fi

JOB="$1"
shift

case "${JOB}" in
    executive-briefing|daily-briefing|topic-watch|backlog-triage)
        ;;
    *)
        echo "Error: invalid job '${JOB}'." >&2
        usage
        exit 2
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

collect_telemetry() {
    local job="$1"
    python3 - "${job}" "${DOCKER_BIN}" "${VAULT_PATH}" "${ODIN_ROOT}" <<'PY'
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def run_checked(argv: list[str], label: str) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"{label} failed: {detail}")
    return proc.stdout


def collect_docker_services(docker_bin: str) -> list[dict[str, object]]:
    stdout = run_checked(
        ["timeout", "10", docker_bin, "service", "ls", "--format", "{{json .}}"],
        "docker service ls",
    )
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def collect_aether_net_inspect(docker_bin: str) -> list[dict[str, object]]:
    stdout = run_checked(
        ["timeout", "10", docker_bin, "network", "inspect", "-v", "aether-net"],
        "docker network inspect -v aether-net",
    )
    payload = json.loads(stdout)
    if not isinstance(payload, list):
        raise RuntimeError("docker network inspect -v aether-net did not return a JSON list")
    return payload


def collect_disk_usage(mounts: list[str]) -> list[dict[str, object]]:
    results: list[dict[str, object]] = []
    for mount in mounts:
        path = Path(mount)
        if not path.exists():
            continue
        usage = shutil.disk_usage(path)
        pct = round((usage.used / usage.total) * 100.0, 2) if usage.total else 0.0
        results.append(
            {
                "mount": mount,
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "percent_used": pct,
            }
        )
    return results


def collect_forge_commits_24h(vault_path: str) -> list[dict[str, str]]:
    forge_dir = Path(vault_path) / "Forge"
    if not forge_dir.is_dir():
        return []
    commits: list[dict[str, str]] = []
    for entry in sorted(forge_dir.iterdir()):
        if not entry.is_dir() or not (entry / ".git").exists():
            continue
        stdout = run_checked(
            ["git", "-C", str(entry), "log", "--since=24.hours", "--format=%H%x1f%s%x1f%aI"],
            f"git log ({entry.name})",
        )
        for line in stdout.splitlines():
            parts = line.split("\x1f", 2)
            if len(parts) == 3 and parts[0]:
                commits.append(
                    {
                        "repo": entry.name,
                        "sha": parts[0],
                        "subject": parts[1],
                        "author_date": parts[2],
                    }
                )
    return commits


def main() -> int:
    job, docker_bin, vault_path, odin_root = sys.argv[1:5]
    payload = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "docker_services": collect_docker_services(docker_bin),
        "aether_net_inspect": collect_aether_net_inspect(docker_bin),
        "disk_usage": collect_disk_usage(["/", odin_root]),
        "forge_commits_24h": collect_forge_commits_24h(vault_path) if job == "daily-briefing" else [],
    }
    print(json.dumps(payload))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"Error collecting host telemetry: {exc}", file=sys.stderr)
        raise SystemExit(1)
PY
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

if [ "${JOB}" = "topic-watch" ] || [ "${JOB}" = "backlog-triage" ]; then
    exec "${DOCKER_BIN}" exec "${CONTAINER}" python3 /app/ops/run_job.py "${JOB}" "$@"
fi

TELEMETRY_JSON="$(collect_telemetry "${JOB}")"
printf '%s\n' "${TELEMETRY_JSON}" | exec "${DOCKER_BIN}" exec -i "${CONTAINER}" python3 /app/ops/run_job.py "${JOB}" --host-telemetry-stdin "$@"
