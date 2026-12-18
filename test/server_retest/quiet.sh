#!/usr/bin/env bash
# Use the same per-host local.sh / RETEST_CONFIG as server_full_02.
set -euo pipefail
D=$(cd -- "$(dirname -- "$0")" && pwd)
action=${1:-help}
job=${2:-quiet_01}
backend=${3:-both}
if [[ ! "$job" =~ ^[a-zA-Z0-9_-]{1,70}$ || ! "$backend" =~ ^(both|urma|verbs)$ ]]; then
    echo "Invalid job or backend" >&2
    exit 2
fi
study() {
    bash "$D/run.sh" "$@" --quiet-study --backend "$backend" --tokens 4096 \
         --warmups 5 --samples 21 --repeats 4
}
case "$action" in
    prepare)
        study build
        study check --job "${job}_check"
        ;;
    test)
        study smoke --job "${job}_smoke"
        study run --job "$job"
        ;;
    plan) study plan ;;
    *) echo "Usage: bash $D/quiet.sh prepare|test|plan [job] [both|urma|verbs]" >&2; exit 2 ;;
esac
