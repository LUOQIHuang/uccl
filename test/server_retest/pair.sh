#!/usr/bin/env bash
set -euo pipefail
D=$(cd -- "$(dirname -- "$0")" && pwd)
action=${1:-help}
job=${2:-pair_01}
backend=${3:-both}
if [[ ! "$job" =~ ^[a-zA-Z0-9_-]{1,70}$ || ! "$backend" =~ ^(both|urma|verbs)$ ]]; then
    echo "Invalid job or backend" >&2
    exit 2
fi
pair_run() {
    bash "$D/run.sh" "$@" --normal-pair --backend "$backend" --tokens 4096 \
         --warmups 5 --samples 21 --repeats 4
}
case "$action" in
    prepare)
        pair_run build
        pair_run check --job "${job}_check"
        ;;
    test)
        pair_run smoke --job "${job}_smoke"
        pair_run run --job "$job"
        ;;
    formal) pair_run run --job "$job" ;;
    plan) pair_run plan ;;
    *) echo "Usage: bash $D/pair.sh prepare|test|formal|plan [job] [both|urma|verbs]" >&2; exit 2 ;;
esac
