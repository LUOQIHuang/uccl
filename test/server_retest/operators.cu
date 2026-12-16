// Compiled only in the private benchmark copy of ep/. One producer per FIFO.
#include "ep_configs.cuh"
#include "ep_utils.cuh"
#include "uccl_ibgda.cuh"
#include <cuda_runtime.h>

namespace {
enum Op { Quiet, Barrier, Marker, Write, Fadd, Pair };

__global__ void run_op(uint64_t const* handles, int count, int peer, int op,
                       int bytes, uint64_t atomic_base) {
  if (threadIdx.x != 0) return;
  if (op == Quiet) {
    uccl::nvshmemi_ibgda_quiet(handles, count);
    return;
  }
  if (op == Barrier) {
    uccl::nvshmem_sync_with_same_gpu_idx(handles, count);
    return;
  }
  int lane = blockIdx.x;
  int queue = (lane % kNumProxyThs) * kChannelPerProxy + lane / kNumProxyThs;
  auto* h = reinterpret_cast<d2hq::D2HHandle*>(handles[queue]);
  if (op == Write || op == Pair) {
    // First half of scratch is TX, second half RX. Arguments are byte offsets.
    uccl::nvshmemi_ibgda_put_nbi_warp<true>(
        (gridDim.x + lane) * uint64_t(bytes), lane * uint64_t(bytes),
        bytes, peer, lane, 0, 0, handles, count, false, -1);
  }
  if (op == Fadd || op == Pair) {
    uccl::nvshmemi_ibgda_amo_nonfetch_add<true>(
        atomic_base + lane * sizeof(uint64_t), atomic_base, 1, peer, lane,
        false, handles, count, false, -1, false, NormalAtomicRole::Tail);
  }
  // Data FIFO entries are popped at collection, BEFORE CQ completion.
  // A QUIET on this exact FIFO is retired in order after its data commands.
  // This is also run alone (Marker). It is not the full production Quiet.
  TransferCmd cmd{};
  cmd.cmd_type = CmdType::QUIET;
  uint64_t slot = 0;
  h->atomic_set_and_commit(cmd, &slot);
  uccl::wait_until_cmd_consumed(h, slot, -1, CmdType::QUIET);
}
}  // namespace

extern "C" void retest_launch(uint64_t const* handles, int count, int peer,
                              int op, int lanes, int bytes, uint64_t atomic_base,
                              uintptr_t stream) {
  run_op<<<lanes, 32, 0, reinterpret_cast<cudaStream_t>(stream)>>>(
      handles, count, peer, op, bytes, atomic_base);
  CUDA_CHECK(cudaGetLastError());
}
