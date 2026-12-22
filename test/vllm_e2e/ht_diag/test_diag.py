"""Offline checks. No CUDA, root, Docker or host harness needed."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from audit import offsets, check_config
from prepare import render, ROOT, MODES
from probe import route
from review import review, native
from wr_build import patch, ROOT as REPO


class Checks(unittest.TestCase):
    def test_launch(self):
        for mode in MODES:
            for variant in ("stock", "c12", "c16"):
                text = render(mode, variant, "29637")
                for key in ("guard.sh", "watch.sh", "check_policy.sh", "preflight.sh",
                            "UCCL_EP_COMBINE_CONFIG=20,10,256,16,128", "CUDA_VISIBLE_DEVICES=1"):
                    self.assertIn(key, text)
                self.assertEqual("/opt/htdiag/probe.py" in text, mode == "probe")
                self.assertEqual("/opt/htdiag/hook" in text, mode in ("sync", "trace"))
                self.assertEqual("UCCL_EP_DISPATCH_CONFIG=" in text, variant != "stock")
                subprocess.run([os.getenv("BASH_EXE", "bash"), "-n"], input=text.encode(), check=True)
        with self.assertRaises(ValueError):
            render("probe", "unrecognized", "99")

    def test_layout(self):
        combine = [20, 10, 256, 16, 128]
        for variant, chunk, cap in [("stock", 6, 132), ("c12", 12, 132), ("c16", 16, 128)]:
            cfg = [20, 24, 256, chunk, cap]
            check_config(cfg, combine, variant)
            for rank in (0, 1):
                one = offsets(cfg, 2048, 4, rank)
                two = offsets(cfg, 2048, 4, 1-rank)
                self.assertEqual(one["stride"], 4144)
                delta = one["send_tag"] - one["send_start"]
                self.assertEqual(one["remote_start"] + delta, two["recv_tag"])
                self.assertLessEqual(delta+4, one["max_bytes"])
                if rank == 1 and cap == 132:
                    self.assertEqual(one["recv_tag"], 20831844)
        with self.assertRaises(ValueError):
            check_config(cfg, combine, "c12")

    def test_routes(self):
        for rank in (0, 1):
            for count in (10, 11, 12, 22):
                ids = list(route(rank, count))
                self.assertEqual(len(ids), 256)
                self.assertTrue(all(len(set(row)) == 4 and 0 <= min(row) <= max(row) < 60 for row in ids))
                self.assertEqual(sum(any(i//30 != rank for i in row) for row in ids[234:]), count)

    def test_archives(self):
        for attempt, ro in ((2, "1"), (3, "0")):
            folder, = (ROOT.parent / "results/ht_02").glob("attempt%d_*" % attempt)
            a, b = [review(folder / ("rank%d/evidence" % rank)) for rank in (0, 1)]
            self.assertIn(("dmabuf", ro), b["mr"])
            self.assertEqual(a["waits"], [dict(cmd="BARRIER", slot="1150")])
            self.assertIn("NOTIFY_COUNTER_TIMEOUT", a["flags"])
            self.assertIn("TAIL_VISIBLE_TAG_MISMATCH", b["flags"])
            self.assertEqual(len(b["epochs"]), 1)
            self.assertIn("ch:9 rdma:1 src:0 token:10 slot:10 raw:0xbe14be87", b["epochs"][0])

    def test_split_results(self):
        from compare import BASE, compare
        root = BASE.parent
        a = review(root / "ht03_t01/rank0/evidence")
        b = review(root / "ht03_t01/rank1/evidence")
        self.assertEqual((a["last_api"][-1]["op"], a["last_api"][-1]["seq"]), ("dispatch",50))
        self.assertEqual((b["last_api"][-1]["event"], b["last_api"][-1]["seq"]), ("returned",49))
        self.assertIn("TAIL_VISIBLE_TAG_MISMATCH", b["flags"])
        trace = review(root / "ht03_t02/rank0/evidence")
        self.assertEqual(trace["events"]["returned"], 512)
        self.assertIn("GPU_CONTEXT_DESTROYED_CHECK_TIMING", trace["notes"])
        same = compare(BASE, BASE)
        self.assertTrue(same["same_rank0_schedule"])
        self.assertEqual(same["candidate"]["stages"]["decode_below_64"],
                         dict(steps=37, ms=11670.72, ge_1s=4))

    def test_urma_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"launch_env.txt").write_text("UCCL_EP_TRANSPORT=urma\nHT_VARIANT=c12\n")
            (path/"service.log").write_text("[URMA] transport initialized\nusing device 1/2: udmac1d1e2")
            self.assertIn("CONFIG_MISMATCH", review(path)["flags"])
            with (path/"launch_env.txt").open("a") as f:
                f.write("UCCL_EP_DISPATCH_CONFIG=20,24,256,12,132\nUCCL_EP_COMBINE_CONFIG=20,10,256,16,128\n")
            self.assertFalse(review(path)["flags"])

    def test_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p/"ht_diag").write_text("probe")
            (p/"service.log").write_text("GPU MR registration path=dmabuf requested=dmabuf ro_requested=1")
            (p/"state.json").write_text(json.dumps(dict(Status="exited", ExitCode=0)))
            self.assertIn("PROBE_NOT_VERIFIED", review(p)["flags"])
            events = [dict(event="checked", ns=i, count=v, payload=True, experts=True, weights=True,
                           combine=True) for i,v in enumerate([10,11,12,22]*3)]
            events.append(dict(event="device", ns=0, bdf="0000:26:00.0"))
            events.append(dict(event="probe_pass", ns=14))
            (p/"events-1.jsonl").write_text("\n".join(map(json.dumps, events)))
            self.assertFalse(review(p)["flags"])
            (p/"guard_failed.txt").touch()
            self.assertIn("GUARD", review(p)["flags"])

    def test_overlay(self):
        gpu, cpu = patch(*[(REPO / "ep/src" / name).read_text(encoding="utf8")
                           for name in ("internode.cu", "rdma.cpp")])
        self.assertEqual(gpu.count("HT_SRC "), 1)
        self.assertEqual(cpu.count("HT_POST "), 2)
        result = native("HT_SRC ch=9 slot=10 local=1 remote=2 bytes=20 delta=16 raw=0xb01\n"
                        "HT_POST qp=4 wr=1 local=1 remote=2 bytes=20 rc=0\n")
        self.assertEqual(result["recent"][0]["matching_posts"], 1)
        self.assertTrue(result["recent"][0]["tag_valid"])

    def test_injected_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p/"deep_ep.py").write_text("class Buffer:\n    def dispatch(self): pass\n    def combine(self): pass\n")
            env = dict(os.environ, HT_MODE="trace", HT_VARIANT="stock",
                       PYTHONPATH=os.pathsep.join([str(ROOT / "hook"), tmp]))
            subprocess.run([sys.executable, "-B", "-c",
                            "import audit; audit.emit=lambda *a,**kw:None; import deep_ep; "
                            "assert deep_ep.Buffer._ht_diag_installed"], cwd=p, env=env, check=True)


if __name__ == "__main__":
    unittest.main()
