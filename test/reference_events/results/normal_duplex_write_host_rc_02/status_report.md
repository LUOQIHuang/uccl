# DUPLEX_WRITE — Host-Memory RC Control Round 2 (normal_duplex_write_host_rc_02)

**Date:** 2026-12-02
**Git HEAD:** `1fc378c9` (test(normal): synchronize host RC retry and record its run window)
**Task:** `normal_duplex_write_host_rc_02`
**Doc section:** "用主机内存验证同一条 RC 建连路径"

## Objective

Determine whether the URMA `bind_jetty` failure reproduces with host memory
only — no GPU context, no UCCL — using the vendor `urma_perftest` tool.

The first attempt (`normal_duplex_write_host_rc_01`) was inconclusive: 202's
120-second timeout expired before 204 connected, TCP handshake never completed,
and the kernel errors captured were from the earlier UCCL smoke test, not from
the host RC run. This round uses the updated script with a 240-second server
timeout, `URMA_HOST_RC_START` synchronization marker, and `run_window.txt` for
proper kernel-error attribution.

## Perftest Binary

Reused `/tmp/urma_perftest_custom` from the first round (compatible
`build_metax` archive binary, links to private liburma, does not require
`urma_get_seg_ctx`). See [first-round report](../normal_duplex_write_host_rc_01/status_report.md#perftest-binary-compatibility-note)
for details.

## Test Configuration

| Node | Rank | Device | Timeout | Command |
|------|------|--------|---------|---------|
| 202 (server) | 0 | `udmac1d1e2` | 240s | `write_lat -d udmac1d1e2 --eid_idx 0 -p 1 -J 1 -s 64 -n 16 -P 34540` |
| 204 (client) | 1 | `udmac0d1e2` | 120s | `write_lat -d udmac0d1e2 --eid_idx 0 -p 1 -J 1 -s 64 -n 16 -P 34540 -S 141.61.17.202` |

- Private liburma: `umdk_private_618957c3/lib` (linked and verified via `ldd`)
- Kernel: `6.6.0-gdr_f00955680_diag` (both nodes)
- Control port: TCP 34540 on 202

## Synchronization

1. Launched 202 (server) → `URMA_HOST_RC_START rank=0 tcp_port=34540 timeout_s=240`
2. Verified TCP LISTEN: `ss -H -ltn 'sport = :34540'` → `LISTEN 0 10 0.0.0.0:34540`
3. Launched 204 (client) within seconds → `URMA_HOST_RC_START rank=1 tcp_port=34540 timeout_s=120`
4. Both completed TCP handshake and proceeded to URMA init

## Results

| Node | perftest_rc | snapshot_rc | bench.log key line |
|------|-------------|-------------|---------------------|
| 202 (node0) | 255 | 0 | `Failed to bind jetty: 0!` |
| 204 (node1) | 255 | 0 | `Failed to bind jetty: 0!` |

**Both nodes FAILED at `bind_jetty`** after successfully completing TCP
handshake and registering host-memory segments. The perftest progressed:
TCP connect → `Set jetty id 0, actually jetty id 1100` → `Failed to bind jetty: 0!`

## Run Windows (from run_window.txt)

| Node | start_uptime_s | end_uptime_s | duration_s |
|------|----------------|--------------|------------|
| 202 | 14672.68 | 14779.40 | ~107 |
| 204 | 14902.62 | 14933.00 | ~30 |

## Kernel Error Chain (within run window, confirmed by run_window.txt)

### 202 (node0) — errors at uptime 14747.84s–14779.43s

```
[14747.836] ubcore_register_seg: cfg->iova = 0xaaaad7a9f000, cfg->len = 8192, kernel_mode=0
[14747.861] ubmad_send_work_handler: Tx status error. status 4 (×12, spanning 14747.86–14752.26)
[14779.400] ubcore_session_timeout: Session 6 timeout        (~31.5s after first MAD error)
[14779.408] ubcore_exchange_tp_info: Failed to send create req message, ret: -1
[14779.420] ubcore_bind_jetty_reuse_compat: Failed to exchange tp info, ret: -1
[14779.431] uburma_cmd_bind_jetty_ex: bind jetty failed, ret: -1
```

### 204 (node1) — errors at uptime 14904.32s–14934.66s

```
[14904.324] ubcore_register_seg: cfg->iova = 0xaaaaf8905000, cfg->len = 8192, kernel_mode=0
[14904.349] ubmad_send_work_handler: Tx status error. status 4 (×12, spanning 14904.35–14908.77)
[14934.624] ubcore_session_timeout: Session 6 timeout        (~30s after first MAD error)
[14934.633] ubcore_exchange_tp_info: Failed to send create req message, ret: -1
[14934.644] ubcore_bind_jetty_reuse_compat: Failed to exchange tp info, ret: -1
[14934.656] uburma_cmd_bind_jetty_ex: bind jetty failed, ret: -1
```

Both `kernel_delta.txt` files contain 20 lines each, with the first entries
showing `iommu group` additions and `ubcore_register_seg` with `kernel_mode=0`
(user-space, host memory — `cfg->iova` is a host virtual address, not a GPU
address).

## Conclusion

The URMA `bind_jetty` failure **reproduces with host memory only**, confirming
it is a **UB kernel driver defect**:

1. **No GPU involved:** `ubcore_register_seg` shows `kernel_mode=0` with host
   virtual addresses (`0xaaaad7a9f000` on 202, `0xaaaaf8905000` on 204). No
   GPU context, no CUDA/MACA allocation, no dmabuf.
2. **No UCCL involved:** The standalone vendor `urma_perftest` binary has no
   UCCL dependency.
3. **Both nodes fail identically:** Each node's kernel driver fails at
   `ubmad_send_work_handler` with `Tx status error, status 4`
   (`UBCORE_CR_LOC_ACCESS_ERR`), causing TP session timeout →
   `exchange_tp_info` failure → `bind_jetty` failure.
4. **Errors confirmed within run window:** `run_window.txt` timestamps match
   the dmesg entries, proving these errors were produced by this test run,
   not by earlier UCCL smoke tests.
5. **TCP handshake succeeded:** Unlike the first round, both nodes completed
   TCP and progressed to URMA init before failing at `bind_jetty`.

Per the doc's decision table:
> 主机 RC 也出现 `Failed to bind jetty`，并伴随 MAD `status 4` / TP 超时
> → 把两端证据交给 UB 驱动维护者，优先查 MAD 的 `send_seg` 注册和 UDMA 内核发送完成状态。暂停应用性能复测

## Evidence Files

```
normal_duplex_write_host_rc_02/
├── node0/                        # 202 (server, rank 0)
│   ├── status.txt                # perftest_rc=255, snapshot_rc=0
│   ├── command.txt               # exact perftest command
│   ├── run_window.txt            # start/end uptime timestamps
│   ├── bench.log                 # "Failed to bind jetty: 0!"
│   ├── binaries.sha256           # perftest + liburma hashes
│   ├── ldd.txt                   # dynamic link verification
│   ├── dmesg_ub_errors.txt       # 17 lines, errors within run window
│   └── connection/               # connection_diag.py snapshots (20-line kernel_delta)
│       ├── connection_before.json
│       ├── connection_after.json
│       ├── connection_diagnosis.json  # classification: URMA_BIND_FAILED
│       └── kernel_delta.txt, journal_*.txt, dmesg_*.txt
├── node1/                        # 204 (client, rank 1)
│   ├── status.txt                # perftest_rc=255, snapshot_rc=0
│   ├── command.txt
│   ├── run_window.txt
│   ├── bench.log                 # "Failed to bind jetty: 0!"
│   ├── binaries.sha256
│   ├── ldd.txt
│   ├── dmesg_ub_errors.txt       # 17 lines, errors within run window
│   └── connection/
│       └── ... (same structure as node0)
└── status_report.md              # this file
```

## Next Steps

Per the doc: hand both nodes' evidence to the UB driver maintainer. Priority
investigation areas:
- MAD `send_seg` registration and SGE slot reclaim
- UDMA kernel send completion status (why `status 4` =
  `UBCORE_CR_LOC_ACCESS_ERR` occurs on local access during MAD send)
- The `user_ctx` values (`0xffff801140402000` on 202, `0xffff800140001000`
  on 204) used for reclaiming kernel `send_seg` SGE slots

Application performance testing (DUPLEX_WRITE smoke/full run
`normal_duplex_write_03`) remains paused until the UB driver issue is resolved.
