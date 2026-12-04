# 双向 GPU WRITE 与 FADD 隔离对照

7168 宽度下，减半 202→204 流量让 Normal BF16 Dispatch 的 URMA−RDMA 差距缩小 533 μs。3584 宽度下观测到缩小 139 μs，该组稳定性未达门槛。此次直接比较两后端的双向 GPU WRITE，并在相同 WRITE 批量上加入 FADD，检验两种载荷大小的差距在哪种条件下出现。 [上轮原始结果](results/normal_payload_width_01/summary/payload_interaction.csv)

**运行状态。** 主机内存 RC 对照已在无 UCCL、无 GPU 的条件下复现 `urma_bind_jetty` 失败。下一步由 UB 驱动侧排查管理消息（MAD）的发送完成错误。双向 WRITE/FADD 性能对照等待建连恢复，本次没有新增性能样本。首轮留存了 202 的三轮 URMA 数据，RDMA 当时停在指纹握手，随后已修复共享指纹落盘顺序。 [首轮报告](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/status_report.md) · [本轮结果](results/normal_duplex_write_host_rc_02/status_report.md)

| 点位 | 每端发送的 WRITE | 每端 FADD | 每端等待的完成记录 |
| --- | --- | ---: | ---: |
| 大 WRITE | 32 × 459264 B | 0 | 32 |
| 大 WRITE + FADD | 32 × 459264 B | 32 | 64 |
| 小 WRITE | 32 × 229888 B | 0 | 32 |
| 小 WRITE + FADD | 32 × 229888 B | 32 | 64 |

两个消息大小来自缓存路由 BF16 Dispatch 的完整 chunk32。每 token 加 8 B 源元数据后按 16 B 对齐，分别为 14352 B 和 7184 B。微测固定四个 worker、每 worker 八条数据 lane，每 lane 一条 WRITE 和可选一条 FADD。两端同时发送，源和目标都是 GPU 显存，地址低 12 位固定为零。verbs 用严格 DMA-BUF，URMA 用实际 GPU segment 并核对导入 MVA 的地址与长度。

URMA WRITE 保持 RELAX，FADD 保持 STRONG。202 的 FADD fence 开，204 的 FADD fence 关。微测只有这一类通知 FADD，使用该开关复现 Normal 的 204 tail-off 对它的作用。两后端保留全部 CQE。TCP 同步、显存 payload 和远端计数验证都在计时之外。每轮固定 20 预热、50 采样，每点汇总后 49 条，保留首条原始记录。复用已验证的微测 native 入口，微测和新增的完整 Dispatch 基线都关闭阶段采集。

## 当前阻断与所需证据

### 主机内存 RC 已复现建连失败

`normal_duplex_write_host_rc_02` 在两端建立了 TCP，随后使用私有 `liburma`，在相同的 UDMA 设备和 EID index 0 上创建单 RC jetty。两端均完成 8192 B 用户主机内存的注册并报 `Failed to bind jetty: 0!`，进程退出码为 255。两端本次内核增量各记录 12 条 MAD 发送完成 `status 4`，之后各记录一次 TP 会话超时和 bind 失败。表中时长使用各节点的内核单调时钟。 [202 应用日志](results/normal_duplex_write_host_rc_02/node0/bench.log) · [204 应用日志](results/normal_duplex_write_host_rc_02/node1/bench.log)

