"""CPU-only HT05 checks including both ranks' shell settings and evidence gates."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ht05_verify import verify_build, verify_worker
from prepare import render, ROOT
from probe import route
from review import review
from wr_build import ROOT as REPO

BASH = os.environ.get("BASH_EXE", "bash")


class HT05(unittest.TestCase):
    def test_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "isolated"
            subprocess.run([sys.executable, "-B", str(ROOT / "wr_build.py"),
                            "--stage-only", "--ht05", str(target)], check=True)
            tree = target / "tree/ep/src"
            source = (tree / "internode.cu").read_text(encoding="utf8")
            original = (REPO / "ep/src/internode.cu").read_text(encoding="utf8")
            self.assertEqual(source.count("qs_collect(d2h_channel_addrs"), 3)
            self.assertEqual(source.count("qs_drain(d2h_channel_addrs"), 3)
            self.assertEqual(source.count("uccl::nvshmemi_ibgda_quiet("), 3)
            self.assertEqual(source.count("nvshmem_sync_with_same_gpu_idx("),
                             original.count("nvshmem_sync_with_same_gpu_idx("))
            self.assertIn("is_cached_dispatch && ht05_guard", source)
            self.assertEqual(source.count("atomic_buffer_ptr, ht05_compact);"), 2)
            self.assertNotIn("HT_SRC", source)
            self.assertIn("HT05_DRAIN", (tree / "proxy.cpp").read_text(encoding="utf8"))
            self.assertEqual((tree / "uccl_ep.cc").read_text(encoding="utf8").count("[HT05_CONFIG]"), 2)
            self.assertEqual((tree / "urma_transport.cpp").read_bytes(),
                             (REPO / "ep/src/urma_transport.cpp").read_bytes())

    def test_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = ["uccl/ep.cpython-310-aarch64-linux-gnu.so", "deep_ep/utils.py", "deep_ep/buffer.py"]
            sha = hashlib.sha256(b"ht05").hexdigest()
            for rel in files:
                p = root / "out/runtime" / rel
                p.parent.mkdir(exist_ok=True, parents=True)
                p.write_bytes(b"ht05")
            (root / "ht05.json").write_text(json.dumps(dict(kind="ht05", original="old", ep=sha,
                                                          python={"utils.py": sha, "buffer.py": sha})))
            self.assertEqual(verify_build(root), sha)
            p.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                verify_build(root)

    def test_profiles(self):
        for profile in ("control", "guard", "full"):
            text = render("serve", "c12", 29637, profile)
            subprocess.run([BASH, "-n"], input=text.encode(), check=True)
            fragment = text[text.index("fence=on"):text.index('cp "$BUILD_ROOT/ht05.json"')]
            for rank in ("0", "1"):
                script = 'set -eu\nrank=' + rank + '\nenvs=()\n' + fragment + '\nprintf "%s\\n" "$' + '{envs[@]}"'
                out = subprocess.check_output([BASH], input=script.encode()).decode()
                env = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
                fence = "tail-off" if profile == "full" and rank == "1" else "on"
                self.assertEqual(env["UCCL_URMA_NORMAL_FADD_FENCE"], fence)
                env.update(HT_VARIANT="c12", UCCL_EP_TRANSPORT="urma", UCCL_URMA_DEV_NAME="udmac1d1e2",
                           UCCL_URMA_TM="rc", UCCL_METAX_URMA_HOST_ATOMICS="0")
                cfg = dict(rank=rank, profile=profile, so_sha256="hash")
                manifest = dict(kind="ht05", ep="hash")
                quiet = 32 if profile == "control" else 4
                logs = (f"[HT05] profile={profile} rank={rank} fifos=32 quiet_per_site={quiet}\n"
                        "[HT05_CONFIG] dispatch=20,24,256,12,132\n[HT05_CONFIG] combine=20,10,256,16,128\n"
                        "[URMA] mode=normal channels=8 endpoints=9 write_order=relax "
                        "normal_completion=all normal_submit_schedule=lane-mixed "
                        f"normal_fadd_fence={fence} fadd_order=strong barrier_fence=per_request\n"
                        f"[URMA_FADD_ROLE] role=tail fence={'on' if fence=='on' else 'off'} order=strong\n")
                if profile != "control":
                    self.assertIn("HT05_INCOMPLETE_DRAINS", verify_worker(env, cfg, manifest, logs))
                    logs += "".join(f"[HT05_DRAIN] proxy={p} site={s} outstanding=0\n"
                                    for p in range(4) for s in (1, 2))
                self.assertIn("HT05_DEVICE_UNCONFIRMED", verify_worker(env, cfg, manifest, logs))
                logs += "".join(f"[URMA] rank=0 thread={p} using device 0/1: udmac1d1e2\n" for p in range(4))
                self.assertFalse(verify_worker(env, cfg, manifest, logs))
                with tempfile.TemporaryDirectory() as tmp:
                    evidence = Path(tmp)
                    docs = {"launch_env.txt": dict(env, UCCL_EP_DISPATCH_CONFIG="20,24,256,12,132",
                                                   UCCL_EP_COMBINE_CONFIG="20,10,256,16,128"),
                            "config.txt": cfg}
                    for file, fields in docs.items():
                        (evidence / file).write_text("".join(f"{k}={v}\n" for k, v in fields.items()))
                    (evidence / "service.log").write_text(logs)
                    (evidence / "ht05.json").write_text(json.dumps(manifest))
                    (evidence / "ht_diag").write_text("serve")
                    self.assertEqual(review(evidence)["flags"], [])
                    (evidence / "ht_diag").write_text("probe")
                    self.assertIn("HT05_PROBE_BINARY_MISMATCH", review(evidence)["flags"])
                self.assertIn("HT05_FENCE_CONFLICT", verify_worker(env, cfg, manifest, logs +
                              "[URMA_FADD_ROLE] role=head fence=off order=strong"))
        with self.assertRaises(ValueError):
            render("serve", "stock", 29637, "full")

    def test_transition(self):
        for rank in (0,1):
            for n in (256,128,64,1):
                rows = list(route(rank, 22, n))
                self.assertEqual(len(rows), n)
                self.assertTrue(all({v//30 for v in row} == {0,1} for row in rows))
                if n == 128:
                    self.assertEqual(len(rows[9*((n+9)//10):]),11)


if __name__ == "__main__":
    unittest.main()
