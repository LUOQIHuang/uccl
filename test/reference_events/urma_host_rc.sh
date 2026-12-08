#!/usr/bin/env bash
# A single host-memory RC control, using an existing vendor perftest.
set -euo pipefail
HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
RANK=${1:-}
JOB=${2:-normal_duplex_write_host_rc_02}
PORT=${URMA_HOST_RC_PORT:-34540}
TIMEOUT=120
[[ "$RANK" == 0 || "$RANK" == 1 ]] && [[ "$JOB" =~ ^[a-zA-Z0-9_-]+$ ]] || {
    echo "usage: bash $0 {0|1} [job]" >&2
    exit 2
}
if [[ "$RANK" == 0 ]]; then
    DEVICE=udmac1d1e2
    IFACE=${URMA_DIAG_IFNAME:-enp33s0}
    TIMEOUT=240
else
    DEVICE=udmac0d1e2
    IFACE=${URMA_DIAG_IFNAME:-enp34s0f5u1u4}
fi
case "${URMA_HOST_RC_DEVICE_PLAN:-202c1-204c0}" in
    202c1-204c0) ;;
    same) DEVICE=udmac0d1e2 ;;
    *) echo 'URMA_HOST_RC_DEVICE_PLAN must be 202c1-204c0 or same' >&2; exit 2 ;;
esac
DIAG_HOME=${URMA_DIAG_HOME:-/home/h00918771}
LIB=${URMA_DIAG_LIBRARY_DIR:-$DIAG_HOME/metax_dev/urma_after_kernel_20261029/diag/umdk_private_618957c3/lib}
PY=${URMA_DIAG_PYTHON:-python3}
BIN=${URMA_PERFTEST_BIN:-$(command -v urma_perftest || true)}
[[ $(uname -r) == 6.6.0-gdr_f00955680_diag ]] || { echo 'expected URMA diagnostic kernel' >&2; exit 2; }
[[ -n "$BIN" && -x "$BIN" ]] || { echo 'set URMA_PERFTEST_BIN to the installed urma_perftest' >&2; exit 2; }
[[ -f "$LIB/liburma.so.0" && -f "$LIB/urma/liburma-udma.so" ]] || { echo 'expected the private liburma and UDMA provider' >&2; exit 2; }
OUT="$HERE/results/$JOB/node$RANK"
mkdir -p -- "$(dirname -- "$OUT")"
mkdir -- "$OUT"
unset LD_PRELOAD UMDK_HOME
export LD_LIBRARY_PATH="$LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
sha256sum -- "$BIN" "$LIB/liburma.so.0" "$LIB/urma/liburma-udma.so" > "$OUT/binaries.sha256"
ldd "$BIN" > "$OUT/ldd.txt" 2>&1
LINKED_LIB=$(awk '$1 ~ /^liburma\.so(\.|$)/ && $2 == "=>" {print $3; exit}' "$OUT/ldd.txt")
[[ "$LINKED_LIB" -ef "$LIB/liburma.so.0" ]] || { echo "wrong linked liburma, see $OUT/ldd.txt" >&2; exit 2; }

ARGS=(write_lat -d "$DEVICE" --eid_idx 0 -p 1 -J 1 -s 64 -n 16 -P "$PORT")
if [[ "$RANK" == 1 ]]; then ARGS+=(-S "${URMA_HOST_RC_MASTER:-141.61.17.202}"); fi
printf '%q ' "$BIN" "${ARGS[@]}" > "$OUT/command.txt"
printf '\n' >> "$OUT/command.txt"
SNAP=("$PY" "$HERE/connection_diag.py" --output "$OUT/connection" --device "$DEVICE" --ifname "$IFACE")
"${SNAP[@]}" --phase before
RC=0 SNAP_RC=0
read -r START_UPTIME _ < /proc/uptime
printf 'start_utc=%s\nstart_uptime_s=%s\ntimeout_s=%s\n' \
    "$(date -u +%FT%T.%NZ)" "$START_UPTIME" "$TIMEOUT" > "$OUT/run_window.txt"
echo "URMA_HOST_RC_START rank=$RANK tcp_port=$PORT timeout_s=$TIMEOUT"
timeout --kill-after=5s "${TIMEOUT}s" env LD_DEBUG=libs LD_DEBUG_OUTPUT="$OUT/loader" \
    stdbuf -oL -eL "$BIN" "${ARGS[@]}" 2>&1 | tee "$OUT/bench.log" || RC=$?
read -r END_UPTIME _ < /proc/uptime
printf 'end_utc=%s\nend_uptime_s=%s\n' \
    "$(date -u +%FT%T.%NZ)" "$END_UPTIME" >> "$OUT/run_window.txt"
"${SNAP[@]}" --phase after --run-root "$OUT" || SNAP_RC=$?
printf 'perftest_rc=%s\nsnapshot_rc=%s\n' "$RC" "$SNAP_RC" > "$OUT/status.txt"
echo "URMA_HOST_RC_RESULT rank=$RANK rc=$RC snapshot_rc=$SNAP_RC output=$OUT"
if [[ "$RC" != 0 ]]; then exit "$RC"; fi
exit "$SNAP_RC"
