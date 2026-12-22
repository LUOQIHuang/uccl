# ht_02: vLLM e2e deepep_high_throughput (verbs) — 启动失败记录

**结论（TL;DR）**：在 node3/node4（141.61.10.45/.47，内核 `6.6.0-gdr-ai-innovation-v2`）上，
UCCL-EP 的 verbs 传输（`UCCL_EP_TRANSPORT=verbs` + `UCCL_EP_VERBS_REG=dmabuf`）在 vLLM
`--all2all-backend deepep_high_throughput`（Normal 模式）下**确定性启动失败**：internode dispatch
的 GPU forwarder 无法推进，约 13 分钟后 DeepEP 报 `timeout (dispatch CPU)`。三次尝试（含关闭
relaxed ordering 的对照）失败模式完全一致。

底层 verbs→GPU(DMA-BUF) 数据通路经 perftest 逐项验证**全部正常**（写带宽 ~17.9 GB/s、原子操作
正常），因此问题定位在 **UCCL verbs 传输层自身**（该 .so 构建/该内核组合），而非网卡、驱动或
GPU 内存注册通路。

因此 ht_01（URMA）与 ht_02（verbs）的 normal 模式性能对比在本套环境暂时无法完成；ht_01 的
URMA 数据（128/128 OK，1.68 req/s，215.17 tok/s output，mean TTFT 16.22s，mean TPOT 357.36ms）
有效，可单独作为 verbs 修复后的基线。

## 环境

| 项目 | 值 |
|---|---|
| 节点 | node3 (141.61.10.45, rank0) + node4 (141.61.10.47, rank1) |
| 内核 | `6.6.0-gdr-ai-innovation-v2`（URMA 内核） |
| GPU | 2x MetaX C500（每节点 1 卡，headless） |
| RDMA | `rocep165s0f0`，RoCE v2，GID index 3（业务 IP 192.168.1.45/.47） |
| vLLM | 0.21.0，`--all2all-backend deepep_high_throughput`（DeepEP Normal） |
| UCCL | 分支 `codex/urma-normal-handoff` 的运行时 .so（NUM_MAX_NVL_PEERS=1） |
| verbs 模式 env | `UCCL_EP_VERBS_REG=dmabuf`（默认）`UCCL_EP_VERBS_RELAXED_ORDERING=1` |
| 公共 env | `UCCL_EP_COMBINE_CONFIG=20,10,256,16,128`（见 ht_01 README，verbs/urma 两分支共用） |
| 模型 | Qwen1.5-MoE bf16，DP=2x1，expert parallel，128 请求 |

launch.sh 与参考 harness（replay_m371218x16c）逐行比对过，verbs 分支配置完全一致。

## 失败现象

三次尝试（12:48 / 13:12 / 14:48，后者为 RO=0 对照）均为：

1. vLLM 容器正常加载模型，QP 全部建联成功（RTR/RTS 完成，rkey 交换完成，GPU 内存
   DMA-BUF 注册成功：`GPU MR registration path=dmabuf ... access=0x10000b ro_requested=1`）。
2. 首次 DeepEP internode dispatch 起就卡死：
   - node4（rank1）GPU 侧反复报：
     `EP epoch timeout: ch:9 rdma:1 src:0 token:10 slot:10 raw:0xbe14be87 expect:0xb00`
     —— 即 node3 应写入的 epoch 槽位始终是垃圾值 `0xbe14be87`（跨尝试、跨运行恒定，
     疑为未初始化显存的 debug fill pattern），远端写入从未落地。
   - node3（rank0）侧 `wait_until_cmd_consumed nvl:0 cmd:4 label:-1] waiting slot=1150`
     —— GPU forwarder 连第一条 QUIET 命令都无法消费。
3. ~13 分钟后 node3 抛 `RuntimeError: DeepEP error: timeout (dispatch CPU)`，health 检查
   超时（15 分钟窗口），脚本强制停止容器。
4. 拆除阶段 node4 的 GPU 报 `uccl::internode::dispatch<...>` 内核 Trap Assert
   （dmesg：`MXCD.B2600.D0.IOCTL.ERROR ... 0x3109 Trap Assert`，时间点与两次拆除吻合，
   属拆除时的次生错误，非根因）。

## 尝试与排查时间线

