# URMA 建连故障分析与环境恢复

**当前状态。** `normal_duplex_write_host_rc_aux_01` 已完成驱动辅助信息采集，主机内存 RC 仍在绑定阶段失败。202 反复读到 `TP_RCP_INNER_ALM=0x00002006`。下一步需要按实机 UDMA 和固件版本解码该值，确认要修正的设备状态、配置或驱动路径。恢复后的通过标志为两端均打印 `SAME_KERNEL_WRITE_SMOKE_PASSED`。

## 最新驱动诊断结果

202 和 204 均返回 `perftest_rc=255`，应用日志为 `Failed to bind jetty: 0!`。两端的进程时间窗内仍各有 12 条 MAD 发送 `status 4`。202 开启 `dump_aux_info` 后，内核增量记录了 18 种寄存器各 12 次读数，共 216 条。`TP_RCP_INNER_ALM` 的 12 个读数都是 `0x00002006`，其余 17 种寄存器的样本为零。204 沿用原参数，本轮没有对应寄存器数据。按运行报告，202 已将开关恢复为 `N`。 [202 寄存器与内核增量](results/normal_duplex_write_host_rc_aux_01/node0/connection/kernel_delta.txt) · [204 内核增量](results/normal_duplex_write_host_rc_aux_01/node1/connection/kernel_delta.txt) · [运行报告](results/normal_duplex_write_host_rc_aux_01/status_report.md)

