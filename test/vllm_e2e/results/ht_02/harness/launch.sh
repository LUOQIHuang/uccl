#!/usr/bin/env bash
set -euo pipefail
umask 077
source "$(dirname -- "$0")/common.sh"
init_case "$@"
[[ ! -e $rank_dir && ! -L $rank_dir ]] || fail 'rank output already exists'
[[ -z $("${DOCKER[@]}" ps -aq --filter "name=^/${container}$") ]] || fail 'container name already exists'
mkdir -p -- "$rank_dir"/{evidence,trace,home,tmp,nvcc,cache}
bash "$PKG_DIR/preflight.sh" "$rank" "$backend" "$hook" "$run_id" > "$rank_dir/evidence/preflight.txt" 2>&1 || {
  cat "$rank_dir/evidence/preflight.txt" >&2; fail 'preflight failed; output preserved'
}
if [[ $backend = verbs ]]; then
  bash "$PKG_DIR/check_policy.sh" "$rank_dir/evidence/pci_ordering.txt" || fail 'per_mkey not confirmed'
fi
bash "$PKG_DIR/guard.sh" idle "$rank" "$backend" "$hook" "$run_id" > "$rank_dir/evidence/guard_initial.txt" 2>&1 || {
  cat "$rank_dir/evidence/guard_initial.txt" >&2; fail 'device is busy or cannot be checked'
}
: "${UCCL_PEER_BOOT_ID:?need current peer boot ID}"
[[ $UCCL_PEER_BOOT_ID =~ ^[0-9a-f-]{36}$ ]] || fail 'invalid boot ID'
select_hca_uverbs
select_cpus
control_iface=$(ip -o route get "$peer_control" | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1);exit}}')
[[ -n $control_iface ]] || fail 'control route missing'
{
  printf 'time=%s\nnode=%s\nrank=%s\nbackend=%s\nhook=%s\nrun_id=%s\n' "$(date -Ins)" "$node" "$rank" "$backend" "$hook" "$run_id"
  printf 'boot_id=%s\nkernel=%s\nimage=%s\nso_sha256=%s\n' "$(cat /proc/sys/kernel/random/boot_id)" "$(uname -r)" "$IMAGE" "$SO_SHA"
  printf 'gpu_bdf=%s\nhca=%s\nhca_bdf=%s\nudma=%s\ncontrol_iface=%s\n' "$GPU_BDF" "$HCA" "$HCA_BDF" "$UDMA" "$control_iface"
  printf 'service_cpus=%s\nclient_cpus=%s\ncpuset_mems=%s\npeer_data_ip=%s\n' "$service_cpus" "$client_cpus" "$mem_node" "${UCCL_PEER_DATA_IP:-not_used}"
  printf 'cpu_node=%s\nmem_distance=%s\npeer_boot_id=%s\n' "$cpu_node" "$mem_distance" "$UCCL_PEER_BOOT_ID"
  printf 'rdma_gid_index=%s\n' "${UCCL_RDMA_GID_INDEX:-not_used}"
  printf 'topology=GPU_S0_NIC_UDMA_S1_cross_socket\n'
} > "$rank_dir/evidence/config.txt"
args=(--tensor-parallel-size 1 --data-parallel-size 2 --data-parallel-size-local 1 --data-parallel-start-rank "$rank"
  --data-parallel-address 141.61.10.45 --data-parallel-rpc-port 23345
  --enable-expert-parallel --all2all-backend deepep_high_throughput --dtype bfloat16
  --max-model-len 1024 --max-num-seqs 128 --max-num-batched-tokens 256 --gpu-memory-utilization 0.8
  --enable-chunked-prefill --no-enable-prefix-caching --enable-logging-iteration-details
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,64,128]}'
  --profiler-config '{"profiler":"torch","torch_profiler_dir":"/work/run/trace","torch_profiler_with_stack":true,"torch_profiler_record_shapes":true,"torch_profiler_use_gzip":true,"torch_profiler_dump_cuda_time_total":false}')
if [[ $rank = 0 ]]; then args+=(--served-model-name qwen15-uccl-test --host 127.0.0.1 --port 28100); else args+=(--headless); fi
devices=(--device /dev/dri --device /dev/mxcd --device "$uverbs" --device /dev/infiniband/rdma_cm)
envs=(-e "UCCL_EP_TRANSPORT=$backend" -e "UCCL_IB_HCA==$HCA" -e "UCCL_SOCKET_IFNAME=$control_iface")
envs+=(-e UCCL_EP_COMBINE_CONFIG=20,10,256,16,128)
if [[ $backend = verbs ]]; then
  envs+=(-e UCCL_EP_VERBS_REG=${UCCL_EP_VERBS_REG_MODE:-dmabuf} -e UCCL_EP_VERBS_RELAXED_ORDERING=${UCCL_EP_VERBS_RO:-1} -e "UCCL_IB_GID_INDEX=$UCCL_RDMA_GID_INDEX")
else
  devices+=(--mount type=bind,src=/usr/lib64/libummu.so.1.0.9,dst=/usr/lib64/libummu.so.1,readonly --device "/dev/uburma/$UDMA" --device /dev/ubcore/ubcore --device /dev/ummu/tid)
  envs+=(-e UCCL_URMA_TM=rc -e "UCCL_URMA_DEV_NAME=$UDMA" -e UCCL_METAX_URMA_HOST_ATOMICS=0 -e UCCL_URMA_WRITE_ORDER=relax)
