"""Patch only the isolated build. Pin the original synchronization sites."""
from pathlib import Path


def overlay(ep, binding, once):
    path = ep / 'src/internode.cu'
    src = path.read_text(encoding='utf8')
    header, kernel = src.split('__global__ void cached_notify(', 1)
    kernel, rest = kernel.split('void cached_notify(int hidden_int4', 1)
    addon = Path(__file__).with_name('quiet_probe.inc').read_text(encoding='utf8')
    header = once(header, 'namespace uccl {', addon + '\nnamespace uccl {')
    kernel = once(kernel, 'void* atomic_buffer_ptr) {',
                  'void* atomic_buffer_ptr, bool qs_compact, uint64_t* qs_out) {')
    original = """    if (thread_id == WARP_SIZE)
      uccl::nvshmemi_ibgda_quiet(d2h_channel_addrs, num_d2h_channel_addrs,
                                 nvl_rank, 3);"""
    kernel = once(kernel, original, """    const bool qs_writer = qs_out && thread_id == WARP_SIZE;
    uint64_t qs_start=0, qs_ready=0, qs_done=0, qs_barrier=0;
    if (qs_writer) qs_start = clock64();
    if (qs_compact) {
      __syncthreads();
      qs_collect(d2h_channel_addrs, num_d2h_channel_addrs);
      __syncthreads();
    }
    if (thread_id == WARP_SIZE) {
      if (qs_writer) qs_ready = qs_compact ? clock64() : qs_start;
      if (qs_compact)
        qs_drain(d2h_channel_addrs, nvl_rank);
      else
        uccl::nvshmemi_ibgda_quiet(d2h_channel_addrs, num_d2h_channel_addrs,
                                   nvl_rank, 3);
      if (qs_writer) qs_done = clock64();
    }""")
    kernel = once(kernel, '    // Barrier for NVL',
                  '    if (qs_writer) qs_barrier = clock64();\n    // Barrier for NVL')
    kernel = once(kernel, '    barrier_block<NUM_MAX_NVL_PEERS>(barrier_signal_ptrs, nvl_rank);',
                  """    if (qs_writer) {
      uint64_t end = clock64();
      qs_out[0] = qs_ready - qs_start;
      qs_out[1] = qs_done - qs_ready;
      qs_out[2] = qs_barrier - qs_done;
      qs_out[3] = end - qs_barrier;
      qs_out[4] = num_d2h_channel_addrs;
      qs_out[5] = qs_compact ? 1 : 0;
    }
    barrier_block<NUM_MAX_NVL_PEERS>(barrier_signal_ptrs, nvl_rank);""")
    anchor = '  LAUNCH_KERNEL(&cfg, cached_notify_func, rdma_clean_meta.first,'
    rest = once(rest, anchor, """  bool compact = qs_guard && is_cached_dispatch && !low_latency_mode;
  if (compact) {
    EP_HOST_ASSERT(num_ranks == 2 && num_d2h_channel_addrs == 32 &&
                   kNumProxyThs == 4 && kChannelPerProxy == 8 && num_threads >= 32);
  }
  uint64_t* qs_record = qs_next(is_cached_dispatch && !low_latency_mode);
""" + anchor)
    anchor = 'barrier_signal_ptrs, rank, num_ranks, is_cached_dispatch,\n                d2h_channel_addrs, num_d2h_channel_addrs, atomic_buffer_ptr'
    rest = once(rest, anchor + ');', anchor + ', compact, qs_record);')
    path.write_text(header + '__global__ void cached_notify(' + kernel +
                    'void cached_notify(int hidden_int4' + rest, encoding='utf8')
    binding = """#include <cstdint>
extern "C" int retest_quiet_mode(bool, uintptr_t, int);
extern "C" void retest_quiet_clock(uintptr_t, uintptr_t);
""" + binding
    anchor = '  m.def("get_oob_ip",'
    return once(binding, anchor, """  m.def("retest_quiet_mode", &retest_quiet_mode);
  m.def("retest_quiet_clock", &retest_quiet_clock);
""" + anchor)
