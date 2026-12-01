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

补齐 204 数据后，确认两端都复现了相同的故障链。两端的 GPU 显存注册完成，随后各有 48 条 UB 管理消息（MAD）发送 `status 4` 的日志和 4 条 TP 会话超时，间隔约 30 秒。两端的 `udma`、`ubcore`、`uburma` `srcversion` 均与源码归档中的模块记录一致。按归档 ubcore 枚举，`status 4` 对应本端访问错误 `UBCORE_CR_LOC_ACCESS_ERR`。在 MAD 发送代码中，这里的 `user_ctx` 用来回收内核 `send_seg` 的 SGE 槽位，日志未给出硬件实际报错的映射项。 [202 内核日志](results/normal_duplex_write_02/urma_smoke/console/node0/connection/kernel_delta.txt) · [204 内核日志](results/normal_duplex_write_02/urma_smoke/console/node1/connection/kernel_delta.txt) · [状态枚举](results/urma_kernel_sources_01/node0/sources/kernel/include/ub/urma/ubcore_opcode.h#L82)

成功微测描述符与这次两端设备的 `eid0` 一致。204 使用同版 SDK 查询得到的首项也是 index 0，值为历史 EID。首选 EID 在重启后变更的说法缺少证据。现有日志能确认 MAD 发送先报错，但还未记录失败时内核实际使用的管理面路由和发送缓冲区映射。 [成功描述符](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/micro/descriptors.json) · [202 设备快照](results/normal_duplex_write_02/urma_smoke/console/node0/connection/connection_before.json#L48) · [204 SDK 查询](results/normal_duplex_write_02/eid_query/node1/eid_inventory.json#L116)

| 历史成功连接 | UDMA 设备 | 实际 jetty EID |
| --- | --- | --- |
| 202 | `udmac1d1e2` | `0000:0000:0041:0200:0010:0000:df04:0200` |
| 204 | `udmac0d1e2` | `0000:0000:0001:0200:0010:0000:df00:0200` |

### 主机内存 RC 首轮结果复核

首轮主机对照 `normal_duplex_write_host_rc_01` 没有完成 TCP 握手。202 运行 120 秒后返回 124，204 在其退出约 16 秒后才开始采集运行前快照，随后报 TCP `Failed to connect`。归档 perftest 在 TCP 握手后才初始化 URMA 测试资源。两端这次的 `kernel_delta.txt` 都为空。补采的全量 UB 日志里，最后的 bind 错误发生于开机后 3622.05 秒（202）和 3779.12 秒（204），与此前 UCCL 短验证的增量逐条对应。本次对照开始时两端已经分别开机 12678 秒和 12969 秒。首轮结果只能说明未建立 TCP，尚不能用它确认主机内存 RC 复现了 UCCL 的 bind 错误。 [202 状态](results/normal_duplex_write_host_rc_01/node0/status.txt) · [204 应用日志](results/normal_duplex_write_host_rc_01/node1/bench.log) · [perftest 调用顺序](../metax_dev/urma_after_kernel_20261029/diag/vendor_atomic_hold_4ba20e8d/src/urma_perftest.c#L197)

### 用主机内存验证同一条 RC 建连路径

用已有的 `urma_perftest`，在同一内核和私有 UMDK 下固定上述设备、EID index 0、RC/RTP、单 jetty、64 B、16 次。它会先走 `urma_bind_jetty`，建连成功才发出主机内存 WRITE。这样可以判断相同故障是否脱离 UCCL 和 GPU 仍出现。无需重新编译扩展或占用 GPU。 [归档 perftest 绑定代码](../metax_dev/urma_after_kernel_20261029/diag/vendor_atomic_hold_4ba20e8d/src/perftest_resources.c#L1629)

两端拉取本次更新，在仓库根目录操作。复用上次可正常装载私有库的归档 `urma_perftest`。上次两端的路径是 `/tmp/urma_perftest_custom`。若临时文件已被清理，原始二进制路径见[首轮报告](results/normal_duplex_write_host_rc_01/status_report.md#perftest-binary-compatibility-note)。系统版依赖私有库缺少的 `urma_get_seg_ctx`。使用自定义私有库时沿用之前的 `URMA_DIAG_LIBRARY_DIR`。

```bash
# 202
URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 0
```

202 出现 `URMA_HOST_RC_START` 后，在 202 的另一个终端用 `ss -H -ltn 'sport = :34540'` 核对 `LISTEN`。204 在 202 仍监听时立即启动，建议间隔在 30 秒内。202 等待上限为 240 秒，204 运行上限为 120 秒。用 `ss` 查看监听即可，主动探测 TCP 端口会消耗 perftest 等待的连接。

```bash
# 204
URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 1
```

两端各提供 `test/reference_events/results/normal_duplex_write_host_rc_02/node*/`，含 `bench.log`、`status.txt`、`command.txt`、`run_window.txt`、依赖记录及 `connection/`。以内核增量和 `run_window.txt` 的本次进程时间窗归属错误，延迟数字仅用于确认测试跑到了数据路径。

| 结果 | 下一步 |
| --- | --- |
| 主机 RC 也出现 `Failed to bind jetty`，并伴随 MAD `status 4` / TP 超时 | 把两端证据交给 UB 驱动维护者，优先查 MAD 的 `send_seg` 注册和 UDMA 内核发送完成状态。暂停应用性能复测 |
| 主机 RC 正常输出 WRITE 结果，两个进程均退出 0 | 同一环境至少能建立单 jetty 的主机 RC。再用现有模块核对 UCCL 实际交换的 jetty 描述符和绑定并发 |
| 在程序装载、参数、TCP 或内存注册阶段失败 | 按首个报错判断，尚未触发用于对照的 RC bind |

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
