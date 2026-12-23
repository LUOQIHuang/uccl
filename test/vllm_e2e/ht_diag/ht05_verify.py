"""Verify the isolated HT05 binary, worker settings and actual URMA drain events."""
import hashlib
import json
import re
import sys
from pathlib import Path


def verify_build(root):
    meta = json.loads((root / "ht05.json").read_text())
    runtime = root / "out/runtime"
    if meta["kind"] != "ht05" or meta["ep"] == meta["original"]:
        raise ValueError("not an isolated HT05 build")
    paths = {runtime / "uccl/ep.cpython-310-aarch64-linux-gnu.so": meta["ep"]}
    for name in ("buffer.py", "utils.py"):
        paths[runtime / "deep_ep" / name] = meta["python"][name]
    for path, sha in paths.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
            raise ValueError("HT05 manifest mismatch: " + str(path))
    return meta["ep"]


def verify_worker(env, config, manifest, logs):
    profile = config.get("profile")
    rank = config.get("rank")
    if profile not in ("full", "guard", "control") or rank not in ("0", "1"):
        return ["HT05_BAD_PROFILE"]
    fence = "tail-off" if rank == "1" and profile == "full" else "on"
    tail = "off" if fence == "tail-off" else "on"
    expected = dict(HT05_PROFILE=profile, HT_VARIANT="c12", UCCL_EP_TRANSPORT="urma",
                    UCCL_URMA_DEV_NAME="udmac1d1e2", UCCL_URMA_TM="rc",
                    UCCL_METAX_URMA_HOST_ATOMICS="0", UCCL_URMA_NORMAL_FADD_FENCE=fence, UCCL_URMA_NORMAL_COMPLETION="all",
                    UCCL_URMA_NORMAL_WRITE_ORDER="relax", UCCL_URMA_NORMAL_SUBMIT_SCHEDULE="lane-mixed")
    flags = []
    if not expected.items() <= env.items():
        flags.append("HT05_ENV_MISMATCH")
    if manifest.get("kind") != "ht05" or manifest.get("ep") != config.get("so_sha256"):
        flags.append("HT05_BINARY_MISMATCH")
    devices = re.findall(r"\[URMA\] rank=\d+ thread=(\d+) using device \d+/\d+: (\S+)", logs)
    if set(devices) != {(str(p), "udmac1d1e2") for p in range(4)}:
        flags.append("HT05_DEVICE_UNCONFIRMED")
    quiet = 32 if profile == "control" else 4
    required = {
        "PROFILE": f"[HT05] profile={profile} rank={rank} fifos=32 quiet_per_site={quiet}",
        "DISPATCH": "[HT05_CONFIG] dispatch=20,24,256,12,132",
        "COMBINE": "[HT05_CONFIG] combine=20,10,256,16,128",
        "NORMAL": "[URMA] mode=normal channels=8 endpoints=9",
        "ORDER": "write_order=relax",
        "FENCE": "normal_completion=all normal_submit_schedule=lane-mixed normal_fadd_fence="
                 + fence + " fadd_order=strong barrier_fence=per_request",
        "TAIL": f"[URMA_FADD_ROLE] role=tail fence={tail} order=strong",
    }
    for key, text in required.items():
        if text not in logs:
            flags.append("HT05_MISSING_" + key)
    for role, actual, order in re.findall(r"\[URMA_FADD_ROLE\] role=(\w+) fence=(\w+) order=(\w+)", logs):
        if order != "strong" or actual != (tail if role == "tail" else "on"):
            flags.append("HT05_FENCE_CONFLICT")
            break
    seen = {(int(p), int(s), int(n)) for p,s,n in
            re.findall(r"\[HT05_DRAIN\] proxy=(\d+) site=(\d+) outstanding=(\d+)", logs)}
    if profile == "control" and seen:
        flags.append("HT05_UNEXPECTED_GUARD")
    if profile != "control" and not {(p, s, 0) for p in range(4) for s in (1, 2)} <= seen:
        flags.append("HT05_INCOMPLETE_DRAINS")
    if any(n for p,s,n in seen):
        flags.append("HT05_OUTSTANDING")
    return flags


if __name__ == "__main__":
    print(verify_build(Path(sys.argv[1])))
