"""Classify an archived ht_02 attempt or one or both live evidence directories."""
from collections import Counter
import json
from pathlib import Path
import re
import sys


def joined(path):
    if path.is_file():
        return path.read_bytes()
    files = sorted(path.parent.glob(path.name + ".part-*"))
    if [int(p.name.rsplit("-", 1)[1]) for p in files] != list(range(len(files))):
        raise ValueError("nonconsecutive pieces for " + str(path))
    return b"".join(p.read_bytes() for p in files)


def read_logs(path):
    for name in ("service.log", "live.log", "container_full.log"):
        raw = joined(path / name)
        if raw:
            return raw.decode("utf8", "replace")
    return ""


def native(logs):
    sources = re.findall(r"HT_SRC ch=9 slot=10 local=(\d+) remote=(\d+) bytes=(\d+) delta=(\d+) raw=(0x\w+)", logs)
    posts = re.findall(r"HT_POST qp=(\d+) wr=(\d+) local=(\d+) remote=(\d+) bytes=(\d+) rc=(-?\d+)", logs)
    counts = Counter((int(l), int(r), int(b)) for _, _, l, r, b, rc in posts if int(rc) == 0)
    # Reuse of an address precludes proving one-to-one causality by matching it.
    recent = []
    for l, r, b, delta, raw in sources[-4:]:
        key = (int(l), int(r), int(b))
        recent.append(dict(local=l, remote=r, length=b, raw=raw,
                           tag_valid=int(raw, 16) & 0xffffff00 == 0xb00,
                           covers=int(delta)+4 <= int(b), matching_posts=counts[key]))
    return dict(sources=len(sources), posts=len(posts), recent=recent)


