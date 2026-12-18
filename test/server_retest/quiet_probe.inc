// Only compiled into the private --quiet-study copy of internode.cu.
// Single process, one GPU, one host launch thread, serial cached dispatches.
#if !defined(USE_MSCCLPP_FIFO_BACKEND) || !defined(MSCCLPP_DEVICE_COMPILE)
#error "quiet study requires FIFO"
#endif
namespace {
bool qs_guard = false;
uint64_t* qs_base = nullptr;
int qs_capacity = 0, qs_used = 0;

uint64_t* qs_next(bool cached) {
  if (!cached || !qs_base) return nullptr;
  EP_HOST_ASSERT(qs_used < qs_capacity);
  return qs_base + 6 * qs_used++;
}

__global__ void qs_calibrate_kernel(uint64_t* buf) {
  uint64_t start = clock64(), now;
  do { now = clock64(); } while (now - start < 2000000ULL);
  buf[0] = now - start;
}

// End of producers is guaranteed by the previous kernel's stream dependency.
// Snapshot *all* FIFO heads, then await collection (not completion) of each.
// A subsequent QUIET on that proxy forces a drain of all transport lanes.
__device__ __forceinline__ void qs_collect(uint64_t const* handles, int count) {
#ifdef USE_URMA
  if (threadIdx.x < count) {
    auto* h = reinterpret_cast<d2hq::D2HHandle*>(handles[threadIdx.x]);
    uint64_t head = mscclpp::atomicLoad<uint64_t, mscclpp::scopeDevice>(
        h->fifo.head, mscclpp::memoryOrderAcquire);
    if (head) uccl::wait_until_cmd_consumed(h, head - 1);
  }
#endif
}

__device__ __forceinline__ void qs_drain(uint64_t const* handles, int nvl_rank) {
  uint64_t slots[kNumProxyThs];
  for (int p = 0; p < kNumProxyThs; ++p) {
    auto* h = reinterpret_cast<d2hq::D2HHandle*>(handles[p*kChannelPerProxy]);
    TransferCmd cmd{};
    cmd.cmd_type = CmdType::QUIET;
    h->atomic_set_and_commit(cmd, &slots[p]);
  }
  for (int p = 0; p < kNumProxyThs; ++p) {
    auto* h = reinterpret_cast<d2hq::D2HHandle*>(handles[p*kChannelPerProxy]);
    uccl::wait_until_cmd_consumed(h, slots[p], nvl_rank, CmdType::QUIET);
  }
}
}  // namespace

extern "C" int retest_quiet_mode(bool guard, uintptr_t ptr, int count) {
#ifndef USE_URMA
  EP_HOST_ASSERT(!guard);
#endif
  int last = qs_used;
  qs_used = 0;
  qs_guard = guard;
  qs_base = reinterpret_cast<uint64_t*>(ptr);
  qs_capacity = count;
  return last;
}

extern "C" void retest_quiet_clock(uintptr_t ptr, uintptr_t stream) {
  qs_calibrate_kernel<<<1, 1, 0, reinterpret_cast<cudaStream_t>(stream)>>>(
      reinterpret_cast<uint64_t*>(ptr));
  CUDA_CHECK(cudaGetLastError());
}
