# DUPLEX_WRITE Smoke Test (normal_duplex_write_04)

**Date:** 2026-12-07
**Git HEAD:** `874dad04` (test(normal): bracket duplex microbenchmarks with matched Dispatch baselines)
**Task:** `normal_duplex_write_04`
**Doc:** `test/reference_events/DUPLEX_WRITE.zh-CN.md` — "环境恢复后的短验证"

## Objective

Per the updated DUPLEX_WRITE doc, run a 128-token URMA Normal smoke test to
verify whether URMA RC connection can be established after the latest reboot.
The smoke test uses the UCCL native entry with existing builds.

## Environment Fixes Applied This Session

Two preflight issues were found and fixed before the smoke test could proceed:

1. **PCIe Atomic Request not enabled**: The GPU bridge's `CAP_EXP+28.w` register
   was `0020` (bit 6 clear). The preflight check requires bit 6 (0x40) set.
   Fixed with `sudo setpci -s <bridge> CAP_EXP+28.w=0060` on both nodes
   (202: `20:08.0`, 204: `20:00.0`).

2. **`/dev/dri/renderD128` permission denied**: Only `card0` had been chmod'd
   to 666; `renderD128` and `card1` were still `crw-rw----`. Fixed with
   `sudo chmod 666 /dev/dri/renderD128 /dev/dri/card1` on both nodes.

## Test Configuration

| Node | RANK | IFACE | URMA_DIAG_GPU_PCI | HCA |
|------|------|-------|-------------------|-----|
| 202 | 0 | enp33s0 | 0000:26:00.0 | rocep161s0f0 |
| 204 | 1 | enp34s0f5u1u4 | 0000:21:00.0 | rocep161s0f0 |

Command: `bash test/reference_events/run_same_kernel_gap.sh --study write --action run --part smoke --job normal_duplex_write_04 --node-rank $RANK --ifname $IFACE`

## Preflight Results

After fixing PCIe Atomic and /dev permissions, the preflight passed:
- `MODE_PARITY_CHECK_PASSED` on both nodes
- UCCL native mode, device, normal_completion, normal_submit_schedule,
  normal_fadd_fence, normal_atomic_roles all checked True
- GPU initialized successfully (renderD128 accessible)

## Smoke Test Result: FAILED (URMA_BIND_FAILED)

Both nodes reached `session.connect()` in the UCCL test but failed at
`urma_bind_jetty`:

| Node | Error | Classification |
|------|-------|----------------|
| 202 | `urma_bind_jetty failed: rc=4096 (Unknown error 4096)` | URMA_BIND_FAILED |
| 204 | `urma_bind_jetty failed: rc=4096 (Unknown error 4096)` | URMA_BIND_FAILED |

The UCCL bench.log shows the failure occurs after `Connected all trees` (MCCL
tree topology established), when UCCL attempts to bind the URMA jetty:
```
master:107900:108048 [0] MCCL INFO Connected all trees
UcclProxy thread 2 failed with exception: urma_bind_jetty failed: rc=4096 (Unknown error 4096)
```

## Kernel Error Chain (dmesg)

Same UB driver error chain as all previous attempts:

```
ubmad_send_work_handler: Tx status error, status 4 (UBCORE_CR_LOC_ACCESS_ERR)
  → ubcore_session_timeout
  → ubcore_exchange_tp_info: Failed to send create req message
  → ubcore_bind_jetty_reuse_compat: Failed to exchange tp info
  → uburma_cmd_bind_jetty_ex: bind jetty failed
```

UDMA srcversion: `A3473D20CABD75A33EAD171` (unchanged from all prior runs).

## Conclusion

The UB kernel driver `bind_jetty` bug persists after reboot and after
installing `python3-ubs-engine`. This is the 6th consecutive failure at the
same point with the identical error chain:

1. `host_rc_01` — TCP timeout (inconclusive)
2. `host_rc_02` — bind_jetty failed (host memory, no GPU/UCCL)
3. `host_rc_aux_01` — bind_jetty failed with UDMA aux diagnostic
4. Post-reboot host RC — bind_jetty failed
5. Post-ubs-engine host RC — bind_jetty failed
6. **This smoke test** — bind_jetty failed (full UCCL+GPU path)

Per the doc: "若仍失败，停止正式微测，提供两端 `urma_smoke/` 结果。"

## Evidence Files

```
normal_duplex_write_04/urma_smoke/
├── node0/                         # 202
│   ├── preflight.json
│   ├── normal/
│   │   ├── bench.log              # urma_bind_jetty failed: rc=4096
│   │   ├── case_failure.json      # fatal_benchmark_error
│   │   ├── kernel_before.txt
│   │   ├── kernel_after.txt
│   │   └── ... (status, runtime, counters, urma_preflight)
│   └── ... (host, build_manifest, dispatch_sites, lscpu, setup)
├── node1/                         # 204
│   ├── normal/
│   │   ├── bench.log              # urma_bind_jetty failed: rc=4096
│   │   └── ...
│   └── ...
├── console/node0/
│   ├── run.log
│   └── connection/                # EID, UB device state, kernel logs
│       ├── connection_diagnosis.json  # URMA_BIND_FAILED
│       ├── kernel_delta.txt
│       └── ...
├── console/node1/
│   └── connection/
│       └── ...
└── status_report.md               # this file
```
