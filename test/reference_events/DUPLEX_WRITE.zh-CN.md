# 双向 GPU WRITE 与 FADD 隔离对照

7168 宽度下，减半 202→204 流量让 Normal BF16 Dispatch 的 URMA−RDMA 差距缩小 533 μs。3584 宽度下观测到缩小 139 μs，该组稳定性未达门槛。此次直接比较两后端的双向 GPU WRITE，并在相同 WRITE 批量上加入 FADD，检验两种载荷大小的差距在哪种条件下出现。 [上轮原始结果](results/normal_payload_width_01/summary/payload_interaction.csv)

**首轮运行状态。** `normal_duplex_write_01` 已上传 202 的三轮 URMA 原始数据。报告记载两端 URMA 都已通过，RDMA 停在两端指纹握手，尚未提交 WRITE。verbs worker 的请求文件已修复，先写入用于对端校验的共享指纹，再落盘。本轮环境重启后，204 的 GPU 未被 PCIe 枚举，待设备恢复后使用下方新任务名。 [首轮报告](results/normal_duplex_write_01/status_report.md)

| 点位 | 每端发送的 WRITE | 每端 FADD | 每端等待的完成记录 |
| --- | --- | ---: | ---: |
| 大 WRITE | 32 × 459264 B | 0 | 32 |
| 大 WRITE + FADD | 32 × 459264 B | 32 | 64 |
| 小 WRITE | 32 × 229888 B | 0 | 32 |
| 小 WRITE + FADD | 32 × 229888 B | 32 | 64 |

两个消息大小来自缓存路由 BF16 Dispatch 的完整 chunk32。每 token 加 8 B 源元数据后按 16 B 对齐，分别为 14352 B 和 7184 B。微测固定四个 worker、每 worker 八条数据 lane，每 lane 一条 WRITE 和可选一条 FADD。两端同时发送，源和目标都是 GPU 显存，地址低 12 位固定为零。verbs 用严格 DMA-BUF，URMA 用实际 GPU segment 并核对导入 MVA 的地址与长度。

URMA WRITE 保持 RELAX，FADD 保持 STRONG。202 的 FADD fence 开，204 的 FADD fence 关。微测只有这一类通知 FADD，使用该开关复现 Normal 的 204 tail-off 对它的作用。两后端保留全部 CQE。TCP 同步、显存 payload 和远端计数验证都在计时之外。每轮固定 20 预热、50 采样，每点汇总后 49 条，保留首条原始记录。复用已验证的微测 native 入口，不开启 GPU 观察器，也不运行完整 Normal。

## 两端执行

沿用上轮通过的 `6.6.0-gdr_f00955680_diag`、MACA、设备、接口和构建目录。上轮运行日志已记录两个模块具备通知微测能力，本次无需重编译。202 设 `RANK=0`，204 设 `RANK=1`。两端拉取本文档所在的版本，在仓库根目录做预检：

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action check --node-rank "$RANK"
```

两端出现 `SAME_KERNEL_WRITE_CHECK_PASSED` 后，在同一个空闲双机窗口执行：

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action run --node-rank "$RANK"
```

先 URMA 再 RDMA，各独立三轮，每轮四个点并轮换顺序。默认任务 `normal_duplex_write_01`，端口 `34500–34511`。两端出现 `SAME_KERNEL_WRITE_RUN_PASSED` 表示已完成。若上轮用了自定义 `--ifname`、`--hca`、`--gid-index`、`--verbs-build`、`--urma-build` 或 `URMA_DIAG_GPU_PCI`，本轮沿用。如只能分开跑，可在两条命令加 `--part urma` 或 `--part rdma`，同一任务下两端都须保持同一 boot 和 CPU 放置才能合并。遇失败保留现有目录，以首个失败点定位。

### 设备恢复后续跑

由机器维护者恢复 204 GPU 后，确认 `lspci -s 21:00.0` 能列出 GPU，`mx-smi` 显示 C500 Available，两端内核与上轮一致。保留 `_01`。两端已经重启，正式跨后端对照用同一新 boot 内重新完成的六轮：

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action check \
  --job normal_duplex_write_02 --node-rank "$RANK"
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --job normal_duplex_write_02 --node-rank "$RANK"
```

后续提供两端 `normal_duplex_write_02/`，使用下文汇总命令时把两处任务名同时改为 `_02`。

## 提供日志与判定

提供两端 `test/reference_events/results/normal_duplex_write_01/`，包含六轮和预检。保留每轮两端的 `micro_samples.jsonl`、`micro_summary.jsonl`、`status.json`、`plan.json`、`affinity_pair.json`、路径和显存布局记录、`bench.log`、`console` 及模块和主机身份。分析端可以复算：

```bash
python3 tools/reference_events/summarize_duplex_write.py \
  --root test/reference_events/results/normal_duplex_write_01 \
  --output test/reference_events/results/normal_duplex_write_01/summary
```

主指标为每次两端本地「开始提交工作 → 取得本轮全部 CQE」耗时的较大值，再按轮取 P50。另报告两端各自 P50/P95 和发送吞吐。每点三轮 P50 的最大跨度须在其中位数的 5% 内。重点看大尺寸的纯 WRITE 差距，以及加入 FADD 后额外拉开的差距。三轮方向一致且效应大于轮间波动时，才据此选后续观察点。

| 结果 | 下一步 |
| --- | --- |
| 纯 WRITE 已复现稳定的大包劣势 | 细分 GPU DMA 方向、链路与 WRITE 完成，优先排查纯数据路径 |
| 纯 WRITE 相近，加 FADD 后差距才稳定扩大 | 优先查同 lane WRITE/FADD 排序和 FADD 完成推进 |
| 两组都有差距 | 分别保留纯 WRITE 差距和加入 FADD 的额外差距 |
| 两组都未复现，或轮间波动过大 | 保留测量边界，检查 Normal 中独有的持续供给、接收 GPU 消费和 head 反馈 |

本轮覆盖 CPU 提交到完成队列的链路。加入 FADD 的增量包含 FADD 提交、执行、顺序约束及额外完成记录，两后端仍用各自的本地提交方式。完整 Dispatch 中各阶段的绝对贡献仍需回到其真实流水线验证。
