#!/usr/bin/env bash
# Usage: bash run.sh probe|trace|sync|serve|check|status|stop|request RUN_ID [stock|c12|c16]
set -euo pipefail
umask 077
HT_TOOLS=$(cd -- "$(dirname -- "$0")" && pwd -P)
export HT_TOOLS
: "${HT_PKG:?export HT_PKG to the original server harness directory containing common.sh and guard.sh}"
HT_PKG=$(cd -- "$HT_PKG" && pwd -P)
export HT_PKG
action=${1:?missing action}
job=${2:?missing job}
variant=${3:-stock}
source "$HT_PKG/common.sh"
case "$(hostname -s)" in
  node3) id=0; peer=192.168.1.47 ;;
  node4) id=1; peer=192.168.1.45 ;;
  *) fail 'run on node3 or node4 only' ;;
esac
case "${HT_BACKEND:-verbs}" in
  verbs)
    export UCCL_PEER_DATA_IP="$peer" UCCL_RDMA_GID_INDEX=3
    export UCCL_EP_VERBS_REG_MODE=dmabuf UCCL_EP_VERBS_RO=1 ;;
  urma)
    unset UCCL_PEER_DATA_IP UCCL_RDMA_GID_INDEX UCCL_EP_VERBS_RO UCCL_EP_VERBS_REG_MODE
    [[ "$action" != probe || -n ${HT05_PROFILE:-} ]] || fail 'probe currently validates verbs registration only' ;;
  *) fail 'HT_BACKEND must be verbs or urma' ;;
esac
init_case "$id" "${HT_BACKEND:-verbs}" off "$job"
ev="$rank_dir/evidence"
# Use the original case layout, watchdog and device checks. Never act on a reused name.
owned() {
  [[ -f "$ev/container.id" && -f "$ev/ht_diag" ]] || fail 'missing diagnostic identity'
  cid=$(cat "$ev/container.id")
  [[ "$cid" =~ ^[0-9a-f]{64}$ ]] || fail 'invalid container id'
  [[ $("${DOCKER[@]}" inspect -f '{{.Id}}' "$container") == "$cid" ]] || fail 'container changed'
}
case "$action" in
  status|stop|request)
    owned
    if [[ "$action" == request ]]; then
      [[ "$id" == 0 ]] || fail 'request on node3 only'
      [[ $(cat "$ev/ht_diag") != probe ]] || fail 'probe has no HTTP service'
      [[ $("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$cid") == true ]] || fail 'service stopped'
      python3 "$HT_TOOLS/request.py" | tee "$ev/request-$(date +%s).json"
      exit
    fi
    if [[ "$action" == stop && $("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$cid") == true ]]; then
      "${DOCKER[@]}" stop --time 20 "$cid"
    fi
    "${DOCKER[@]}" logs --timestamps "$cid" > "$ev/service.log" 2>&1
    "${DOCKER[@]}" inspect -f '{{json .State}}' "$cid" > "$ev/state.json"
    python3 "$HT_TOOLS/review.py" "$ev"
    exit ;;
  check|probe|trace|sync|serve) ;;
  *) fail 'unknown action' ;;
esac
for file in common.sh preflight.sh check_policy.sh guard.sh watch.sh placement.py; do
  [[ -s "$HT_PKG/$file" ]] || fail "missing $HT_PKG/$file"
done
[[ "$GPU_BDF" == 0000:26:00.0 && "$HCA" == rocep165s0f0 ]] || fail 'ht_02 hardware mismatch'
check_sha "$SO_SHA" "$BUILD_ROOT/out/runtime/$SO_REL"
if [[ "$action" == check ]]; then
  echo "node=$node LOCAL_BOOT_ID=$(cat /proc/sys/kernel/random/boot_id) peer=$peer_node"
  bash "$HT_PKG/preflight.sh" "$rank" "$backend" off "$job"
  exit
fi
: "${UCCL_PEER_BOOT_ID:?set the other node boot ID from check}"
[[ ${HT_LIMIT:-420} =~ ^[1-9][0-9]{1,4}$ ]] || fail 'invalid HT_LIMIT seconds'
tmp=$(mktemp)
trap 'rm -f -- "$tmp"' EXIT
python3 "$HT_TOOLS/prepare.py" "$action" "$variant" "${HT_PORT:-29637}" "${HT05_PROFILE:-}" > "$tmp"
bash -n "$tmp"
bash "$tmp" "$rank" "$backend" off "$job"
printf '%s\n' "$action" > "$ev/ht_diag"
owned
printf 'EVIDENCE=%s\n' "$ev"
# Only capture the allowlisted settings, never dump the container environment.
"${DOCKER[@]}" inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$cid" |
  grep -E '^(HT05_PROFILE|HT_MODE|HT_VARIANT|CUDA_VISIBLE_DEVICES|UCCL_EP_(TRANSPORT|COMBINE_CONFIG|DISPATCH_CONFIG|VERBS_REG|VERBS_RELAXED_ORDERING)|UCCL_URMA_(TM|DEV_NAME|WRITE_ORDER|NORMAL_(WRITE_ORDER|FADD_FENCE|COMPLETION|SUBMIT_SCHEDULE))|UCCL_METAX_URMA_HOST_ATOMICS)=' > "$ev/launch_env.txt"
# Start saving logs immediately, even if the client disconnects or the guard stops the job.
nohup "${DOCKER[@]}" logs -f --timestamps "$cid" > "$ev/live.log" 2>&1 </dev/null &
if [[ "$action" == probe ]]; then
  deadline=$((SECONDS + ${HT_LIMIT:-420}))
  while [[ $("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$cid") == true ]]; do
    if (( SECONDS >= deadline )); then
      printf 'probe exceeded limit\n' > "$ev/timed_out.txt"
      "${DOCKER[@]}" stop --time 20 "$cid"
      break
    fi
    sleep 3
  done
  bash "$HT_TOOLS/run.sh" status "$job"
else
  printf 'Use bash %s/run.sh status %s to inspect startup\n' "$HT_TOOLS" "$job"
fi