| 节点 | MAD 发送完成 `status 4` 日志数 | 首条 `status 4` 到 TP 会话超时 | 内核增量 |
| --- | ---: | ---: | --- |
| 202 | 12 | 31.54 s | [202 日志](results/normal_duplex_write_host_rc_02/node0/connection/kernel_delta.txt#L5-L20) |
| 204 | 12 | 30.27 s | [204 日志](results/normal_duplex_write_host_rc_02/node1/connection/kernel_delta.txt#L5-L20) |

两端首条及后续 MAD 发送错误均落在各自进程记录的时间窗内，且仅在同一 boot 的后快照中出现。两端的末条 bind 内核日志分别比 `run_window.txt` 的结束值高约 0.03 s 和 1.66 s。使用应用错误、同一 TID 的注册和绑定记录，以及前后快照共同确认本次复现。表中超时只用于描述内核事件间隔。 [202 进程时间窗](results/normal_duplex_write_host_rc_02/node0/run_window.txt) · [204 进程时间窗](results/normal_duplex_write_host_rc_02/node1/run_window.txt)

**交给 UB 驱动维护者的检查点。** `ub_mad.c` 中的 `ubmad_register_seg()` 分配并注册内核 `send_seg`。`ubmad_do_post_send()` 将该 segment 的地址和长度写入管理消息的本地 SGE。UDMA 将发送 CQE 的原始 `status/substatus` 转为 ubcore `status 4`，`ubmad_send_work_handler()` 读取并打印该完成状态。下一次跟踪应把同一条失败的管理消息的原始 CQE（本端队列 ID、`entry_idx`、`status/substatus`）与本地 SGE（地址、长度、segment/TID 和对应映射权限）关联起来，检查 UDMA 实际使用的映射。现有证据定位到建连管理通路的本端访问错误，具体是驱动映射、设备状态还是配置所致仍待这组原始字段确认。 [MAD 缓冲区注册](results/urma_matching_sources_01/node1/sources/ubcore/ubcm/ub_mad.c#L698) · [MAD 发送](results/urma_matching_sources_01/node1/sources/ubcore/ubcm/ubmad_datapath.c#L901-L920) · [UDMA 发送 CQE 转换](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_jfc.c#L1614-L1640)

### UCCL 短测与 EID 复核

补齐 204 数据后，确认两端都复现了相同的故障链。两端的 GPU 显存注册完成，随后各有 48 条 UB 管理消息（MAD）发送 `status 4` 的日志和 4 条 TP 会话超时，间隔约 30 秒。两端的 `udma`、`ubcore`、`uburma` `srcversion` 均与源码归档中的模块记录一致。按归档 ubcore 枚举，`status 4` 对应本端访问错误 `UBCORE_CR_LOC_ACCESS_ERR`。在 MAD 发送代码中，这里的 `user_ctx` 用来回收内核 `send_seg` 的 SGE 槽位，日志未给出硬件实际报错的映射项。 [202 内核日志](results/normal_duplex_write_02/urma_smoke/console/node0/connection/kernel_delta.txt) · [204 内核日志](results/normal_duplex_write_02/urma_smoke/console/node1/connection/kernel_delta.txt) · [状态枚举](results/urma_kernel_sources_01/node0/sources/kernel/include/ub/urma/ubcore_opcode.h#L82)

成功微测描述符与这次两端设备的 `eid0` 一致。204 使用同版 SDK 查询得到的首项也是 index 0，值为历史 EID。首选 EID 在重启后变更的说法缺少证据。现有日志能确认 MAD 发送先报错，但还未记录失败时内核实际使用的管理面路由和发送缓冲区映射。 [成功描述符](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/micro/descriptors.json) · [202 设备快照](results/normal_duplex_write_02/urma_smoke/console/node0/connection/connection_before.json#L48) · [204 SDK 查询](results/normal_duplex_write_02/eid_query/node1/eid_inventory.json#L116)

| 历史成功连接 | UDMA 设备 | 实际 jetty EID |
| --- | --- | --- |
| 202 | `udmac1d1e2` | `0000:0000:0041:0200:0010:0000:df04:0200` |
| 204 | `udmac0d1e2` | `0000:0000:0001:0200:0010:0000:df00:0200` |

### 主机内存 RC 首轮结果复核

首轮主机对照 `normal_duplex_write_host_rc_01` 没有完成 TCP 握手。202 运行 120 秒后返回 124，204 在其退出约 16 秒后才开始采集运行前快照，随后报 TCP `Failed to connect`。归档 perftest 在 TCP 握手后才初始化 URMA 测试资源。两端这次的 `kernel_delta.txt` 都为空。补采的全量 UB 日志里，最后的 bind 错误发生于开机后 3622.05 秒（202）和 3779.12 秒（204），与此前 UCCL 短验证的增量逐条对应。本次对照开始时两端已经分别开机 12678 秒和 12969 秒。首轮结果只能说明未建立 TCP，尚不能用它确认主机内存 RC 复现了 UCCL 的 bind 错误。 [202 状态](results/normal_duplex_write_host_rc_01/node0/status.txt) · [204 应用日志](results/normal_duplex_write_host_rc_01/node1/bench.log) · [perftest 调用顺序](../metax_dev/urma_after_kernel_20261029/diag/vendor_atomic_hold_4ba20e8d/src/urma_perftest.c#L197)

### 用主机内存验证同一条 RC 建连路径

以下命令保留作驱动侧复现。恢复双向 WRITE/FADD 性能测试时，从[环境恢复后的短验证](#环境恢复后的短验证)开始。

用已有的 `urma_perftest`，在同一内核和私有 UMDK 下固定上述设备、EID index 0、RC/RTP、单 jetty、64 B、16 次。它会先走 `urma_bind_jetty`，建连成功才发出主机内存 WRITE。这样可以判断相同故障是否脱离 UCCL 和 GPU 仍出现。无需重新编译扩展或占用 GPU。 [归档 perftest 绑定代码](../metax_dev/urma_after_kernel_20261029/diag/vendor_atomic_hold_4ba20e8d/src/perftest_resources.c#L1629)

两端拉取本次更新，在仓库根目录操作。复用上次可正常装载私有库的归档 `urma_perftest`。上次两端的路径是 `/tmp/urma_perftest_custom`。若临时文件已被清理，原始二进制路径见[首轮报告](results/normal_duplex_write_host_rc_01/status_report.md#perftest-binary-compatibility-note)。系统版依赖私有库缺少的 `urma_get_seg_ctx`。使用自定义私有库时沿用之前的 `URMA_DIAG_LIBRARY_DIR`。

```bash
# 202
URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 0 normal_duplex_write_host_rc_03
```

202 出现 `URMA_HOST_RC_START` 后，在 202 的另一个终端用 `ss -H -ltn 'sport = :34540'` 核对 `LISTEN`。204 在 202 仍监听时立即启动，建议间隔在 30 秒内。202 等待上限为 240 秒，204 运行上限为 120 秒。用 `ss` 查看监听即可，主动探测 TCP 端口会消耗 perftest 等待的连接。

```bash
# 204
URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 1 normal_duplex_write_host_rc_03
```

每端提供新任务目录的 `bench.log`、`status.txt`、`command.txt`、`run_window.txt`、依赖记录及 `connection/`。以内核增量和 `run_window.txt` 的本次进程时间窗归属错误，延迟数字仅用于确认测试跑到了数据路径。

| 结果 | 下一步 |
| --- | --- |
| 主机 RC 也出现 `Failed to bind jetty`，并伴随 MAD `status 4` / TP 超时 | 把两端证据交给 UB 驱动维护者，优先查 MAD 的 `send_seg` 注册和 UDMA 内核发送完成状态。暂停应用性能复测 |
| 主机 RC 正常输出 WRITE 结果，两个进程均退出 0 | 同一环境至少能建立单 jetty 的主机 RC。再用现有模块核对 UCCL 实际交换的 jetty 描述符和绑定并发 |
| 在程序装载、参数、TCP 或内存注册阶段失败 | 按首个报错判断，尚未触发用于对照的 RC bind |

## 先尝试恢复已知可用的环境

历史成功微测的 202 和当前故障环境内核名称相同，但 boot ID 不同。202 的 UDMA 设备及其 sysfs 路径、已记录的私有库哈希均一致，GPU PCIe 路径和 TCP 控制网口发生过变化。此前用主机内存已复现错误，因此仅恢复 GPU PCI 地址或调整应用参数没有证据支持。优先让环境负责人和我们核对是否保留了成功时的 UB 初始化配置、配套内核模块、固件版本和私有 UMDK。若有可还原的已知可用组合，在维护窗口整体恢复，再执行下方短验证。若只有内核版本名相同，仍需核对实际加载模块和初始化配置。 [历史成功设备记录](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/preflight.json) · [当前设备记录](results/normal_duplex_write_02/urma_smoke/node0/preflight.json)

### 无可用快照时用驱动自带诊断缩小范围

两端已上传的 `modinfo udma` 都列出 `dump_aux_info`。归档实现会在完成错误时查询设备辅助信息，状态 4 有相应的诊断项。先只读确认参数是否存在。该开关会影响本机 UDMA 模块，以下一次性采集安排在机器维护窗口。它用来补充错误证据。 [模块参数](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_main.c#L1718) · [错误诊断项](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_ctl.c#L660-L669)

```bash
# 202，只读确认
cat /sys/module/udma/parameters/dump_aux_info
```

仅当 202 的参数可用时，先在 202 执行下一段，再根据监听状态启动 204。202 需要可写该 sysfs 参数的维护账户，在子 shell 退出时恢复原值。复用上轮的 perftest 二进制和私有库路径。

```bash
# 202，在有相应权限的维护 shell 中执行
(
  set -e
  param=/sys/module/udma/parameters/dump_aux_info
  saved=$(cat "$param")
  trap 'printf "%s\n" "$saved" > "$param"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  printf 'Y\n' > "$param"
  URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 0 normal_duplex_write_host_rc_aux_01
)
```

确认 202 的 `34540` 处于 `LISTEN` 后，在 204 执行。204 使用原有驱动参数。

```bash
# 204
URMA_PERFTEST_BIN=/tmp/urma_perftest_custom bash test/reference_events/urma_host_rc.sh 1 normal_duplex_write_host_rc_aux_01
```

提供两端的 `test/reference_events/results/normal_duplex_write_host_rc_aux_01/node*/`，重点看 202 的 `connection/kernel_delta.txt` 与 `journal_after.txt`。辅助信息可为本端访问错误提供设备告警或计数器线索，仍要核对它与本次失败的关联。若参数缺失或只重复同样的错误，接下来需要与实机匹配的 UDMA `A3473D20CABD75A33EAD171` 构建及补丁，才能有依据地修改 `send_seg` 映射或驱动代码。现有归档中的两个 UDMA 候选构建均不匹配。 [源码版本核对](MATCHING_SOURCES_01_ANALYSIS.zh-CN.md#4-下一步不再安排机器扫描或benchmark)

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

短验证通过后，在同一个双机窗口、同一 boot 内采集两个后端。每个后端依次执行 **完整 BF16 Dispatch 基线 → 三轮 WRITE/FADD 微测 → 完整 BF16 Dispatch 基线**。基线固定 4096 tokens、hidden 7168、chunk 32、每 FIFO 8 个在途名额，URMA 仅 204 的 tail-off。每次基线 5 次预热、10 次计时，首条丢弃。该基线用来验证故障恢复后原回退仍然存在，并量化微测前后的漂移。

先执行预检，两端均打印 `SAME_KERNEL_WRITE_CHECK_PASSED` 后再执行第二条命令。同一组参数下脚本按 rank 选择 verbs HCA，202 为 `rocep161s0f0`，204 为 `rocep40s0f0`。端口配置变动时用 `--hca` 指定该节点实际设备。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --dispatch-anchor --action check \
  --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE" --gid-index 3
bash test/reference_events/run_same_kernel_gap.sh --study write --dispatch-anchor --action run \
  --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE" --gid-index 3
```

先 URMA 再 RDMA，各独立三轮微测，每轮四个点并轮换顺序。端口为 `34500–34519`，两端出现 `SAME_KERNEL_WRITE_RUN_PASSED` 表示当次选择的后端完成。若使用自定义构建目录，短验证和正式微测均传入对应的 `--urma-build`，正式微测传入对应的 `--verbs-build`。只拿到一个后端的机时，在预检和正式运行两条命令都追加 `--part urma` 或 `--part rdma`。另一个后端到手后补跑相应部分。合并为正式同口径对照时，两次必须使用同一个任务名，并满足各自节点的同 boot、配套构建和 CPU 放置要求。若 URMA 仍无法建连，可以先完整收集 verbs 部分。若微测在 `session.connect()` 失败，保留当轮 `micro/descriptors.json`、`bench.log` 和 `kernel_before.txt`、`kernel_after.txt`。

## 提供日志与判定

提供两端 `test/reference_events/results/normal_duplex_write_03/`，包含六轮微测、四次完整 Dispatch 基线和预检。保留两端微测原始样本、校验、路径记录和运行环境，以及 `*_dispatch_pre`、`*_dispatch_post` 的 `api_samples.jsonl`、`reference_control.jsonl`、`status.json`、`bench.log` 和构建信息。分析端复算命令如下。

```bash
python3 tools/reference_events/summarize_duplex_write.py \
  --root test/reference_events/results/normal_duplex_write_03 \
  --output test/reference_events/results/normal_duplex_write_03/summary \
  --require-dispatch-anchor
```

先查 `decision.json` 和 `dispatch_anchors.csv`。基线与微测须在同一节点、同一 boot、同一模块，两个后端的基线须通过匹配检查。基线要求单端及配对 CV ≤ 5%、每个后端配对均值前后漂移 ≤ 3%、后端差额前后变化 ≤ 100 μs。确认正向差距在前后均出现，并核对是否仍与历史约 **619–669 μs** 同量级。

微测主指标为每次两端本地「开始提交工作 → 取得本轮全部 CQE」耗时的较大值，再按轮取 P50。另报告两端各自 P50/P95 和发送吞吐。每点三轮 P50 的最大跨度须在其中位数的 5% 内。重点看大尺寸的纯 WRITE 差距，以及加入 FADD 后额外拉开的差距。三轮方向一致且效应大于轮间波动时，才据此选后续观察点。

| 结果 | 下一步 |
| --- | --- |
| 纯 WRITE 已复现稳定的大包劣势 | 细分 GPU DMA 方向、链路与 WRITE 完成，优先排查纯数据路径 |
| 纯 WRITE 相近，加 FADD 后差距才稳定扩大 | 优先查同 lane WRITE/FADD 排序和 FADD 完成推进 |
| 两组都有差距 | 分别保留纯 WRITE 差距和加入 FADD 的额外差距 |
| 微测两组都接近，完整 Dispatch 仍稳定复现差距 | 先验证低扰动的 `cached_notify` 与主 kernel 分界，再查真正最晚完成通道的持续发送及接收 WRITE/tail/epoch。现有同流、接收两类探针尚未通过历史验收 |
| 完整 Dispatch 基线差距缩小，或任一组波动超门槛 | 先用本次身份和控制记录解释环境差异及波动，保留微测读数作为底层对照 |

本轮微测覆盖 CPU 提交到完成队列的链路。加入 FADD 的增量包含 FADD 提交、执行、顺序约束及额外完成记录。单向方向效应、真实通道多轮持续补充、GPU 看到通知的时刻仍需后续按结果选择；首轮微测每 lane 一条、地址固定对齐。完整 Dispatch 的分界和具体阶段只在观测扰动验收后量化。 [历史同流探针验收](results/normal_same_kernel_stream_01/summary/decision.json) · [历史 Receiver 探针验收](results/normal_same_kernel_waits_02/summary/decision.json)
