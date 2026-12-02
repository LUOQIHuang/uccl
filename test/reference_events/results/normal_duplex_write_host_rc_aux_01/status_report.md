# URMA Environment Recovery — Auxiliary Diagnostic Run (normal_duplex_write_host_rc_aux_01)

**Date:** 2026-12-02
**Git HEAD:** `28dc7d0b` (docs(urma): add a standalone environment recovery runbook)
**Task:** `normal_duplex_write_host_rc_aux_01`
**Doc:** `test/reference_events/URMA_ENV_RECOVERY.zh-CN.md` — "无备份时采集一次驱动辅助信息"

## Objective

With no environment backup available, collect UDMA driver auxiliary diagnostic
information during the host-memory RC `bind_jetty` failure. The `dump_aux_info`
module parameter (`/sys/module/udma/parameters/dump_aux_info`) was enabled on
202 to make the UDMA driver dump device register values when CQE errors occur.

## Procedure

Per the recovery runbook:

1. **Read-only check** of `dump_aux_info` on 202 → `N` (parameter exists, readable)
2. **Launch on 202** (server, rank 0): saved original value (`N`), set to `Y`
   via sudo, ran `urma_host_rc.sh 0 normal_duplex_write_host_rc_aux_01` with
   `URMA_PERFTEST_BIN=/tmp/urma_perftest_custom`, trap restores original value
   on exit
3. **Verify LISTEN**: `ss -H -ltn 'sport = :34540'` → `LISTEN 0 10 0.0.0.0:34540`
4. **Launch on 204** (client, rank 1): `URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 1 normal_duplex_write_host_rc_aux_01`
5. **Verify restoration**: `dump_aux_info` restored to `N` on 202 after test exit

## Results

| Node | perftest_rc | snapshot_rc | dump_aux_info | bench.log |
|------|-------------|-------------|---------------|-----------|
| 202 (node0) | 255 | 0 | Y (during test), restored to N | `Failed to bind jetty: 0!` |
| 204 (node1) | 255 | 0 | N (not modified) | `Failed to bind jetty: 0!` |

Both nodes completed TCP handshake, registered host-memory segments
(`kernel_mode=0`), and failed at `bind_jetty` — same as previous rounds.

## Run Windows

| Node | start_uptime_s | end_uptime_s |
|------|----------------|--------------|
| 202 | 62401.69 | 62462.98 |
| 204 | 62586.35 | 62616.58 |

## New Device Auxiliary Information (202 only, `dump_aux_info=Y`)

Enabling `dump_aux_info=Y` on 202 produced **234 lines of UDMA device register
dumps** in the kernel log during the run window. The `kernel_delta.txt` for
node0 contains 236 lines (224 aux info + 12 error chain).

### Registers Dumped

The UDMA driver printed the following register categories (all prefixed
`ubase 0000a: UDMA:`):

| Register | Value | Notes |
|----------|-------|-------|
| `MATT START:kernel_mode=0` | — | Host memory segment registration |
| `TP_RCP_INNER_ALM` | **`0x00002006`** | **Non-zero** — TP RCP inner alarm (12 occurrences) |
| `RXDMA_WR_PAYL_AXI_ERR` | `0x00000000` | No RX DMA payload AXI errors |
| `RXDMA_HEAD_SPLIT_ERR_FLAG0-3` | `0x00000000` | No head split errors |
| `TWP_AE_DFX` | `0x00000000` | No TWP AE diagnostic |
| `PA_OUT_PKT_ERR_CNT` | `0x00000000` | No PA output packet errors |
| `TP_DAM_AXI_ALARM` | `0x00000000` | No TP DAM AXI alarm |
| `TP_DAM_VFT_BT_ALARM` | `0x00000000` | No TP DAM VFT BT alarm |
| `TP_EUM_AXI_ALARM` | `0x00000000` | No TP EUM AXI alarm |
| `TP_EUM_VFT_BT_ALARM` | `0x00000000` | No TP EUM VFT BT alarm |
| `TP_TPMM_AXI_ALARM` | `0x00000000` | No TP TPMM AXI alarm |
| `TP_TPMM_VFT_BT_ALARM` | `0x00000000` | No TP TPMM VFT BT alarm |
| `TP_TPGCM_AXI_ALARM` | `0x00000000` | No TP TPGCM AXI alarm |
| `TP_TPGCM_VFT_BT_ALARM` | `0x00000000` | No TP TPGCM VFT BT alarm |
| `DEVICE_RAS_STATUS_2` | `0x00000000` | No device RAS status |
| `TWP_ALM` | `0x00000000` | No TWP alarm |

