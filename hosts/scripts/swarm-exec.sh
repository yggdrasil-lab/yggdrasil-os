#!/bin/bash
# ==============================================================================
# Swarm Service Exec Helper (swarm-exec)
# ==============================================================================
# Safely resolves the running Docker container for a Swarm service on the
# local host and executes commands directly without nested subshells.
# ==============================================================================

set -e

print_usage() {
    echo "Usage: swarm-exec [-n|--no-stdin] <service_pattern> [--] <command...>"
    echo ""
    echo "Options:"
    echo "  -n, --no-stdin  Close stdin (no -i/-t) for non-interactive/background runs"
    echo "  -h, --help      Show this help message and exit"
    echo ""
    echo "Examples:"
    echo "  swarm-exec dumper ls -la /backups"
    echo "  swarm-exec iris-db -- psql -U iris"
    echo "  swarm-exec hermes python3 -c 'print(1)'"
    echo "  swarm-exec -n plutus-api -- python3 -c 'print(1)'"
    echo "  swarm-exec eir-api sh"
}

NO_STDIN=0
while [ $# -gt 0 ]; do
    case "$1" in
        -h|--help)
            print_usage
            exit 0
            ;;
        -n|--no-stdin)
            NO_STDIN=1
            shift
            ;;
        --)
            shift
            break
            ;;
        -*)
            echo "ERROR: Unknown option '$1'" >&2
            print_usage >&2
            exit 1
            ;;
        *)
            break
            ;;
    esac
done

if [ $# -lt 2 ]; then
    print_usage >&2
    exit 1
fi

PATTERN="$1"
shift

if [ "${1:-}" = "--" ]; then
    shift
fi

if [ $# -lt 1 ]; then
    print_usage >&2
    exit 1
fi

# Query running containers matching pattern
MATCHES=$(docker ps --filter "name=${PATTERN}" --format "{{.ID}} {{.Names}}" 2>/dev/null)

if [ -z "$MATCHES" ]; then
    echo "ERROR: No active container found matching '${PATTERN}' on this host." >&2
    exit 1
fi

COUNT=$(echo "$MATCHES" | wc -l)
if [ "$COUNT" -gt 1 ]; then
    CID=$(echo "$MATCHES" | head -n 1 | awk '{print $1}')
    CNAME=$(echo "$MATCHES" | head -n 1 | awk '{print $2}')
    echo "[INFO] Multiple containers matched '${PATTERN}'. Targeting newest: ${CNAME} (${CID})" >&2
else
    CID=$(echo "$MATCHES" | awk '{print $1}')
fi

if [ "$NO_STDIN" -eq 1 ]; then
    exec docker exec "$CID" "$@" </dev/null
elif [ -t 0 ] && [ -t 1 ]; then
    exec docker exec -it "$CID" "$@"
elif [ ! -t 0 ]; then
    exec docker exec -i "$CID" "$@"
else
    exec docker exec "$CID" "$@"
fi
