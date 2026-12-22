#!/usr/bin/env bash
# Matched ht_04 run on the ht_01 URMA device and ht_03 Dispatch/Combine configs.
set -euo pipefail
export HT_BACKEND=urma
exec bash "$(dirname -- "$0")/run.sh" "${1:?check|serve|status|request|stop}" "${2:?new run id}" "${3:-c12}"