fi
"${DOCKER[@]}" run -d --name "$container" --label uccl.owner=f00918771 --label uccl.experiment=vllm128_4547 \
  --label "uccl.run_id=$run_id" --label "uccl.case=$case_id" --label "uccl.rank=$rank" \
  --network host --read-only --shm-size=4g --cpus=8 --memory=96g --cpuset-cpus "$service_cpus" --cpuset-mems="$mem_node" --pids-limit=1024 --stop-timeout=20 \
  "${devices[@]}" \
  --mount type=bind,src=/usr/lib64/libatomic.so.1.2.0,dst=/usr/lib64/libatomic.so.1,readonly \
  --mount type=bind,src=/opt/mxdriver,dst=/opt/mxdriver,readonly \
  --mount type=bind,src=/usr/lib64/libmlx5.so.1.24.50.0,dst=/usr/lib64/libmlx5.so.1.24.50.0,readonly \
  --mount type=bind,src=/usr/lib64/libibverbs,dst=/usr/lib64/libibverbs,readonly \
  --mount type=bind,src=/etc/libibverbs.d,dst=/etc/libibverbs.d,readonly \
  --mount type=bind,src="$MODEL_ROOT",dst=/models/qwen,readonly \
  --mount type=bind,src="$BUILD_ROOT/out/runtime",dst=/opt/uccl-latest,readonly \
  --mount type=bind,src="$BUILD_ROOT/deps",dst=/work/deps,readonly \
  --mount type=bind,src="$UMDK_ROOT",dst=/work/umdk,readonly \
  --mount type=bind,src="$UMDK_ROOT/lib/urma",dst=/usr/lib64/urma,readonly \
  --mount type=bind,src="$rank_dir",dst=/work/run \
  --mount type=bind,src="$rank_dir/home",dst=/root \
  --mount type=bind,src="$rank_dir/tmp",dst=/tmp \
  --mount type=bind,src="$rank_dir/nvcc",dst=/_nvcc \
  -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 -e VLLM_RPC_TIMEOUT=300000 -e VLLM_HTTP_TIMEOUT_KEEP_ALIVE=120 -e CUDA_VISIBLE_DEVICES=1 -e "VLLM_HOST_IP=$local_ip" \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HF_HOME=/work/run/cache/huggingface -e XDG_CACHE_HOME=/work/run/cache \
  -e TRITON_CACHE_DIR=/work/run/cache/triton -e TORCHINDUCTOR_CACHE_DIR=/work/run/cache/torchinductor \
  -e NCCL_DEBUG=INFO -e "MCCL_SOCKET_IFNAME=$control_iface" -e "NCCL_SOCKET_IFNAME=$control_iface" -e "GLOO_SOCKET_IFNAME=$control_iface" -e MCCL_IB_DISABLE=1 \
  -e UCCL_EP_DISABLE_CPU_AFFINITY=1 "${envs[@]}" -e MACA_MXC_PATH=/opt/maca-3.7.0/lib/ \
  -e PATH=/home/z00970444/vllm-arm-build/env-0.21.0/bin:/opt/maca-3.7.0/tools/cu-bridge/bin:/opt/maca-3.7.0/mxgpu_llvm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  -e MACA_PATH=/opt/maca-3.7.0 -e CUCC_PATH=/opt/maca-3.7.0/tools/cu-bridge -e CUDA_HOME=/opt/maca-3.7.0/tools/cu-bridge -e CUDA_PATH=/opt/maca-3.7.0/tools/cu-bridge -e USE_PRECOMPILED_KERNEL=0 \
  -e PYTHONPATH=/opt/uccl-latest -e LD_LIBRARY_PATH=/work/deps/lib:/usr/lib64/libibverbs:/work/umdk/lib:/opt/arm31-libs/usr/lib64:/opt/maca-3.7.0/lib:/opt/maca-3.7.0/mxgpu_llvm/lib:/opt/maca-3.7.0/ompi/lib:/usr/lib64 \
  --entrypoint /bin/bash "$IMAGE" -c '
set -euo pipefail
py=/home/z00970444/vllm-arm-build/env-0.21.0/bin/python
"$py" -c "import hashlib,os; p=\"/home/z00970444/vllm-arm-build/env-0.21.0/lib/python3.10/site-packages/vllm/model_executor/layers/fused_moe/prepare_finalize/deepep_ht.py\"; h=hashlib.sha256(open(p,\"rb\").read()).hexdigest(); print(\"DEEPEP_HT_SHA256\",h,flush=True); print(\"HT_MODE_NO_OVERRIDE\",flush=True)"
exec /home/z00970444/vllm-arm-build/env-0.21.0/bin/vllm serve /models/qwen "$@"
' -- "${args[@]}" | tee "$rank_dir/evidence/container.id"
nohup bash "$PKG_DIR/watch.sh" "$rank" "$backend" "$hook" "$run_id" > "$rank_dir/evidence/watch.log" 2>&1 </dev/null &
printf '%s\n' "$!" > "$rank_dir/evidence/watch.pid"
printf 'LAUNCHED node=%s container=%s\n' "$node" "$container"
