# 双向 GPU WRITE 与 FADD 隔离对照

7168 宽度下，减半 202→204 流量让 Normal BF16 Dispatch 的 URMA−RDMA 差距缩小 533 μs。3584 宽度下观测到缩小 139 μs，该组稳定性未达门槛。此次直接比较两后端的双向 GPU WRITE，并在相同 WRITE 批量上加入 FADD，检验两种载荷大小的差距在哪种条件下出现。 [上轮原始结果](results/normal_payload_width_01/summary/payload_interaction.csv)

**运行状态。** 首轮保留了 202 的三轮 URMA 原始数据。报告记载两端 URMA 都通过，RDMA 停在指纹握手，随后已修复 verbs worker 的共享指纹落盘顺序。GPU 恢复枚举后，正式微测和 128-token 短验证均停在 `urma_bind_jetty`，没有新增可用性能样本。 [首轮报告](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/status_report.md) · [最新短验证](results/normal_duplex_write_02/urma_smoke/console/node0/connection/connection_diagnosis.json)

| 点位 | 每端发送的 WRITE | 每端 FADD | 每端等待的完成记录 |
| --- | --- | ---: | ---: |
| 大 WRITE | 32 × 459264 B | 0 | 32 |
| 大 WRITE + FADD | 32 × 459264 B | 32 | 64 |
| 小 WRITE | 32 × 229888 B | 0 | 32 |
| 小 WRITE + FADD | 32 × 229888 B | 32 | 64 |

两个消息大小来自缓存路由 BF16 Dispatch 的完整 chunk32。每 token 加 8 B 源元数据后按 16 B 对齐，分别为 14352 B 和 7184 B。微测固定四个 worker、每 worker 八条数据 lane，每 lane 一条 WRITE 和可选一条 FADD。两端同时发送，源和目标都是 GPU 显存，地址低 12 位固定为零。verbs 用严格 DMA-BUF，URMA 用实际 GPU segment 并核对导入 MVA 的地址与长度。

URMA WRITE 保持 RELAX，FADD 保持 STRONG。202 的 FADD fence 开，204 的 FADD fence 关。微测只有这一类通知 FADD，使用该开关复现 Normal 的 204 tail-off 对它的作用。两后端保留全部 CQE。TCP 同步、显存 payload 和远端计数验证都在计时之外。每轮固定 20 预热、50 采样，每点汇总后 49 条，保留首条原始记录。复用已验证的微测 native 入口，不开启 GPU 观察器，也不运行完整 Normal。

## 当前阻断与所需证据

