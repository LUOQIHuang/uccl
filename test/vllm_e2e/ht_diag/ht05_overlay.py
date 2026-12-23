"""Build-only overlay for one URMA Normal Buffer per vLLM worker."""
from pathlib import Path
from prepare import change

HELPERS = Path(__file__).resolve().parents[2] / "server_retest/quiet_probe.inc"

HOST = r"""
#include <cstdio>
#include <cstdlib>
#include <cstring>
#if !defined(USE_URMA) || !defined(USE_MSCCLPP_FIFO_BACKEND) || !defined(MSCCLPP_DEVICE_COMPILE)
#error HT05 requires URMA with the MSCCL++ FIFO
#endif
namespace {
bool ht05_guard(bool ll, int ranks, int count, int rank, cudaStream_t stream,
                uint64_t const* handles) {
  if (ll) return false;
  static char const* profile = std::getenv("HT05_PROFILE");
  if (!profile) return false;
  static char const* backend = std::getenv("UCCL_EP_TRANSPORT");
  EP_HOST_ASSERT(backend && !std::strcmp(backend, "urma"));
  EP_HOST_ASSERT(ranks == 2 && NUM_MAX_NVL_PEERS == 1 && count == 32 &&
                 kNumProxyThs == 4 && kChannelPerProxy == 8);
  static auto const first_stream = stream;
  static auto const first_handles = handles;
  EP_HOST_ASSERT(stream == first_stream && handles == first_handles);
  static bool const enabled = std::strcmp(profile, "control") != 0;
  EP_HOST_ASSERT(!enabled || !std::strcmp(profile,"guard") || !std::strcmp(profile,"full"));
  static bool const logged = [&](){
    std::fprintf(stderr,"[HT05] profile=%s rank=%d fifos=32 quiet_per_site=%d\n",
                 profile,rank,enabled ? 4 : 32);
    return true;
  }();
  (void)logged;
  return enabled;
}
"""

# req_rptr is unused by QUIET, survives FIFO encoding and is never sent on the wire.
PROXY = r"""
      if (type == CmdType::QUIET) {
        auto const site = cmds_to_post[i].req_rptr;
        if (site >= 1 && site <= 3) {
          static thread_local unsigned ht05_seen = 0;
          if (!(ht05_seen & (1u << site))) {
            ht05_seen |= 1u << site;
            std::fprintf(stderr, "[HT05_DRAIN] proxy=%d site=%u outstanding=%zu\n",
                         int(cfg_.thread_idx), unsigned(site), size_t(urma_outstanding_ops_));
          }
        }
      }
"""


def guarded(original, site):
    return f"""    if (ht05_compact) {{
      __syncthreads();
      qs_collect(d2h_channel_addrs, num_d2h_channel_addrs);
      __syncthreads();
      if (thread_id == WARP_SIZE) qs_drain(d2h_channel_addrs, nvl_rank, {site});
    }} else {{
{original}
    }}"""


def patch(ep):
    gpu = ep / "src/internode.cu"
    src = gpu.read_text(encoding="utf8")
    inc = HELPERS.read_text(encoding="utf8")
    helpers = inc[inc.index("// End of producers"):inc.index("}  // namespace")]
    helpers = change(helpers, "handles, int nvl_rank) {", "handles, int nvl_rank, int site) {")
    helpers = change(helpers, "cmd.cmd_type = CmdType::QUIET;",
                     "cmd.cmd_type = CmdType::QUIET;\n    cmd.req_rptr = site;")
    src = change(src, "namespace uccl {", HOST + helpers + "}\nnamespace uccl {")
    header, body = src.split("__global__ void notify_dispatch(", 1)
    notify, rest = body.split("\nvoid notify_dispatch(", 1)
    middle, body = rest.split("__global__ void cached_notify(", 1)
    cached, end = body.split("\nvoid cached_notify(int hidden_int4", 1)
    sig = "void* atomic_buffer_ptr) {"
    new = "void* atomic_buffer_ptr, bool ht05_compact) {"
    notify = change(notify, sig, new)
    cached = change(cached, sig, new)
    original = """    if (thread_id == WARP_SIZE) {
      uccl::nvshmemi_ibgda_quiet(d2h_channel_addrs, num_d2h_channel_addrs,
                                 nvl_rank);
    }"""
    a, b, c = notify.split(original)
    if "put_nbi_warp" not in b or not b.rstrip().endswith("// Wait previous operations to be finished"):
        raise ValueError("review the producer boundary for the second QUIET")
    notify = a + guarded(original, 1) + b + guarded(original, 2) + c
    original = """    if (thread_id == WARP_SIZE)
      uccl::nvshmemi_ibgda_quiet(d2h_channel_addrs, num_d2h_channel_addrs,
                                 nvl_rank, 3);"""
    cached = change(cached, original, guarded(original, 3))
    # The same cached_notify kernel serves Combine. Leave Combine QUIET unchanged.
    enable = "ht05_guard(low_latency_mode, num_ranks, num_d2h_channel_addrs, rank, stream, d2h_channel_addrs)"
    anchor = "  SETUP_LAUNCH_CONFIG(1 + num_rdma_ranks, kNumThreads, stream);"
    middle = change(middle, anchor, "  bool ht05_compact = " + enable + ";\n" + anchor)
    anchor = "num_d2h_channel_addrs, atomic_buffer_ptr);"
    middle = change(middle, "                  " + anchor, "                  num_d2h_channel_addrs, atomic_buffer_ptr, ht05_compact);")
    anchor2 = "  LAUNCH_KERNEL(&cfg, cached_notify_func,"
    end = change(end, anchor2, "  bool ht05_compact = is_cached_dispatch && " + enable + ";\n" + anchor2)
    end = change(end, anchor, "num_d2h_channel_addrs, atomic_buffer_ptr, ht05_compact);")
    gpu.write_text(header + "__global__ void notify_dispatch(" + notify +
                   "\nvoid notify_dispatch(" + middle + "__global__ void cached_notify(" +
                   cached + "\nvoid cached_notify(int hidden_int4" + end, encoding="utf8")
    proxy = ep / "src/proxy.cpp"
    anchor = "      if (type == CmdType::QUIET) acked_wrs_.insert(wrs_to_post[i]);"
    proxy.write_text(change(proxy.read_text(encoding="utf8"), anchor, PROXY + anchor), encoding="utf8")
    binding = ep / "src/uccl_ep.cc"
    text = binding.read_text(encoding="utf8")
    for op, expected in (("dispatch", (24, 12, 132)), ("combine", (10, 16, 128))):
        prefix, body = text.split("std::optional<EventHandle> internode_" + op + "(", 1)
        pos = body.index("    EP_HOST_ASSERT(config.num_sms % 2 == 0);")
        nvl, chunk, slots = expected
        check = f'''    if (!low_latency_mode && std::getenv("HT05_PROFILE")) {{
      EP_HOST_ASSERT(config.num_sms == 20 && config.num_max_nvl_chunked_send_tokens == {nvl} &&
                     config.num_max_nvl_chunked_recv_tokens == 256 &&
                     config.num_max_rdma_chunked_send_tokens == {chunk} &&
                     config.num_max_rdma_chunked_recv_tokens == {slots});
      static bool const logged = [](){{
        std::fprintf(stderr,"[HT05_CONFIG] {op}=20,{nvl},256,{chunk},{slots}\\n");
        return true;
      }}();
      (void)logged;
    }}
'''
        text = prefix + "std::optional<EventHandle> internode_" + op + "(" + body[:pos] + check + body[pos:]
    binding.write_text("#include <cstdlib>\n#include <cstdio>\n" + text, encoding="utf8")