| 时间 | 事件 |
|---|---|
| 10:01 / 10:38 | 前两次启动被 guard 正常中止：其他用户（g00953922）在两台节点上持续跑 `urma_perftest` 套件，watchdog 检测到 RDMA 设备被外部进程占用（`FOREIGN_DEVICE_HOLDER`），按要求停容器保护测试。证据见 `guard_kill_1001/`、`guard_kill_1038/` |
| 12:38 起 | 对方测试结束，两节点空闲（空转窗口确认 >10 分钟） |
| 12:48 | 尝试 1：健康等待超时（容器日志未及保存，见 `attempt1_1248_timeout_no_container_log/`） |
| 13:12 | 尝试 2：同样超时，全量容器日志已存（`attempt2_1312_full_container_logs/`） |
| 14:48 | 尝试 3（对照）：`UCCL_EP_VERBS_RELAXED_ORDERING=0`，失败模式与尝试 2 **完全一致**（`attempt3_1448_ro0_full_container_logs/`），排除 relaxed ordering 因素 |

## 通路逐项验证（perftest，`perftest/`）

用 rdma_dmabuf perftest（带 `--use_metax` GPU 支持）+ 标准 ibverbs 工具，对 verbs 数据通路
逐项压测，**全部通过**：

| 测试 | 方向 | 结果 |
|---|---|---|
| ib_write_bw（主机内存） | node4 → node3 | 23.1 GB/s |
| ib_atomic_bw（主机内存，8B） | node3 → node4 | 1.43 Mpps |
| ib_write_bw `--use_metax=0`（GPU/DMA-BUF） | node4 → node3 | 17.9 GB/s |
| ib_write_bw `--use_metax=0`（GPU/DMA-BUF） | node3 → node4 | 17.8 GB/s |
| ib_atomic_bw `--use_metax=0`（GPU/DMA-BUF） | node3 → node4 | 6.41 MB/s / 0.84 Mpps |

即：**NIC ↔ GPU（DMA-BUF）的 verbs 写、原子操作双向全部健康**。UCCL 场景与 perftest 的
差异只剩 UCCL verbs 传输层自身（QP/线程模型、MR 用法、命令编码等）。

## 结论与后续

1. **根因定位**：UCCL verbs 传输在本环境的 internode dispatch GPU forwarder 路径存在确定性
   缺陷（或与本内核组合不兼容）。raw verbs GPU 通路无问题，`UCCL_EP_TRANSPORT=urma`
   （ht_01）在同一环境全流程正常。
2. **旁证**：仓库内 `test/verbs_baseline/VERBS_ON_DIAG.zh-CN.md` 记载的 verbs GPU 数据通路
   功能验收是在**另一组机器（141.61.17.202/.204）+ `6.6.0-gdr_f00955680_diag` 内核 + 专用
   "纯 verbs 构建"** 上完成的；本套节点（URMA 内核）+ 本运行时 .so 的 verbs �径此前没有
   成功记录。
3. **后续建议**：
   - 若要补齐 normal 模式 URMA vs verbs 对比，需先用 `test/verbs_baseline` 流程在本套
     机器上验证 verbs GPU 数据通路（smoke），或在 verbs 验证过的内核/构建组合上重跑 ht_02；
   - 可进一步抓取 verbs QP 的 completion/错误计数（`ibv_get_async_event`、计数器）定位
     UCCL verbs 代理中写丢失的具体环节。

## 目录说明

```
attempt1_1248_timeout_no_container_log/   尝试1（12:48）rank0/rank1 guard/watch/preflight 证据
attempt2_1312_full_container_logs/        尝试2（13:12）rank0/rank1 全量容器日志
attempt3_1448_ro0_full_container_logs/    尝试3（14:48，RO=0 对照）rank0/rank1 全量容器日志
guard_kill_1001/                          10:01 外部占用 guard 中止证据（rank0/rank1）
guard_kill_1038/                          10:38 外部占用 guard 中止证据（rank0/rank1）
perftest/node3/                           通路验证 server 端输出（ibw/verbs_gpu）
perftest/node4/                           通路验证 server 端输出（atomic/verbs_gpu/verbs_atomic_gpu）
```

容器日志按 60000 字节分片存储（`container_full.log.part-XX`），按序拼接可还原：
`cat container_full.log.part-* > container_full.log`。