def review(path):
    logs = read_logs(path)
    state = json.loads((path / "state.json").read_text()) if (path / "state.json").exists() else {}
    events = []
    incomplete = 0
    for name in sorted({p.name.split(".part-")[0] for p in path.glob("events-*.jsonl*")}):
        for line in joined(path / name).splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                incomplete += 1
    events.sort(key=lambda row: row["ns"])
    count = Counter(e["event"] for e in events)
    has = lambda text: text in logs
    tags = sorted(set(re.findall(r"EP epoch timeout:[^\r\n]*?expect:0x[\da-fA-F]+", logs)))
    waits = sorted(set(re.findall(r"cmd:(\d+) label:-?\d+\] waiting .*?slot=(\d+)", logs)))
    mr = sorted(set(re.findall(r"GPU MR registration path=(\w+).*?ro_requested=(\d+)", logs)))
    reasons = []
    notes = []
    if has("mcErrorContextIsDestroyed"):
        notes.append("GPU_CONTEXT_DESTROYED_CHECK_TIMING")
    env_path = path / "launch_env.txt"
    env = {}
    if env_path.exists():
        env = dict(line.split("=", 1) for line in env_path.read_text().splitlines() if "=" in line)
        if env.get("HT_VARIANT") == "c12" and (
                env.get("UCCL_EP_DISPATCH_CONFIG") != "20,24,256,12,132" or
                env.get("UCCL_EP_COMBINE_CONFIG") != "20,10,256,16,128"):
            reasons.append("CONFIG_MISMATCH")
        if env.get("UCCL_EP_TRANSPORT") == "urma" and "HT05_PROFILE" not in env and not (
                has("[URMA] transport initialized") and has("udmac1d1e2")):
            reasons.append("URMA_NOT_CONFIRMED_YET")
    cfg_path = path / "config.txt"
    cfg = dict(line.split("=", 1) for line in cfg_path.read_text().splitlines()
               if "=" in line) if cfg_path.exists() else {}
    ht05 = "profile" in cfg or "HT05_PROFILE" in env or (path / "ht05.json").exists()
    if ht05:
        from ht05_verify import verify_worker
        meta = path / "ht05.json"
        if (path / "ht_diag").is_file() and (path / "ht_diag").read_text().strip() == "probe":
            loaded = {sha for e in events if e["event"] == "runtime" for lib, sha in e["libs"].items()
                      if "/uccl/ep." in lib}
            if loaded != {cfg.get("so_sha256")}:
                reasons.append("HT05_PROBE_BINARY_MISMATCH")
        reasons.extend(verify_worker(env, cfg, json.loads(meta.read_text()) if meta.exists() else {}, logs))
        if has("Trap Assert") or has("EP forwarder RDMA timeout") or has("DeepEP error:"):
            reasons.append("HT05_RUNTIME_ERROR")
    if (path / "guard_failed.txt").exists():
        reasons.append("GUARD")
    if (path / "timed_out.txt").exists():
        reasons.append("WATCHDOG_TIMEOUT")
    if tags:
        reasons.append("TAIL_VISIBLE_TAG_MISMATCH")
    if has("timeout (dispatch CPU)"):
        reasons.append("NOTIFY_COUNTER_TIMEOUT")
    if has("ibv_post_send failed") or has("Remote write OOB"):
        reasons.append("VERBS_POST_ERROR")
    if has("Error in sitecustomize") or any(int(rc) for rc in re.findall(r"HT_POST .*? rc=(-?\d+)", logs)):
        reasons.append("INSTRUMENT_OR_POST_FAILURE")
    if count["error"] or count["probe_failed"]:
        reasons.append("PYTHON_OR_HOOK_ERROR")
    if state.get("OOMKilled") or (state.get("Status") == "exited" and state.get("ExitCode") != 0):
        reasons.append("NONZERO_EXIT")
    checks = [e for e in events if e["event"] == "checked"]
    if any(not all(e[k] for k in ("payload", "experts", "weights", "combine")) for e in checks):
        reasons.append("WRONG_RESULT")
    mode = (path / "ht_diag").read_text().strip() if (path / "ht_diag").exists() else ""
    if mode in ("trace", "sync") and not count["enter"]:
        reasons.append("NO_HOOK_EVENTS_YET")
    if mode == "probe" and not any(e["event"] == "device" and e.get("bdf") for e in events):
        reasons.append("GPU_BDF_UNCONFIRMED")
    if mode == "probe" and (not count["probe_pass"] or
                            [e["count"] for e in checks] != [10, 11, 12, 22]*3 or
                            state.get("Status") != "exited" or state.get("ExitCode") != 0 or
                            (not ht05 and ("dmabuf","1") not in mr) or incomplete):
        reasons.append("PROBE_NOT_VERIFIED")
    if mode == "probe" and ht05 and [e.get("rows") for e in events if e["event"]=="case"] != [256]*9+[128,64,1]:
        reasons.append("HT05_TRANSITION_MISSING")
    stages = [e for e in events if e["event"] in ("enter", "returned", "gpu_done", "error")]
    evidence = [e for e in events if e["event"] in
                ("route", "target", "slot_sample", "reader_error", "reader_unavailable", "case")]
    return dict(path=str(path), mode=mode, profile=cfg.get("profile"), flags=reasons, notes=notes, mr=mr, epochs=tags, native=native(logs),
                waits=[dict(cmd={"3":"QUIET", "4":"BARRIER"}.get(cmd, cmd), slot=s)
                       for cmd,s in waits], startup_seen=has("Application startup complete"),
                container=state.get("Status"), events=dict(count), incomplete=incomplete,
                last_api=stages[-4:], target=evidence[-6:],
                calibration=[e for e in events if e["event"] == "calibration"],
                device=[e for e in events if e["event"] == "device"])


if __name__ == "__main__":
    failed = False
    for arg in sys.argv[1:]:
        p = Path(arg)
        paths = sorted(p.glob("rank*/evidence")) or [p]
        for path in paths:
            report = review(path)
            print(json.dumps(report, indent=2))
            failed |= bool(report["flags"]) or not read_logs(path)
    sys.exit(int(failed))
