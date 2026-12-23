"""Optional isolated diagnostic build. Run in the original Python 3.10 build environment."""
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[3]
GPU = r"""
          if (channel_id == 9 && lane_id == 0 && rdma_rank == 0 &&
              dst_rdma_rank == 1 && synced_last_issued_tail <= 10 &&
              synced_last_issued_tail + num_tokens_to_issue > 10) {
            auto const tag_delta = (10 - dst_slot_idx) * num_bytes_per_token +
                                   hidden_bytes + scale_bytes + sizeof(int);
            auto const raw_marker = ld_volatile_global(
                reinterpret_cast<int const*>(src_ptr + tag_delta));
            printf("HT_SRC ch=9 slot=10 local=%llu remote=%llu bytes=%llu delta=%llu raw=0x%x\n",
                   (unsigned long long)(src_ptr - reinterpret_cast<uint64_t>(original_rdma_buffer_ptr)),
                   (unsigned long long)(dst_ptr - reinterpret_cast<uint64_t>(original_rdma_buffer_ptr)),
                   (unsigned long long)num_bytes_per_msg, (unsigned long long)tag_delta,
                   (unsigned)raw_marker);
          }
"""
CPU = r"""
        if (my_rank == 0 && dst_rank == 1) {
          for (auto const& ht_wr : wrs) {
            if (ht_wr.opcode != IBV_WR_RDMA_WRITE &&
                ht_wr.opcode != IBV_WR_RDMA_WRITE_WITH_IMM) continue;
            auto ht_remote = ht_wr.wr.rdma.remote_addr - ctx->remote_addr;
            auto ht_local = ht_wr.sg_list->addr - reinterpret_cast<uintptr_t>(ctx->mr->addr);
            // Includes the ch9 receive region for both 128 and 132 slots.
            // May contain unrelated writes. Match the exact interval offline.
            if (ht_remote < 18u * 1024 * 1024 || ht_remote >= 22u * 1024 * 1024) continue;
            fprintf(stderr, "HT_POST qp=%u wr=%llu local=%llu remote=%llu bytes=%u rc=%d\n",
                    qp->qp_num, (unsigned long long)ht_wr.wr_id, (unsigned long long)ht_local,
                    (unsigned long long)ht_remote, ht_wr.sg_list->length, ret);
          }
        }
"""


def patch(gpu, cpu):
    marker = "          uccl::nvshmemi_ibgda_put_nbi_warp</*use_normal_mode=*/true>(\n              dst_ptr -"
    anchor = "        int ret = ibv_post_send(qp, &wrs[0], &bad);"
    if gpu.count(marker) != 1 or cpu.count(anchor) != 2:
        raise ValueError("source changed, review the instrumentation anchors")
    return gpu.replace(marker, GPU + marker), cpu.replace(anchor, anchor + CPU)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=Path)
    parser.add_argument("--stage-only", action="store_true")
    parser.add_argument("--ht05", action="store_true", help="URMA HT optimization instead of WR tracing")
    args = parser.parse_args()
    out = args.target.resolve()
    source = Path(os.environ.get("UCCL_BUILD_ROOT", "/home/f00955680/uccl-ep-env/build-ro-20261216")).resolve()
    if source == out or source in out.parents or ROOT == out or ROOT in out.parents:
        raise ValueError("choose a fresh directory outside both the baseline and checkout")
    if not args.stage_only and sys.version_info[:2] != (3, 10):
        raise RuntimeError("use the original aarch64 Python 3.10 build environment")
    out.mkdir(parents=True, exist_ok=False)
    ep = out / "tree/ep"
    for folder in ("ep/src", "ep/include", "include"):
        shutil.copytree(ROOT / folder, out / "tree" / folder)
    shutil.copy2(ROOT / "ep/setup.py", ep)
    if args.ht05:
        import ht05_overlay
        ht05_overlay.patch(ep)
    else:
        gpu, cpu = ep / "src/internode.cu", ep / "src/rdma.cpp"
        g, c = patch(gpu.read_text(encoding="utf8"), cpu.read_text(encoding="utf8"))
        gpu.write_text(g, encoding="utf8")
        cpu.write_text(c, encoding="utf8")
    if args.stage_only:
        return
    env = os.environ.copy()
    env.update(USE_METAX="1", USE_DMABUF="1", USE_URMA="1", USE_URMA_METAX="0",
               USE_LIBFABRIC_CXI="0", MAX_NUM_GPUS="1", NUM_MAX_NVL_PEERS="1",
               PER_EXPERT_BATCHING="0", UCCL_REFERENCE_EVENTS="0", UCCL_GPU_STAGE_TRACE="0")
    for key in ("MACA_PATH", "CUCC_TARGETS", "URMA_INCLUDE_DIR", "URMA_LIBRARY_DIR"):
        if not env.get(key):
            raise RuntimeError("provide original SDK setting " + key)
    dest = Path("uccl/ep.cpython-310-aarch64-linux-gnu.so")
    if not (source / "out/runtime" / dest).is_file():
        raise RuntimeError("missing ht_02 runtime")
    subprocess.run([sys.executable, "setup.py", "build_ext", "--build-lib", str(out / "lib"),
                    "--build-temp", str(out / "obj")], cwd=ep, env=env, check=True)
    module = out / "lib" / dest.name
    if not module.is_file():
        raise RuntimeError("wrong ABI in diagnostic build")
    shutil.copytree(source / "out/runtime", out / "out/runtime")
    shutil.copytree(source / "deps", out / "deps")
    shutil.copy2(module, out / "out/runtime" / dest)
    if args.ht05:
        import json
        # Match the nanobind ABI and the Python caller. Keep the server package entry point.
        for name in ("buffer.py", "utils.py"):
            shutil.copy2(ROOT / "ep/bench" / name, out / "out/runtime/deep_ep" / name)
        def sha(path):
            return hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = dict(kind="ht05", ep=sha(module), original=sha(source / "out/runtime" / dest),
                        sources={name: sha(ep / "src" / name) for name in
                                 ("internode.cu","uccl_ep.cc","proxy.cpp","urma_transport.cpp")},
                        python={name: sha(out / "out/runtime/deep_ep" / name) for name in
                                ("buffer.py","utils.py")})
        (out / "ht05.json").write_text(json.dumps(manifest, indent=2))
    print("Diagnostic build:", out)
    print("UCCL_EXPECTED_SO_SHA=" + hashlib.sha256(module.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
