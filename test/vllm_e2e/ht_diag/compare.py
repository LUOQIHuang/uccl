"""Compare two fixed-prompt ht_03-style runs. Input paths contain rank0, rank1."""
import json
import re
import sys
from pathlib import Path

from review import joined, read_logs, review

ITER = re.compile(r"Iteration\((\d+)\): (\d+) context requests, (\d+) context tokens, "
                  r"(\d+) generation requests, (\d+) generation tokens, "
                  r"iteration elapsed time: ([\d.]+) ms")
BASE = Path(__file__).resolve().parent.parent / "results/ht_03/ht03_final01"


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def steps(log):
    rows = [(*map(int, m.groups()[:5]), float(m[6])) for m in ITER.finditer(log)]
    # Ignore small service smoke checks before the fixed 128x128 benchmark.
    starts = [i for i, row in enumerate(rows) if row[1:5] == (1, 128, 0, 0)]
    require(len(starts) == 1, "expected exactly one rank0 benchmark start")
    rows = rows[starts[0]:]
    require(all(b[0] == a[0]+1 for a, b in zip(rows, rows[1:])), "missing iterations")
    require(sum(x[2] for x in rows) == 8192 and sum(x[4] for x in rows) == 8128,
            "expected 64 requests on rank0. Recheck DP split or log completeness")
    return [row for row in rows if row[2] or row[4]]


def breakdown(rows):
    groups = {"context_or_mixed": [], "decode_64": [], "decode_below_64": []}
    for row in rows:
        key = "context_or_mixed" if row[2] else ("decode_64" if row[4] == 64 else "decode_below_64")
        groups[key].append(row[-1])
    return {k: dict(steps=len(v), ms=round(sum(v), 2), ge_1s=sum(t >= 1000 for t in v))
            for k, v in groups.items()}


def load(root):
    def rank(r):
        return root / ("rank%d" % r) if (root / ("rank%d" % r)).is_dir() else root / ("node%d" % r)
    bench = rank(0) / "metrics/performance"
    tokens = json.loads(joined(bench / "tokens.json"))
    result = json.loads(joined(bench / "result.json"))
    check = json.loads(joined(bench / "check.json"))
    require(check["pass_basic_checks"] and len(tokens) == result["completed"] == 128 and
            result["failed"] == 0 and result["max_concurrency"] == 128 and
            len({x["request_id"] for x in tokens}) == 128, "request check failed")
    require(all(x["success"] and len(x["input_token_ids_sent"]) == 128 and
                x["input_token_ids_sent"] == x["input_token_ids"] and
                len(x["output_token_ids"]) == 128 for x in tokens), "wrong request lengths or contents")
    payload = {(tuple(x["input_token_ids_sent"]), tuple(x["output_token_ids"])) for x in tokens}
    require(len(payload) == 1, "not one fixed prompt and output")
    pair = json.loads(joined(rank(0)/"evidence/pair_verified.json"))
    require(pair.get("pass") is True, "pair verification failed")
    records = []
    for r in (0, 1):
        ev = rank(r) / "evidence"
        diag = review(ev)
        require(not diag["flags"] and read_logs(ev), f"rank{r}: {diag['flags']} or empty log")
        config = dict(line.split("=", 1) for line in (ev/"config.txt").read_text().splitlines() if "=" in line)
        runtime = json.loads(joined(ev / "runtime_verified.json"))
        require(runtime["backend"] == config["backend"] and runtime["so_sha256"] == config["so_sha256"],
                "runtime and launch disagree")
        if config.get("mode") == "serve" and config["backend"] == "urma":
            env = dict(line.split("=", 1) for line in (ev/"launch_env.txt").read_text().splitlines())
            expected = dict(HT_MODE="serve", HT_VARIANT="c12", UCCL_EP_TRANSPORT="urma",
                            UCCL_EP_DISPATCH_CONFIG="20,24,256,12,132",
                            UCCL_EP_COMBINE_CONFIG="20,10,256,16,128", CUDA_VISIBLE_DEVICES="1",
                            UCCL_URMA_DEV_NAME="udmac1d1e2", UCCL_URMA_TM="rc",
                            UCCL_URMA_WRITE_ORDER="relax", UCCL_METAX_URMA_HOST_ATOMICS="0")
            require(expected.items() <= env.items(), "unexpected URMA launch settings")
        records.append(dict(backend=config["backend"], profile=config.get("profile"), variant=config.get("variant", "unrecorded"),
                            gpu=config["gpu_bdf"], boot=config["boot_id"], image=config["image"],
                            ep=runtime["so_sha256"], maca=runtime["maca_runtime_sha256"], notes=diag["notes"]))
    require(records[0]["backend"] == records[1]["backend"] and records[0]["variant"] == records[1]["variant"],
            "ranks used different launch settings")
    require(records[0]["profile"] == records[1]["profile"], "ranks used different optimization profiles")
    if records[0]["profile"]:
        require(records[0]["ep"] == records[1]["ep"], "HT05 requires one binary on both ranks")
    rows = steps(read_logs(rank(0) / "evidence"))
    fields = ("duration", "output_throughput", "mean_ttft_ms", "mean_tpot_ms", "mean_e2el_ms")
    return dict(ranks=records, stages=breakdown(rows), metrics={k: result[k] for k in fields}), payload, rows


def compare(base, candidate):
    a, pa, ra = load(base)
    b, pb, rb = load(candidate)
    require(pa == pb, "input or output differs from reference")
    same = [x[1:5] for x in ra] == [x[1:5] for x in rb]
    differences = sorted({key for x, y in zip(a["ranks"], b["ranks"]) for key in x if x[key] != y[key]})
    delta = {k: round((b["metrics"][k] / v - 1) * 100, 2) for k, v in a["metrics"].items()}
    return dict(reference=a, candidate=b, different_fields=differences, same_rank0_schedule=same,
                candidate_vs_reference_pct=delta,
                rank0_stage_delta_ms={k: round(b["stages"][k]["ms"] - v["ms"], 2)
                                      for k, v in a["stages"].items()} if same else None)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--reference", type=Path, default=BASE)
    args = parser.parse_args()
    print(json.dumps(compare(args.reference, args.candidate), indent=2))
