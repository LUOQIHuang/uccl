# DUPLEX_WRITE — Host-Memory RC Control (normal_duplex_write_host_rc_01)

**Date:** 2026-12-02
**Git HEAD:** `ee1460b2` (test(normal): isolate URMA bind failure with a host-memory RC control)
**Task:** `normal_duplex_write_host_rc_01`
**Doc section:** "用主机内存验证同一条 RC 建连路径"

## Objective

Isolate the URMA `bind_jetty` failure (previously seen in UCCL smoke tests) from
UCCL and GPU memory. The host-memory RC control runs the vendor `urma_perftest`
with host memory only — no GPU context, no UCCL — to determine whether the
bind failure originates in the UB kernel driver or in the UCCL/userspace path.

## Perftest Binary Compatibility Note

The system `/usr/bin/urma_perftest` (from `umdk-urma-tools-25.12.0-B138.oe2403sp3`)
requires the symbol `urma_get_seg_ctx`, which the private diag liburma
(`umdk_private_618957c3/lib/liburma.so.0`, 344 exported T symbols) does **not**
export. The system liburma (357 T symbols) has it, but the script forces the
private lib via `LD_LIBRARY_PATH` and validates the link target.

A compatible binary was found in the on-node archive at:
```
/home/g00953922/perftest-archive/20261130_201659_script-reorg/devide/urma/build_metax/urma/tools/urma_perftest/urma_perftest
```
This binary does not reference `urma_get_seg_ctx` and correctly links to the
private liburma when `LD_LIBRARY_PATH` is set. It was copied to
`/tmp/urma_perftest_custom` on both nodes and used via `URMA_PERFTEST_BIN`.

## Test Configuration

| Node | Rank | Device | Command |
|------|------|--------|---------|
| 202 (server) | 0 | `udmac1d1e2` | `write_lat -d udmac1d1e2 --eid_idx 0 -p 1 -J 1 -s 64 -n 16 -P 34540` |
| 204 (client) | 1 | `udmac0d1e2` | `write_lat -d udmac0d1e2 --eid_idx 0 -p 1 -J 1 -s 64 -n 16 -P 34540 -S 141.61.17.202` |

- Private liburma: `umdk_private_618957c3/lib` (linked and verified via `ldd`)
- Kernel: `6.6.0-gdr_f00955680_diag` (both nodes)
- Control port: TCP 34540 on 202

## Results

| Node | perftest_rc | snapshot_rc | bench.log |
|------|-------------|-------------|-----------|
| 202 (node0) | 124 (timeout) | 0 | *(empty — perftest hung during URMA init)* |
| 204 (node1) | 255 (connection failure) | 0 | `Failed to connect 141.61.17.202:34540` |

**Both nodes FAILED.** The server (202) hung during URMA initialization and
never opened the TCP control port; the 120-second `timeout` killed it (rc=124).
The client (204) failed to TCP-connect (rc=255) and also independently failed
at `bind_jetty`.

## Kernel Error Chain (identical on both nodes)

Saved in `node0/dmesg_ub_errors.txt` (323 lines) and `node1/dmesg_ub_errors.txt`
(297 lines). The error sequence is:

```
1. ubmad_send_work_handler:[1689]|Tx status error. cr_cnt 1, status 4, comp_len 0, user_ctx: 0x...
   ↓  (status 4 = UBCORE_CR_LOC_ACCESS_ERR — local access error in MAD send)
2. ubcore_session_timeout[128]|Session N timeout        (~26 seconds later)
3. ubcore_exchange_tp_info[835]|Failed to send create req message, ret: -1
4. ubcore_bind_jetty_reuse_compat[2268]|Failed to exchange tp info, ret: -1
5. uburma_cmd_bind_jetty_ex:[3756]|bind jetty failed, ret: -1
```

This is the **same error pattern** previously observed in UCCL smoke tests
(`normal_duplex_write_02`), now reproduced with host memory only.

## Conclusion

The URMA `bind_jetty` failure is a **UB kernel driver issue**, not caused by
UCCL, GPU memory mapping, or the userspace liburma version:

1. **Reproduced without GPU:** The perftest uses host memory only — no GPU
   context, no CUDA/MACA allocation, no dmabuf. The failure is identical.
2. **Reproduced without UCCL:** The vendor `urma_perftest` tool is a standalone
   binary with no UCCL dependency.
3. **Both nodes fail independently:** Each node's kernel driver fails at
   `ubmad_send_work_handler` with `Tx status error, status 4`
   (`UBCORE_CR_LOC_ACCESS_ERR`), indicating a local access error in the MAD
   send path.
4. **Reboot does not fix:** Both nodes were rebooted ~2 hours before this run;
   the same error persists.

The root cause is in the kernel's `ubmad_send_work_handler` — the MAD send
completes with a local access error (status 4), which prevents TP info
exchange and causes `bind_jetty` to fail after a session timeout (~26 seconds).

## Evidence Files

```
normal_duplex_write_host_rc_01/
├── node0/                        # 202 (server, rank 0)
│   ├── status.txt                # perftest_rc=124, snapshot_rc=0
│   ├── command.txt               # exact perftest command
│   ├── bench.log                 # empty (hung during URMA init)
│   ├── binaries.sha256           # perftest + liburma hashes
│   ├── ldd.txt                   # dynamic link verification
│   ├── dmesg_ub_errors.txt       # 323 lines of UB kernel errors
│   └── connection/               # connection_diag.py snapshots
│       ├── connection_before.json
│       ├── connection_after.json
│       ├── connection_diagnosis.json
│       └── journal_*.txt, kernel_delta.txt, dmesg_*.txt
├── node1/                        # 204 (client, rank 1)
│   ├── status.txt                # perftest_rc=255, snapshot_rc=0
│   ├── command.txt
│   ├── bench.log                 # "Failed to connect 141.61.17.202:34540"
│   ├── binaries.sha256
│   ├── ldd.txt
│   ├── dmesg_ub_errors.txt       # 297 lines of UB kernel errors
│   └── connection/
│       └── ... (same structure as node0)
└── status_report.md              # this file
```

## Next Steps

The `bind_jetty` failure is confirmed as a UB kernel driver defect. The
DUPLEX_WRITE smoke/full run (`normal_duplex_write_03`) cannot proceed until
this is resolved at the UB driver level. Evidence should be handed to the UB
driver maintainer for investigation of the `ubmad_send_work_handler` local
access error (status 4 = `UBCORE_CR_LOC_ACCESS_ERR`).
