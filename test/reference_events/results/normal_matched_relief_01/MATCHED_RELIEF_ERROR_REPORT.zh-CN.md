# MATCHED_RELIEF 测试错误报告

## 测试信息

- **测试名称**: MATCHED_RELIEF (区分 204 本地处理负担与跨机负载)
- **文档**: `test/reference_events/MATCHED_RELIEF.zh-CN.md`
- **提交版本**: `e07e8964` (test(normal): contrast matched local and remote relief at rank 204)
- **测试日期**: 2026-11-30
- **节点**: 141.61.17.202 (RANK=0) + 141.61.17.204 (RANK=1)
- **内核**: `6.6.0-gdr_f00955680_diag`
- **构建**: 复用 `verbs_same_kernel_build/current_v1` + `writes_first_batch_build/urma_v1`

## 执行结果

| 阶段 | 202 (rank0) | 204 (rank1) | 状态 |
| --- | --- | --- | --- |
| check (预检) | SAME_KERNEL_RELIEF_CHECK_PASSED | SAME_KERNEL_RELIEF_CHECK_PASSED | ✅ 通过 |
| rdma_pre | VERBS_BASELINE_ALL_PASSED (11/11) | VERBS_BASELINE_ALL_PASSED | ✅ 通过 |
| rdma_half | VERBS_BASELINE_ALL_PASSED (11/11) | VERBS_BASELINE_ALL_PASSED | ✅ 通过 |
| rdma_local | VERBS_BASELINE_ALL_PASSED (11/11) | VERBS_BASELINE_ALL_PASSED | ✅ 通过 |
| rdma_post | VERBS_BASELINE_ALL_PASSED (11/11) | VERBS_BASELINE_ALL_PASSED | ✅ 通过 |
| **urma_pre** | **rc=1 fatal_benchmark_error** | **rc=1 (NCCL watchdog)** | ❌ **失败** |
| urma_half/local/post | 未执行 (PAIR_STOP) | 未执行 (PAIR_STOP) | ⛔ |

RDMA 全部 4 轮通过 ✅，但 URMA 首轮 (urma_pre) 硬件错误导致停止。

## 错误详情

### 第一次 urma_pre 尝试 (run2)

**错误**: `URMA_COMPLETION_ERROR rank=0 proxy=2/3 status=2 token=65537 wr_id=2 write=1 atomic=0`

```
case_failure.json:
{
  "reason": "fatal_benchmark_error",
  "first_error": "[URMA_COMPLETION_ERROR] rank=0 proxy=2 status=2 token=65537 wr_id=2 write=1 atomic=0"
}
```

202 bench.log:
```
UcclProxy thread 3 failed with exception: URMA completion returned non-zero status
[URMA_COMPLETION_ERROR] rank=0 proxy=3 status=2 token=65536 wr_id=2 write=1 atomic=0
[URMA_COMPLETION_ERROR] rank=0 proxy=3 status=2 token=65539 wr_id=3 write=1 atomic=0
[URMA_COMPLETION_ERROR] rank=0 proxy=3 status=2 token=65542 wr_id=4 write=0 atomic=1
[URMA_COMPLETION_ERROR] rank=0 proxy=3 status=2 token=65545 wr_id=5 write=1 atomic=0
```

### 第二次 urma_pre 尝试 (run3, 清理后重跑)

**错误**: `urma_bind_jetty failed: rc=4096 (Unknown error 4096)` → SIGABRT

202 bench.log:
```
[Proxy] UCCL_EP_TRANSPORT=urma initialized for rank 0 thread 3
[NORMAL_FIFO_RETIRE] policy=ordered limit=8
[Proxy] UCCL_EP_TRANSPORT=urma initialized for rank 0 thread 1
[NORMAL_FIFO_RETIRE] policy=ordered limit=8
UcclProxy thread 2 failed with exception: urma_bind_jetty failed: rc=4096 (Unknown error 4096)
terminate called after throwing an instance of 'std::runtime_error'
```

204 端因 202 SIGABRT 导致 NCCL collective 超时:
```
[rank1]: failure detected by watchdog at work sequence id: 6 PG status: last enqueued work: 6, last completed work: 5
```

### dmesg (202)

```
URMA|uburma|...|uburma_free_tjetty:[1217]|unbind_jetty hasn't been done and it has been handled, why: 1.
```
(重复 10+ 次 — 进程崩溃后残留的 jetty 绑定未清理)

### urma_admin show dev udmac1d1e2 jetty

```
**********RES_JETTY**********
Failed to recv netlink msg, ret:-28
```

## 根因分析

1. **首次失败的触发点**: 第一次 run 时，202 的 `/dev/mxcd` 和 `/dev/dri/renderD128` 权限为 660（h00918771 不在 video 组），导致 rdma_pre CUDA 驱动初始化失败 (`CUDA driver initialization failed`)。进程崩溃后 URMA 设备上的 jetty 绑定未正常解绑。

2. **URMA 设备状态不一致**: 崩溃进程残留的 jetty 绑定导致 dmesg 报 `unbind_jetty hasn't been done`。后续 URMA 运行遇到两种错误:
   - `URMA_COMPLETION_ERROR status=2` (completion 返回非零状态)
   - `urma_bind_jetty failed: rc=4096` (无法绑定新 jetty，因为旧 jetty 残留)

3. **无法通过 urma_admin 恢复**: `urma_admin show dev udmac1d1e2 jetty` 报 `Failed to recv netlink msg, ret:-28` — URMA netlink 通信也异常。

4. **这不是测试代码 bug** — RDMA 4 轮全部通过（包括新增的 rdma_local 本地减负轮次），证明 `profile_support.py` 的 `half_local_204` 掩码逻辑正确。URMA 失败是设备/驱动层状态问题。

## 建议

1. **重启机器** 以恢复 URMA 设备状态（但需用户确认 — 遵守不重启约定）
2. **或在 GPU 空闲、URMA 设备干净的状态下重跑** — 确保首次运行不会因 /dev 权限问题崩溃（每次运行前确认 `/dev/mxcd` 和 `/dev/dri/renderD128` 权限为 666）

## RDMA 部分结果（有效）

RDMA 4 轮全部通过，证明 `half_local_204` 掩码逻辑正确:
- rdma_pre ✅ (全量基线)
- rdma_half ✅ (减远端，rank 0 掩码，remote 4076→2046)
- rdma_local ✅ (减本地，rank 1 掩码，local 4086→~2051)
- rdma_post ✅ (全量对照)

## 复现步骤

```bash
bash test/reference_events/run_same_kernel_gap.sh --study relief --action check --node-rank "$RANK"
bash test/reference_events/run_same_kernel_gap.sh --study relief --action run --node-rank "$RANK"
# RDMA 4 轮通过，urma_pre 在 urma_bind_jetty 或 URMA_COMPLETION_ERROR 处失败
```

## 环境快照

- 202: uptime 1天23小时（未重启），GPU 空闲，/dev 权限 666（已修复），URMA 设备 udmac1d1e2 存在但状态不一致
- 204: GPU 空闲，URMA 设备 udmac0d1e2 存在
- 两节点 setpci 桥 0060，builds 完好
- GitHub 访问通过代理 `http://141.5.4.169:3128`（SSH 直连超时）