**Key finding:** `TP_RCP_INNER_ALM 0x00002006` is the only non-zero register,
appearing consistently across all 12 aux info dump cycles. This indicates a
TP (Transport Protocol) RCP inner alarm with bits set. All other error/alarm
registers are clean.

### 204 (without `dump_aux_info`)

204's kernel log shows only 20 lines — the standard error chain without any
device register dumps, as expected since `dump_aux_info` was not enabled there.

## Error Chain (both nodes, within run window)

### 202 (uptime 62431.56 – 62463.01)

```
[62431.560] ubcore_register_seg: cfg->iova = 0xaaaaf9dd4000, cfg->len = 8192, kernel_mode=0
[62431.560] UDMA: MATT START:kernel_mode=0
[62431.587–62435.961] UDMA device register dumps (×12 cycles, TP_RCP_INNER_ALM=0x00002006)
[62431.587–62435.967] ubmad_send_work_handler: Tx status error, status 4 (×12)
[62462.984] ubcore_session_timeout: Session 7 timeout (~31.4s after first MAD error)
[62462.992] ubcore_exchange_tp_info: Failed to send create req message
[62463.003] ubcore_bind_jetty_reuse_compat: Failed to exchange tp info
[62463.015] uburma_cmd_bind_jetty_ex: bind jetty failed
```

### 204 (uptime 62588.91 – 62619.10)

```
[62588.912] ubcore_register_seg: cfg->iova = 0xaaaac9e1a000, cfg->len = 8192, kernel_mode=0
[62588.912] UDMA: MATT START:kernel_mode=0
[62588.938–62593.214] ubmad_send_work_handler: Tx status error, status 4 (×12)
[62619.070] ubcore_session_timeout: Session 7 timeout (~30.2s after first MAD error)
[62619.079] ubcore_exchange_tp_info: Failed to send create req message
[62619.090] ubcore_bind_jetty_reuse_compat: Failed to exchange tp info
[62619.102] uburma_cmd_bind_jetty_ex: bind jetty failed
```

## Conclusion

Per the doc's decision table:
> `status 4` 同时出现新的设备辅助信息 → 对照 202 的 MAD 发送完成错误，查关联的发送队列、CQE 和 `send_seg` 映射

This is exactly what occurred. The `status 4` (`UBCORE_CR_LOC_ACCESS_ERR`)
MAD send errors appeared **with** new device auxiliary information on 202.

**Key diagnostic finding for UB driver maintainer:**
- `TP_RCP_INNER_ALM 0x00002006` is the only non-zero UDMA register, indicating
  a TP (Transport Protocol) RCP inner alarm
- All other error/alarm registers are `0x00000000` (clean)
- The aux info dumps occur in 12 cycles, matching the 12 `ubmad Tx status 4`
  errors
- The alarm appears during host-memory segment registration (`kernel_mode=0`),
  before any data path activity

The UB driver maintainer should correlate:
1. The `TP_RCP_INNER_ALM 0x00002006` alarm with the MAD send completion error
2. The associated send queue, CQE, and `send_seg` mapping at the time of failure
3. The `user_ctx` values (`0xffff801140402000` on 202, `0xffff800140001000` on 204)

The `dump_aux_info` parameter was successfully restored to `N` on 202 after
the test.

## Evidence Files

```
normal_duplex_write_host_rc_aux_01/
├── node0/                        # 202 (server, rank 0, dump_aux_info=Y)
│   ├── status.txt                # perftest_rc=255, snapshot_rc=0
│   ├── command.txt
│   ├── run_window.txt            # uptime 62401.69–62462.98
│   ├── bench.log                 # "Failed to bind jetty: 0!"
│   ├── binaries.sha256
│   ├── ldd.txt
│   ├── dmesg_ub_errors.txt       # 234 lines (aux info + error chain)
│   └── connection/
│       ├── kernel_delta.txt      # 236 lines (full aux info + error chain)
│       ├── connection_diagnosis.json  # URMA_BIND_FAILED
│       └── ... (before/after snapshots, journal, dmesg)
├── node1/                        # 204 (client, rank 1, dump_aux_info=N)
│   ├── status.txt                # perftest_rc=255, snapshot_rc=0
│   ├── command.txt
│   ├── run_window.txt            # uptime 62586.35–62616.58
│   ├── bench.log                 # "Failed to bind jetty: 0!"
│   ├── binaries.sha256
│   ├── ldd.txt
│   ├── dmesg_ub_errors.txt       # 20 lines (error chain only, no aux info)
│   └── connection/
│       ├── kernel_delta.txt      # 20 lines (error chain only)
│       └── ...
└── status_report.md              # this file
```
