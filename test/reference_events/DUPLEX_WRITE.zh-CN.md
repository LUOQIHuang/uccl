# 双向 GPU WRITE 与 FADD 隔离对照

7168 宽度下，减半 202→204 流量让 Normal BF16 Dispatch 的 URMA−RDMA 差距缩小 533 μs。3584 宽度下观测到缩小 139 μs，该组稳定性未达门槛。此次直接比较两后端的双向 GPU WRITE，并在相同 WRITE 批量上加入 FADD，检验两种载荷大小的差距在哪种条件下出现。 [上轮原始结果](results/normal_payload_width_01/summary/payload_interaction.csv)

**运行状态。** 首轮保留了 202 的三轮 URMA 原始数据。报告记载两端 URMA 都通过，RDMA 停在指纹握手，随后已修复 verbs worker 的共享指纹落盘顺序。最新上传显示 204 的 GPU 已重新枚举，但 URMA 在 `urma_bind_jetty` 阶段失败，本次未生成性能样本。 [首轮报告](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/status_report.md) · [最新故障报告](results/normal_duplex_write_01/urma_bind_jetty_error_log.md)

| 点位 | 每端发送的 WRITE | 每端 FADD | 每端等待的完成记录 |
| --- | --- | ---: | ---: |
| 大 WRITE | 32 × 459264 B | 0 | 32 |
| 大 WRITE + FADD | 32 × 459264 B | 32 | 64 |
| 小 WRITE | 32 × 229888 B | 0 | 32 |
| 小 WRITE + FADD | 32 × 229888 B | 32 | 64 |

两个消息大小来自缓存路由 BF16 Dispatch 的完整 chunk32。每 token 加 8 B 源元数据后按 16 B 对齐，分别为 14352 B 和 7184 B。微测固定四个 worker、每 worker 八条数据 lane，每 lane 一条 WRITE 和可选一条 FADD。两端同时发送，源和目标都是 GPU 显存，地址低 12 位固定为零。verbs 用严格 DMA-BUF，URMA 用实际 GPU segment 并核对导入 MVA 的地址与长度。

URMA WRITE 保持 RELAX，FADD 保持 STRONG。202 的 FADD fence 开，204 的 FADD fence 关。微测只有这一类通知 FADD，使用该开关复现 Normal 的 204 tail-off 对它的作用。两后端保留全部 CQE。TCP 同步、显存 payload 和远端计数验证都在计时之外。每轮固定 20 预热、50 采样，每点汇总后 49 条，保留首条原始记录。复用已验证的微测 native 入口，不开启 GPU 观察器，也不运行完整 Normal。

## TP 建连失败后的短验证

202 的日志显示显存注册和 TCP 描述符交换完成后，UB 内核管理消息发送报错，等待 TP 创建响应超时。URMA 使用下表中的 UDMA 设备，两端同名的 `rocep161s0f0` 是 verbs 路径用的 HCA。RoCE ping 和预检可通过，同时 URMA TP 建连仍可能失败。

机器维护者确认 UB/UDMA 端口与 EID 后，两端拉取本文档所在版本，使用同一个新任务名。沿用 `6.6.0-gdr_f00955680_diag`、MACA 和已验证的模块构建。先用 `mx-smi` 和 `ip -br addr` 核对本机参数，再设置变量。

| 节点 | `RANK` | `IFACE` | `URMA_DIAG_GPU_PCI` | 脚本选用的 UDMA 设备 |
| --- | ---: | --- | --- | --- |
| 202 | 0 | `enp33s0` | `0000:26:00.0` | `udmac1d1e2` |
| 204 | 1 | `enp34s0f5u1u4` | `0000:21:00.0` | `udmac0d1e2` |

202 执行 `RANK=0; IFACE=enp33s0; export URMA_DIAG_GPU_PCI=0000:26:00.0`。
204 执行 `RANK=1; IFACE=enp34s0f5u1u4; export URMA_DIAG_GPU_PCI=0000:21:00.0`。

两端从仓库根目录运行一次 128-token URMA Normal 短验证，复用现有构建。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --part smoke --job normal_duplex_write_02 --node-rank "$RANK" --ifname "$IFACE"
```

若仍失败，停止正式微测，提供两端 `test/reference_events/results/normal_duplex_write_02/urma_smoke/`，其中 `console/node*/connection/` 保存前后 EID、UB 设备状态和内核日志变化。短验证通过时两端均会打印 `SAME_KERNEL_WRITE_SMOKE_PASSED`。旧任务 `_01` 留作历史参考。

## 两端执行正式微测

短验证通过后，在同一个双机窗口、同一 boot 内采集六轮。先执行预检，两端均打印 `SAME_KERNEL_WRITE_CHECK_PASSED` 后再执行第二条命令。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action check \
  --job normal_duplex_write_02 --node-rank "$RANK" --ifname "$IFACE" --hca rocep161s0f0 --gid-index 3
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --job normal_duplex_write_02 --node-rank "$RANK" --ifname "$IFACE" --hca rocep161s0f0 --gid-index 3
```

先 URMA 再 RDMA，各独立三轮，每轮四个点并轮换顺序。端口为 `34500–34511`，两端出现 `SAME_KERNEL_WRITE_RUN_PASSED` 表示完成。若使用自定义构建目录，短验证和正式微测均传入对应的 `--urma-build`，正式微测传入对应的 `--verbs-build`。如需分开跑，可加 `--part urma` 或 `--part rdma`，同一任务下两端须保持 boot 和 CPU 放置一致。若正式微测在 `session.connect()` 失败，保留当轮 `micro/descriptors.json`、`bench.log` 和 `kernel_before.txt`、`kernel_after.txt`。

## 提供日志与判定

提供两端 `test/reference_events/results/normal_duplex_write_02/`，包含六轮和预检。保留每轮两端的 `micro_samples.jsonl`、`micro_summary.jsonl`、`status.json`、`plan.json`、`affinity_pair.json`、路径和显存布局记录、`bench.log`、`console` 及模块和主机身份。分析端可以复算：

```bash
python3 tools/reference_events/summarize_duplex_write.py \
  --root test/reference_events/results/normal_duplex_write_02 \
  --output test/reference_events/results/normal_duplex_write_02/summary
```

主指标为每次两端本地「开始提交工作 → 取得本轮全部 CQE」耗时的较大值，再按轮取 P50。另报告两端各自 P50/P95 和发送吞吐。每点三轮 P50 的最大跨度须在其中位数的 5% 内。重点看大尺寸的纯 WRITE 差距，以及加入 FADD 后额外拉开的差距。三轮方向一致且效应大于轮间波动时，才据此选后续观察点。

| 结果 | 下一步 |
| --- | --- |
| 纯 WRITE 已复现稳定的大包劣势 | 细分 GPU DMA 方向、链路与 WRITE 完成，优先排查纯数据路径 |
| 纯 WRITE 相近，加 FADD 后差距才稳定扩大 | 优先查同 lane WRITE/FADD 排序和 FADD 完成推进 |
| 两组都有差距 | 分别保留纯 WRITE 差距和加入 FADD 的额外差距 |
| 两组都未复现，或轮间波动过大 | 保留测量边界，检查 Normal 中独有的持续供给、接收 GPU 消费和 head 反馈 |

本轮覆盖 CPU 提交到完成队列的链路。加入 FADD 的增量包含 FADD 提交、执行、顺序约束及额外完成记录，两后端仍用各自的本地提交方式。完整 Dispatch 中各阶段的绝对贡献仍需回到其真实流水线验证。