短验证的 202 日志显示显存注册成功，随后 UB 管理消息（MAD）的发送完成返回 `status 4`，TP 创建请求约 30 秒后超时。202 加载的扩展 SHA 和已记录的运行库哈希与首轮成功微测一致。当前已加载的 `udma`、`ubcore`、`uburma` `srcversion` 均与源码归档中的模块记录一致。按归档 ubcore 枚举，`status 4` 对应本端访问错误 `UBCORE_CR_LOC_ACCESS_ERR`。维护者可优先查 202 的 MAD 发送缓冲区与内核映射，现有日志未给出具体失败地址或映射项。 [内核日志增量](results/normal_duplex_write_02/urma_smoke/console/node0/connection/kernel_delta.txt) · [归档状态枚举](results/urma_kernel_sources_01/node0/sources/kernel/include/ub/urma/ubcore_opcode.h#L82)

首轮成功的三轮微测，202 上传的描述符中，每轮 4 个 Proxy 的 36 个本端 jetty 和 36 个对端 jetty 都分别使用下列两个完整 EID。短验证前后，202 设备的 `eid0` 仍等于历史本端 EID，`df04:0b00` 是 `eid1`。提交说明中的 `df01:4b00` 也出现在 202 开机时的 `sentry` 客户端配置列表里。当前上传缺少 204 的原始快照及失败运行的 RC 描述符，UM/RM 条目无法对应到本次失败的 RC 连接。现有证据不足以认定 EID 不匹配或 HCA 改名是根因。 [成功描述符](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/micro/descriptors.json) · [202 失败前设备快照](results/normal_duplex_write_02/urma_smoke/console/node0/connection/connection_before.json#L48) · [旧的启动日志](results/normal_duplex_write_02/urma_smoke/console/node0/connection/journal_after.txt#L1685)

| 历史成功连接 | UDMA 设备 | 实际 jetty EID |
| --- | --- | --- |
| 202 | `udmac1d1e2` | `0000:0000:0041:0200:0010:0000:df04:0200` |
| 204 | `udmac0d1e2` | `0000:0000:0001:0200:0010:0000:df00:0200` |

优先补交已有的 `test/reference_events/results/normal_duplex_write_02/urma_smoke/console/node1/` 和 `node1/normal/bench.log`，无需再跑 benchmark。若 204 的现有快照拿不到，在 204 执行一次 SDK EID 查询。它使用微测的 SDK，不需要 GPU 或两端同时启动，输出的 `selected_first_eid` 可和表中历史 EID 比较。

```bash
DIAG_HOME=${URMA_DIAG_HOME:-/home/h00918771}
PY=${URMA_DIAG_PYTHON:-$DIAG_HOME/metax_dev/venv-maca-py312/bin/python}
BUILD=$DIAG_HOME/metax_dev/writes_first_batch_build/urma_v1
INCLUDE=${URMA_DIAG_INCLUDE_DIR:-$DIAG_HOME/metax_dev/urma_sdk_private_include}
LIB=${URMA_DIAG_LIBRARY_DIR:-$DIAG_HOME/metax_dev/urma_after_kernel_20261029/diag/umdk_private_618957c3/lib}
"$PY" test/reference_events/eid_inventory.py \
  --device udmac0d1e2 --include-dir "$INCLUDE" --lib-dir "$LIB" \
  --build-manifest "$BUILD/manifest.json" \
  --output "$PWD/test/reference_events/results/normal_duplex_write_02/eid_query/node1"
```

使用自定义构建时填写实际的 `BUILD`。只需提供该 `eid_query/node1/` 下的 `eid_inventory.json`、`query.log`、`compile.log`。若首项变了，由维护者核对该 EID 所属 UB 物理端口和远端配置。若首项与历史一致，继续查 202 的 MAD 发送完成错误及 204 是否收到 TP 创建请求。系统配置恢复后再执行下方短验证。

## 环境恢复后的短验证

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
  --part smoke --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE"
```

若仍失败，停止正式微测，提供两端 `test/reference_events/results/normal_duplex_write_03/urma_smoke/`，其中 `console/node*/connection/` 保存前后 EID、UB 设备状态和内核日志变化。短验证通过时两端均会打印 `SAME_KERNEL_WRITE_SMOKE_PASSED`。

## 两端执行正式微测

短验证通过后，在同一个双机窗口、同一 boot 内采集六轮。先执行预检，两端均打印 `SAME_KERNEL_WRITE_CHECK_PASSED` 后再执行第二条命令。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action check \
  --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE" --hca rocep161s0f0 --gid-index 3
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE" --hca rocep161s0f0 --gid-index 3
```

先 URMA 再 RDMA，各独立三轮，每轮四个点并轮换顺序。端口为 `34500–34511`，两端出现 `SAME_KERNEL_WRITE_RUN_PASSED` 表示完成。若使用自定义构建目录，短验证和正式微测均传入对应的 `--urma-build`，正式微测传入对应的 `--verbs-build`。如需分开跑，可加 `--part urma` 或 `--part rdma`，同一任务下两端须保持 boot 和 CPU 放置一致。若正式微测在 `session.connect()` 失败，保留当轮 `micro/descriptors.json`、`bench.log` 和 `kernel_before.txt`、`kernel_after.txt`。

## 提供日志与判定

提供两端 `test/reference_events/results/normal_duplex_write_03/`，包含六轮和预检。保留每轮两端的 `micro_samples.jsonl`、`micro_summary.jsonl`、`status.json`、`plan.json`、`affinity_pair.json`、路径和显存布局记录、`bench.log`、`console` 及模块和主机身份。分析端可以复算：

```bash
python3 tools/reference_events/summarize_duplex_write.py \
  --root test/reference_events/results/normal_duplex_write_03 \
  --output test/reference_events/results/normal_duplex_write_03/summary
```

主指标为每次两端本地「开始提交工作 → 取得本轮全部 CQE」耗时的较大值，再按轮取 P50。另报告两端各自 P50/P95 和发送吞吐。每点三轮 P50 的最大跨度须在其中位数的 5% 内。重点看大尺寸的纯 WRITE 差距，以及加入 FADD 后额外拉开的差距。三轮方向一致且效应大于轮间波动时，才据此选后续观察点。

| 结果 | 下一步 |
| --- | --- |
| 纯 WRITE 已复现稳定的大包劣势 | 细分 GPU DMA 方向、链路与 WRITE 完成，优先排查纯数据路径 |
| 纯 WRITE 相近，加 FADD 后差距才稳定扩大 | 优先查同 lane WRITE/FADD 排序和 FADD 完成推进 |
| 两组都有差距 | 分别保留纯 WRITE 差距和加入 FADD 的额外差距 |
| 两组都未复现，或轮间波动过大 | 保留测量边界，检查 Normal 中独有的持续供给、接收 GPU 消费和 head 反馈 |

本轮覆盖 CPU 提交到完成队列的链路。加入 FADD 的增量包含 FADD 提交、执行、顺序约束及额外完成记录，两后端仍用各自的本地提交方式。完整 Dispatch 中各阶段的绝对贡献仍需回到其真实流水线验证。