归档驱动在收到错误 CQE 后，按完成状态和收发方向查询并打印设备辅助信息。`TP_RCP_INNER_ALM` 属于本端访问错误的查询项。现有代码记录了寄存器名称和数值，缺少对应硬件和固件的位定义。现有日志无法用队列或 CQE 序号逐条关联寄存器输出，也无法据此确定是 `send_seg` 映射、访问权限还是设备状态问题。 [本端访问错误查询项](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_ctl.c#L582) · [寄存器打印逻辑](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_ctl.c#L691) · [错误 CQE 查询入口](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_jfc.c#L1799-L1804)

下一步只需补 **`TP_RCP_INNER_ALM` 的位定义（对应实机硅版本和固件）**，或 **与已加载 `udma.ko` 的 `srcversion=A3473D20CABD75A33EAD171` 一致的驱动构建和配套寄存器资料**。现有归档不足以确认修复点。将两端 `kernel_delta.txt`、`bench.log`、`run_window.txt` 和 `connection_before.json` 用于核对。若需进一步打点，应将同一失败 MAD 的原始 CQE `status/substatus`、队列及条目索引和本端 SGE、segment/TID 关联起来。已完成的 `aux_01` 足以复现现象，待获得解码或有针对性的环境变更后再安排验证。 [匹配源码核对](MATCHING_SOURCES_01_ANALYSIS.zh-CN.md)

## 已确认的故障

128-token UCCL 短测和独立的主机内存 `urma_perftest` 都在 RC jetty 绑定阶段失败。在主机内存复测 `normal_duplex_write_host_rc_02` 中，两端先完成 TCP 握手和用户内存注册，再在绑定第一个 jetty 时报错。两端各记录 12 条 UB 管理消息（MAD）发送 `status 4`，从首条发送错误到 TP 会话超时分别为 31.54 s（202）和 30.27 s（204）。`status 4` 按归档 ubcore 枚举对应本端访问错误。应用还没开始发送测试数据，驱动映射、设备状态和环境配置中哪项触发了该错误仍待确认。 [202 内核增量](results/normal_duplex_write_host_rc_02/node0/connection/kernel_delta.txt) · [204 内核增量](results/normal_duplex_write_host_rc_02/node1/connection/kernel_delta.txt) · [状态枚举](results/urma_kernel_sources_01/node0/sources/kernel/include/ub/urma/ubcore_opcode.h#L82)

主机内存首轮 `_01` 只到 TCP 连接失败。判定建连故障复现用 `_02` 的应用日志和进程时间窗内的 MAD 错误。历史成功时，202 与 204 的首选 EID 尾段分别为 `df04:0200` 和 `df00:0200`，当前快照中的 `eid0` 与这两个值一致。 [历史成功描述符](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/micro/descriptors.json) · [202 当前快照](results/normal_duplex_write_02/urma_smoke/console/node0/connection/connection_before.json#L48) · [204 SDK 查询](results/normal_duplex_write_02/eid_query/node1/eid_inventory.json#L116)

## 有环境备份时先恢复

历史成功的 202 与当前 202 都报告 `6.6.0-gdr_f00955680_diag`，UDMA 设备路径和已记录的私有库哈希也相同，boot ID 则不同。优先核对是否保留了上次成功时的 **UB 初始化配置、配套内核模块、固件版本和私有 UMDK**。同名内核仍需核对加载的模块和设备初始化状态。若有成套备份，在共享机器的维护窗口由环境负责人恢复，随后执行[恢复后验证](#恢复后验证)。 [历史成功环境](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/urma_r1/node0/preflight.json) · [当前环境](results/normal_duplex_write_02/urma_smoke/node0/preflight.json)

## 无备份时采集一次驱动辅助信息

以下命令保留给驱动侧在明确需要新观测或验证环境变更时复现。本次 `aux_01` 的结果见[最新驱动诊断结果](#最新驱动诊断结果)，同一环境可直接使用已归档的结果。复测时两端使用同一个新任务名。

两端上传的 `modinfo udma` 都列出了 `dump_aux_info`。归档实现可在发送 CQE 出错时查询设备辅助信息。此次只在 202 开启，复用上轮已经触发故障的主机内存 RC，使用单 jetty 和 EID index 0。这一步只需要两台机器的 URMA 设备和控制网口，无需 GPU 或重编 UCCL。 [模块参数](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_main.c#L1718) · [错误类型配置](results/urma_kernel_sources_01/node0/sources/kernel/drivers/ub/urma/hw/udma/udma_ctl.c#L660-L669)

两端从 `codex/metax-urma-integration` 分支的仓库根目录执行。复用上轮与私有 `liburma` 兼容的 `/tmp/urma_perftest_custom`。如果临时文件已清理，可将 `URMA_PERFTEST_BIN` 设为之前验证过的归档二进制绝对路径。系统版 `urma_perftest` 依赖私有库缺少的符号。若上轮用过自定义 `URMA_DIAG_LIBRARY_DIR` 或 `URMA_DIAG_PYTHON`，本轮沿用。 [归档二进制路径和 ABI 记录](results/normal_duplex_write_host_rc_01/status_report.md#perftest-binary-compatibility-note)

1. **202 先只读检查诊断参数。** 能读到 `Y` 或 `N` 后再安排下方双机诊断。若参数不存在或无法读取，保留报错即可。

   ```bash
   cat /sys/module/udma/parameters/dump_aux_info
   ```

2. **在 202 的维护窗口启动。** 使用可写该参数的 shell。下面的命令保存原值，并在子 shell 退出时恢复。

   ```bash
   (
     set -e
     perftest=${URMA_PERFTEST_BIN:-/tmp/urma_perftest_custom}
     test -x "$perftest"
     param=/sys/module/udma/parameters/dump_aux_info
     saved=$(cat "$param")
     trap 'printf "%s\n" "$saved" > "$param"' EXIT
     trap 'exit 130' INT
     trap 'exit 143' TERM
     printf 'Y\n' > "$param"
     URMA_PERFTEST_BIN="$perftest" \
       bash test/reference_events/urma_host_rc.sh 0 normal_duplex_write_host_rc_aux_02
   )
   ```

3. **202 正在监听时启动 204。** 202 打印 `URMA_HOST_RC_START` 后，在另一个终端用 `ss -H -ltn 'sport = :34540'` 确认 `LISTEN`，然后立即在 204 执行。202 的等待上限为 240 秒。`ss` 只查看套接字，主动连接探测会占用 perftest 的连接。

   ```bash
   URMA_PERFTEST_BIN="${URMA_PERFTEST_BIN:-/tmp/urma_perftest_custom}" \
     bash test/reference_events/urma_host_rc.sh 1 normal_duplex_write_host_rc_aux_02
   ```

4. **结束后核对并保留结果。** 在 202 再读一次 `dump_aux_info` 核对原值。两端提供新任务结果目录，重点保留 `bench.log`、`status.txt`、`run_window.txt`、`connection/kernel_delta.txt` 和 `connection/journal_after.txt`。以同一 boot 的增量和进程时间窗归属 MAD 错误。

| 结果 | 后续处理 |
| --- | --- |
| `status 4` 同时出现新的设备辅助信息 | 对照 202 的 MAD 发送完成错误，查关联的发送队列、CQE 和 `send_seg` 映射 |
| 参数不可用，或只有已知错误 | 取得对应实机 `udma.ko` 的源码和补丁，再定位发送段的 TID、地址和权限。当前加载版本为 `A3473D20CABD75A33EAD171`。 [版本核对](MATCHING_SOURCES_01_ANALYSIS.zh-CN.md) |
| 两端完成主机内存 WRITE 且退出码均为 0 | 执行下方 128-token 短验证，确认 GPU 场景也已恢复 |
| TCP 握手失败 | 用两端 `bench.log` 与 `run_window.txt` 核对监听和启动是否重叠。此结果只能判断 TCP 阶段 |

## 恢复后验证

环境恢复后，两端在 `6.6.0-gdr_f00955680_diag` 上复用已构建的 UCCL 扩展。先用 `mx-smi` 和 `ip -br addr` 核对 GPU PCI 地址和控制网口。下面按最近一次上传的设备布局填写，若维护后地址变了，改为本机实际值。

| 节点 | `RANK` | `IFACE` | `URMA_DIAG_GPU_PCI` | 脚本使用的 UDMA 设备 |
| --- | ---: | --- | --- | --- |
| 202 | 0 | `enp33s0` | `0000:26:00.0` | `udmac1d1e2` |
| 204 | 1 | `enp34s0f5u1u4` | `0000:21:00.0` | `udmac0d1e2` |

两端分别设置表中的变量，`URMA_DIAG_GPU_PCI` 需要 `export`。使用同一个新的任务名，在仓库根目录各执行一次。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --part smoke --job normal_duplex_write_03 --node-rank "$RANK" --ifname "$IFACE"
```

- 两端均打印 `SAME_KERNEL_WRITE_SMOKE_PASSED` 后，再按[正式双向 WRITE/FADD 微测](DUPLEX_WRITE.zh-CN.md#两端执行正式微测)继续。
- 任一端失败时，提供两端 `test/reference_events/results/normal_duplex_write_03/urma_smoke/`，重点看 `console/node*/connection/` 和 Normal 应用日志，正式微测继续等待。
