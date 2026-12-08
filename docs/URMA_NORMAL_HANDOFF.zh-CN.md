# UCCL-EP URMA Normal 技术交接

**交接结论。** 在同内核、同工作负载的 BF16 Dispatch 对照中，204 发送侧只关闭 tail FADD 的 fence，完整调用从 **8467.83 μs 降到 8123.43 μs**，实际追回 **344.39 μs（4.07%）**。verbs 为 **7504.01 μs**，优化后仍慢 **619.42 μs（8.25%）**。双向流量干预证实剩余差距随跨机负载变化，现有观测尚不足以把这 619.42 μs 分给 DMA、设备排队、FADD 或准备阶段。最新环境已在两端均用 `udmac0d1e2` 跑通 128-token URMA 短测，4096-token 同设备组合的正式性能对照待跑。 [同内核 A/B 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) · [最新 202 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node0/normal/status.json) · [最新 204 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node1/normal/status.json)

- [算子实现与实验数据](#1-算子实现与实验数据)
- [Normal 实现与优化前后数据](#2-normal-实现与优化前后数据)
- [已确认的瓶颈证据](#3-已确认的瓶颈证据)
- [后续试验及运行脚本](#4-后续试验及运行脚本)
- [代码、测试与原始资料](#5-代码测试与原始资料)

## 1. 算子实现与实验数据

本文的「原版」指实测的 **non-EFA 原生 verbs + DMA-BUF**。最可靠的后端对照来自同一份源码分别构建的 `USE_URMA=0` 和 `USE_URMA=1`。两端较新的构建清单逐项比对，103 个源码哈希一致，记录的编译开关只有 `USE_URMA` 不同。URMA 由 `UCCL_EP_TRANSPORT=urma` 在运行时选择，初始化完成 URMA transport 后跳过 verbs 初始化，后续提交和完成轮询进入相应后端。PyTorch 进程组、MCCL 和 TCP 引导属于单独的通信路径。 [verbs 构建清单](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/rdma_pre/node0/module_manifest.json) · [URMA 构建清单](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/urma_pre/node0/build_manifest.json) · [后端选择](../ep/include/ep_backend.hpp#L9-L23) · [Proxy 初始化](../ep/src/proxy.cpp#L372-L512) · [轮询分支](../ep/src/proxy.cpp#L885-L900) · [提交分支](../ep/src/proxy.cpp#L1603-L1616)

| 算子与 GPU 入口 | verbs 实测实现 | URMA 实测实现 |
| --- | --- | --- |
| **WRITE** · `nvshmemi_ibgda_put_nbi_warp<true>`。GPU 发布目标 rank、源/目标偏移和长度；Normal 的 FIFO 偏移按 4 B 对齐编码。 | Proxy 解码偏移，按 FIFO 选择 RC 数据 QP，经 `ibv_post_send` 提交 `IBV_WR_RDMA_WRITE`。GPU 缓冲区用 DMA-BUF MR。跨 MR 边界时可拆成子 WR，最后一条产生逻辑 WRITE 的完成记录。 | 按 FIFO 选择数据 jetty，组链交给 `urma_post_jetty_send_wr`。使用 `URMA_OPC_WRITE`，Normal 默认 `RELAX`。GPU 缓冲区用 URMA segment；对端导入使用 `NOMAP`，可用时取导入的 MVA，加数据偏移。 [GPU 命令](../ep/include/uccl_ibgda.cuh#L26-L85) · [verbs WRITE](../ep/src/rdma.cpp#L1904-L2027) · [DMA-BUF 注册](../ep/src/rdma.cpp#L700-L730) · [URMA GPU segment](../ep/src/urma_transport.cpp#L407-L433) · [导入](../ep/src/urma_transport.cpp#L555-L565) · [MVA 地址](../ep/src/urma_transport.cpp#L161-L167) · [URMA WR](../ep/src/urma_transport.cpp#L641-L680) |
| **ATOMIC／FADD** · `nvshmemi_ibgda_amo_nonfetch_add<true>`。跨机发布 `CmdType::ATOMIC`，在 Normal 携带 `Tail` 或 `Head`；同 rank 直接执行 GPU `atomicAdd`。 | 实测原生路径按 FIFO 选择数据 QP，发 `IBV_WR_ATOMIC_FETCH_AND_ADD`，显式设 `IBV_SEND_SIGNALED`。该路径没有显式设置 `IBV_SEND_FENCE`。设备能力不足时有模拟分支，本组未执行。 | 发 64 位 `URMA_OPC_FADD`，`STRONG`，按请求和角色选择 fence。WRITE 和对应 tail FADD 进同 FIFO 和数据 jetty。两边的数据 FADD 都更新对端 GPU 计数器，旧值回写**发送端主机**缓冲区，GPU 调用方不消费旧值。 [GPU 原子入口](../ep/include/uccl_ibgda.cuh#L179-L220) · [verbs QP 选择](../ep/src/rdma.cpp#L3507-L3549) · [verbs 原子](../ep/src/rdma.cpp#L3628-L3704) · [URMA 角色解码](../ep/src/proxy.cpp#L1376-L1386) · [URMA FADD](../ep/src/urma_transport.cpp#L681-L705) |
| **跨机 BARRIER** · `nvshmem_sync_with_same_gpu_idx`。每 rank 一次向 Proxy 0 发一条控制命令。 | 双节点中 204 向 202 报到，202 向 204 放行。控制 QP 发零字节 `IBV_WR_RDMA_WRITE_WITH_IMM`，对端处理带 immediate 的接收 CQE。 | Proxy 排空其跟踪的在途 WR，用控制 jetty 0 对对端已注册的**主机内存**报到/放行计数器发 `STRONG + fence` FADD，对端 Proxy 读本机计数器解锁。GPU 上的 `barrier_block` 是另外的节点内同步。 [GPU 屏障](../ep/include/uccl_ibgda.cuh#L389-L438) · [verbs 控制消息](../ep/src/proxy.cpp#L2066-L2116) · [verbs 接收](../ep/src/rdma.cpp#L2573-L2615) · [URMA 屏障](../ep/src/proxy.cpp#L2229-L2303) · [控制 jetty](../ep/src/urma_transport.cpp#L815-L826) · [节点内屏障](../ep/include/ep_utils.cuh#L1030-L1066) |
| **QUIET** · `nvshmemi_ibgda_quiet`。GPU 发控制命令并等 FIFO 确认，供缓冲区复用。 | 每 Proxy 选一条 FIFO，共 **4 条**。CPU helper 连续三次空 CQ 后记 ACK，所选 FIFO 仍按序回收。该 helper 本身没有真实在途计数检查。 | 每 Proxy 的每条 FIFO 都发，共 **32 条**。各命令排在本 FIFO 旧命令之后，Proxy 轮询真实在途 WR 到零，再记 ACK。GPU 等所有 FIFO 确认。QUIET 是本地 GPU→Proxy 命令。 [GPU 发布](../ep/include/uccl_ibgda.cuh#L326-L385) · [verbs QUIET](../ep/src/proxy.cpp#L1748-L1790) · [URMA 在途计数](../ep/src/proxy.cpp#L1300-L1339) · [URMA QUIET](../ep/src/proxy.cpp#L1468-L1483) · [FIFO 回收](../ep/src/proxy.cpp#L925-L959) |

URMA 的 `place_order`、`fence` 和完成顺序是独立设置。按公开接口说明，fence 约束前序 READ/atomic 完成与当前请求的发送，STRONG placement 约束有排序标记的事务执行。当前配置 `completion=all` 为 WRITE 与 FADD 分别请求本端完成记录。在程序里还要区分三个时间点，即**远端 GPU 看到 tail／数据、FADD 旧值回写可读、发送端 CPU 通过 SDK 取得 CQE**。这三点可以在不同时间发生。 [URMA API 说明](https://docs.openeuler.org/zh/docs/24.03_LTS_SP3/unifiedbus/unifiedbus/urma/URMA%20API%20Guide.ch.html) · [完成位及可选合并策略](../ep/src/urma_transport.cpp#L655-L731) · [URMA 完成解析](../ep/src/urma_transport.cpp#L880-L938)

### 算子实验记录

| 测量边界 | 已归档读数 | 可支持的结论 |
| --- | --- | --- |
| **纯 WRITE／WRITE＋FADD，固定批次双向微测** | 202、URMA 三轮 P50 的中位数。每端一批 32 条等长 WRITE，459264 B 时分别 **1535.65／1502.80 μs**，229888 B 时 **740.87／743.06 μs**。 | 其计时从本端提交到全部本端 CQE。此历史任务只留存了 URMA 一侧用于汇总的数据，缺完整 verbs 对照。正式脚本每端 4 worker × 8 lane，每 lane 一条 WRITE 或一条 WRITE 加一条 FADD。 [归档原始记录](https://github.com/LUOQIHuang/uccl/tree/ab0c6d06/test/reference_events/results/normal_duplex_write_01) · [微测参数](../test/urma_mode_parity/normal_notify_support.py#L10-L21) · [URMA 微测](../ep/src/urma_micro.cpp#L139-L173) · [verbs 微测](../ep/src/verbs_write_micro.cpp#L137-L171) |
| **只发 FADD** | 历史 `urma_notify_05` r03/202，4 worker、每端 32 条 FADD，49 个有效样本，P50 **12.90 μs**、P95 **21.31 μs**，校验通过。 | 这是整批本端完成的量级。历史 verbs 通知套件未完成匹配的 BF16 测点，无法给出此项的后端差值。 [URMA 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_notify_05/urma_notify_05_micro_r03/node0/micro/micro_summary.jsonl) · [verbs 运行记录](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/verbs_baseline/NORMAL_FOCUS.zh-CN.md#51-当前下一步通知观察器失败后独立完成normal) |
| **完整 Normal 内对应 WRITE→tail FADD 的两条 CQE** | 历史 204、每后端 1188 个关联请求对，verbs P50 **4.18 μs**、URMA **659.75 μs**，后来另一组 URMA 为 **632.55 μs**。各组 FADD 在对应 WRITE CQE 被观察前已提交。 | 这是同机两条完成记录的观测间隔。早期两后端内核有差别，适合定位观察边界，不能当硬件原子耗时或按请求次数加总。 [配对审阅和原始数据入口](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/notify_completion_audit_01/ANALYSIS.zh-CN.md) |
| **QUIET CPU 处理** | URMA 每次 32 条、每端 9 次有效调用。单条中位 **0.06 μs**，单 Proxy 的单调用累计最大值 202 **0.68 μs**、204 **1.07 μs**。 | 区间包住 CPU 原有 drain 处理，GPU 发布到最后一个 ACK 的总等待和跨机 BARRIER 另有边界。本组归档的原始观测可复核，完整身份元数据验收有缺项。 [QUIET 复算](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md#3-quiet处理是不是额外排空瓶颈) |
| **BARRIER** | 一次缓存准备固定发 **2 条 BARRIER／端**。历史完整采样每端有 6／34 个无数据提交的控制项，与 verbs/URMA 的 `4/32 QUIET + 2 BARRIER` 一致。最新 128-token 短测两端通过。 | 证明两个控制阶段确实执行。尚无通过验收的独立两后端 BARRIER RTT，因此这里只保留调用次数和通过状态。 [控制计数核对](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/BACKEND_IMPLEMENTATION_AUDIT_20261125.zh-CN.md#3-新确认的重要差异quiet数量和完成条件) · [缓存准备源码](../ep/src/internode.cu#L1927-L1977) |

早期严格串行的 202→204、32 tokens 单对 WRITE/FADD 的本端 SDK 总跨度测得 verbs **135.91 μs**、URMA **39.21 μs**。该组内核、设备和 CPU 放置不同，适合作为「单对请求与完整负载属于不同口径」的参考。 [含放置核验的原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/serial_pair/results/serial_pair_01/comparison_review/comparison_audited.csv)

## 2. Normal 实现与优化前后数据

### 从 Python 到跨机传输

| 阶段 | 两后端共用的程序与依赖 | 具体位置 |
| --- | --- | --- |
| Layout、首次通知 | `test_internode.py` 生成路由。节点数大于 1 时 `Buffer.dispatch` 进入 internode。Layout 在本地计算。首次调用的 `notify_dispatch` 交换 rank/expert 的 token 计数，执行 **2 次 QUIET、3 次跨机 BARRIER**，生成供后续调用复用的 handle。 | [benchmark](../ep/bench/test_internode.py#L93-L166) · [Python 分支](../ep/bench/buffer.py#L1038-L1057) · [首次通知调用](../ep/src/uccl_ep.cc#L1035-L1134) · [首次准备 kernel](../ep/src/internode.cu#L167-L391) |
| 缓存 Dispatch 准备 | 计时调用复用 handle，通信流执行 `cached_notify` 后再启动主 kernel。准备先 QUIET、第一次跨机 BARRIER、清元数据/head/tail、第二次跨机 BARRIER。调用流上的事件测完整调用，benchmark 自己的 `dist.barrier()` 在事件外。 | [固定配置调用](../ep/bench/test_internode.py#L447-L485) · [C++ 通信流](../ep/src/uccl_ep.cc#L1177-L1244) · [准备内核](../ep/src/internode.cu#L1927-L1977) · [计时器](../test/reference_events/event_runtime.py#L89-L129) |
| Dispatch 主 kernel | 每条逻辑通道先写 **16 B** 通道元数据（每节点 1 GPU 时）。本通道接收者等 4 个计数字到达。每批 token 发 **payload WRITE → 同 FIFO 的 tail FADD**，tail 加该批 token 数。接收 GPU 先观察 tail，再检查 token epoch，转发、写出并按进度发 head FADD。已有「首 WRITE」打点落在本通道首个 payload WRITE 前，元数据发布更早。 | [通道元数据发布](../ep/src/internode.cu#L738-L811) · [元数据等待](../ep/src/internode.cu#L1252-L1288) · [分块、WRITE 和 tail](../ep/src/internode.cu#L1155-L1235) · [tail 与 epoch](../ep/src/internode.cu#L1353-L1448) · [head 反馈](../ep/src/internode.cu#L1581-L1609) |
| Combine | 复用 `cached_notify`，额外整理接收索引。先本地归约，再按批 **结果 WRITE → 同 FIFO 的 tail FADD** 发回 token 来源节点。接收 GPU 等到预期 tail 后读数据、归约并输出，消费进度由 head FADD 回传。该读取路径没有 Dispatch 的 token epoch 检查。 | [C++ 调用](../ep/src/uccl_ep.cc#L1288-L1338) · [索引准备](../ep/src/internode.cu#L1972-L2020) · [Combine 发送](../ep/src/internode.cu#L2893-L3043) · [Combine 接收与 head](../ep/src/internode.cu#L3058-L3160) |

Normal 的模式适配把数据请求按 FIFO 分到各自 QP／jetty。实测每端 **4 个 Proxy × 8 条 FIFO**，URMA 每 Proxy 配 **8 条数据 jetty + 1 条控制 jetty**。24 SM 对应 12 个逻辑通道。数据和 tail 用键 `channel_id`，head 用 `channel_id + 12`。两边都共用每 FIFO **8 个软件在途名额**和按序回收逻辑。普通数据命令在 Proxy 收取时已从 GPU→CPU FIFO pop，拿到 CQE 且顺序允许时才归还软件名额。远端存 token 的环是另外一块缓冲区。URMA 模式适配先建立普通 FIFO、数据/控制端点和显存原子路径，后续 fence A/B 才单独验证性能收益。 [模式适配提交](https://github.com/LUOQIHuang/uccl/commit/27054f25) · [模式和数据 lane](../ep/include/urma_mode.hpp#L71-L89) · [FIFO 映射](../ep/include/uccl_ibgda.cuh#L35-L53) · [收取与额度](../ep/src/proxy.cpp#L1004-L1078) · [FIFO 按序规则](../ep/include/normal_fifo_retire.hpp#L13-L36)

### 优化做了什么

当 **204 的 Normal 数据 FADD 角色为 `Tail`** 时，`tail-off` 清除该请求的 fence 位。202 仍全开，204 的 Head 与控制 BARRIER 仍带 fence，数据 FADD 仍是 STRONG。配置也保持 WRITE RELAX、全部完成记录、每 FIFO 8 个名额和 `lane-mixed`，因此本次 A/B 测的是这一项约束。实现从 GPU 的 `NormalAtomicRole::Tail` 经 Proxy 解码传给 `UrmaTransport::prepare`。此开关在**两个 Normal 主 kernel**都生效。有限功能测试通过，生产默认仍为 on。若要启用到默认配置，应单独验证 Combine 输出、连续缓冲区复用及环回条件。 [角色定义](../ep/include/normal_atomic_role.hpp) · [开关解析](../ep/include/urma_mode.hpp#L29-L45) · [204 生效计划](../test/urma_mode_parity/driver.py#L232-L254) · [实际 fence 位](../ep/src/urma_transport.cpp#L681-L705) · [Combine Tail 调用](../ep/src/internode.cu#L3025-L3043)

### 性能前后对照

同内核 `6.6.0-gdr_f00955680_diag`，202/204 各一张 MetaX C500，4096 tokens/rank，hidden=7168，experts=256，top-k=8，SM24，NVL chunk 4，BF16 Dispatch chunk 32。口径为每次取两端本地 CUDA Event 时延的较大值再平均，5 次预热、10 次采样、丢首个。URMA 使用已归档的 202 c1 / 204 c0 设备组合。 [历史运行条件](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/SAME_KERNEL_GAP.zh-CN.md) · [配对样本](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/paired_calls.csv)

| BF16 Dispatch | 两端配对均值 | 对 verbs 差距 |
| --- | ---: | ---: |
| verbs + DMA-BUF | **7504.01 μs** | 基准 |
| URMA，全开 fence | **8467.83 μs** | **+963.81 μs / +12.84%** |
| URMA，204 仅 tail-off | **8123.43 μs** | **+619.42 μs / +8.25%** |

两组反向配对分别节省 **399.50 / 289.28 μs**，收回原差距的 **35.73%**。旧版 A/B 曾把 **204 所有数据 FADD** 的 fence 关掉，实测 **8083.57 → 7806.05 μs（−277.52 μs／−3.43%）**；这是不同开关、不同一轮基线，两个收益各自独立。 [tail-off 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) · [204 数据 FADD 全关 A/B](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_fadd_fence_01_summary/ANALYSIS.zh-CN.md)

同一轮的 FP8 和 Combine 也留有样本。下表从 `api_samples.jsonl` 按相同的双端配对取大值口径复算。

| 同轮读数（μs） | verbs | URMA 全开 | URMA 204 tail-off |
| --- | ---: | ---: | ---: |
| FP8 Dispatch，chunk 32 | 6118.74 | 6252.40 | 6869.28 |
| Combine，chunk 12 | 133219.65 | 132727.92 | 133263.60 |
| Combine，chunk 16 | 133981.37 | 134018.55 | 134331.79 |

FP8 的两轮 tail-off 分别为 **7448.09 / 6290.46 μs**，尚无稳定收益。Combine 在较早一轮 URMA、202、chunk 16 为 **7.25 ms**，后期普通基线为 **133.86 ms**，后期 verbs 也出现约 133 ms。调用、生产源码、MACA/KMD 版本的影响尚未隔离，因此沿用 BF16 Dispatch 作为优化验收指标，暂不将不同轮次的 Dispatch 和 Combine 加成总时延。较早的异内核对照中，202 的 FP8 Dispatch 为 verbs **5.669 ms**、URMA **5.905 ms**，BF16 为 **7.149 / 8.114 ms**。 [同轮原始样本](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01) · [较早后端对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/BACKEND_MATCHED_ANALYSIS.zh-CN.md) · [Combine 口径审计](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/COMBINE_BASELINE_AUDIT_20261124.zh-CN.md)

**WRITE placement 已有独立 A/B。** 在历史固定 4096-token 配置的两轮 URMA 对照中，202 的 BF16 Dispatch 从 RELAX 的 **7.964 ms** 上升至 STRONG 的 **99.968 ms**。这是 WRITE 的 placement 开关，两轮方向一致。上表的 tail-off A/B 则固定 WRITE 为 RELAX，只改指定 FADD 的 fence。 [WRITE placement 实测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_normal_order_current_02/summary/order_comparison.csv) · [Normal WRITE 开关](../ep/src/urma_transport.cpp#L641-L680)

## 3. 已确认的瓶颈证据

| 已验证项 | 具体证据 | 可下的结论 |
| --- | --- | --- |
| **204 tail FADD 的 fence 有净代价** | 同内核单因素 A/B 追回 **344.39 μs**，两组反向配对方向一致。 | 这是目前有实测因果支持的部分成本。 [A/B](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) |
| **剩余差距与双向跨机负载相关** | 仅把 202→204 的远端 token 从 **4076 减到 2046**，204→202 保持 **4080**。verbs **7467.04→7379.88 μs**，URMA **8136.33→7515.99 μs**；差距 **669.30→136.11 μs**，缩小 **533.19 μs**。另一独立匹配实验仅减少 204 的本地 token，差距只缩小 **9.19 μs**。 | 定点减远端负载有明显效果。干预同时影响 WRITE 字节数和通知节奏，现阶段可确认的是负载敏感性。 [路由计数](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/routing.csv) · [7168 控制结果](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/controls.csv) · [本地减载对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_matched_relief_01/summary/comparison.csv) |
| **等待在选中请求的 CQE 可读前已经累积** | 204 被选中的大 WRITE 从提交到 SDK 交付中位 **2793.87 μs**，CQE 可读后到交付的逐请求上界中位数仅 **4.44 μs**、最大 **7.78 μs**。 | 原始观察支持在该批目标请求中，CPU 晚读已可读 CQE 解释不了毫秒级等待。该组只采 9 次调用中四个 Proxy 的指定 WRITE/FADD，有归档身份缺项；不能推广成每条请求或两后端差距的占比。 [原始事件复核](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md#2-慢请求的等待发生在哪里) |
| **该配置下可排除等 head 腾远端环空间** | 24 SM→12 通道。每通道最多 `ceil(4096/12)=342` 个输入 token，对一个远端最多写一份。每个远端接收环 **512 槽**，head 初始为 0，最大可能 tail 索引为 **341**，进不了 `tail_idx - head >= 512` 的等待条件。 | head 仍可争用共享资源。此处排除的是本配置下远端 token 环满导致后续 WRITE 停发。 [通道切分](../ep/include/ep_utils.cuh#L1068-L1075) · [512 槽设置](../ep/bench/test_internode.py#L191-L233) · [发送端等空间条件](../ep/src/internode.cu#L878-L918) · [head/tail 清零](../ep/src/internode.cu#L1954-L1968) |
| **两项软件干预没有追回差距** | 两端每 FIFO 软件在途额度 **8→32**，两配对 BF16 分别 **+1.659%／+0.271%**。URMA 将提交从 `lane-mixed` 改为 `writes-first`，两配对 **+0.033%／−0.124%**。 | 已测试的扩窗和 WRITE/FADD 分阶段提交均没有稳定收益，交接后无需再扫同一参数。 [扩窗数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_credit32_01/summary/decision.csv) · [提交组织数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_writes_first_batch_01/summary/decision.csv) |

**结案边界。** 已有分段探针显著移动了原来的后端差距，或编译探针本身改变无采集对照，不能作为关键路径分解。不能把历史 WRITE→FADD 完成间隔和 GPU 跨角色包络相加。当前报告在保留证据的同时，将剩余差距留作未闭合项。 [同流计时验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_stream_01/summary/decision.json) · [Receiver 验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_waits_02/summary/decision.json)

## 4. 后续试验及运行脚本

### 优先运行同一窗口的基线和双向微测

最新成功的是 **c0/c0**，两端均为 `udmac0d1e2`。128-token 短测只验证了这个环境能够走通。202 在该次短测的 BF16 Dispatch 为 **2150.02 μs**，仅 2 个有效样本，使用旧 4096-token 数据前，先在新设备组合上重新取得正式基线。若当前 boot 和构建仍是成功短测所用组合，可直接做正式预检。 [最新设备和短测结果](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/urma_c0_smoke_03)

在两端拉取 `codex/urma-normal-handoff` 后进入仓库根目录。沿用成功短测的内核、MACA 和私有 UMDK 配套环境。202 设置 `RANK=0; IFACE=enp33s0; export URMA_DIAG_GPU_PCI=0000:26:00.0`。204 设置 `RANK=1; IFACE=enp34s0f5u1u4; export URMA_DIAG_GPU_PCI=0000:21:00.0`。两端用同一个新的 `JOB`。如果机器上的目录有变化，用 `URMA_DIAG_HOME`、`URMA_DIAG_PYTHON`、`URMA_DIAG_LIBRARY_DIR`、`URMA_DIAG_INCLUDE_DIR` 和 `MACA_PATH` 指定账户目录、MetaX Python、私有库、私有头文件和 MACA。使用历史构建时，可用 `--urma-build`、`--verbs-build` 指向各节点实际通过验证的目录。 [默认环境路径](../test/reference_events/run_same_kernel_gap.sh#L4-L16)

```bash
JOB=urma_handoff_duplex_01
RUN=test/reference_events/run_same_kernel_gap.sh
COMMON=(--study write --urma-device-plan same --job "$JOB" --node-rank "$RANK" --ifname "$IFACE")

# 仅在缺少配套构建或源码已变化时，取消下面两行的注释再运行。
# COMMON+=(--urma-build "$PWD/.handoff-build/$JOB/urma" --verbs-build "$PWD/.handoff-build/$JOB/verbs")
# bash "$RUN" "${COMMON[@]}" --action setup --gid-index 3

# 仅在当前 boot、构建或设备发生变化时，先验证 128-token URMA
bash "$RUN" "${COMMON[@]}" --action run --part smoke

# 两端分别预检，均通过后启动正式对照
bash "$RUN" "${COMMON[@]}" --dispatch-anchor --action check --gid-index 3
bash "$RUN" "${COMMON[@]}" --dispatch-anchor --action run --gid-index 3
```

`same` 在此入口固定两端为 c0。历史的 c1/c0 配方使用 `--urma-device-plan 202c1-204c0`，不要与新结果混在同一个任务。verbs 使用脚本按 rank 给出的 HCA，202 为 `rocep161s0f0`、204 为 `rocep40s0f0`，如设备变化可用 `--hca` 覆盖。只取得一个后端窗口时，两个正式命令都追加 `--part urma` 或都追加 `--part rdma`。合并时要求同一任务名、每台主机同一 boot、配套构建和 CPU 放置。202 先启动，204 在握手超时前跟上，端口 `34500–34519`。 [主运行脚本](../test/reference_events/run_same_kernel_gap.sh)

预检成功提示 `SAME_KERNEL_WRITE_CHECK_PASSED`，正式完成提示 `SAME_KERNEL_WRITE_RUN_PASSED`。两端提供完整的 `test/reference_events/results/$JOB/`，含各轮原始样本、校验、模块/设备身份和 console。每个后端有完整 Dispatch 前后基线和三轮微测。URMA 的 Dispatch 基线用 `peer-tail-off`，微测没有 GPU `Tail` 角色，使用 `peer-off` 测 204 取消数据原子 fence 的固定批次。微测每轮含大/小两种 WRITE 大小，各做纯 WRITE 与 WRITE+FADD，20 次预热、50 次计时、49 个有效样本。以本机历时取双端 max，绝对时钟不跨节点相减。 [计划选择](../test/reference_events/run_same_kernel_gap.sh#L224-L250)

```bash
python3 tools/reference_events/summarize_duplex_write.py \
  --root "test/reference_events/results/$JOB" \
  --output "test/reference_events/results/$JOB/summary" \
  --require-dispatch-anchor --urma-device-plan same
```

先看 `decision.json` 和 `dispatch_anchors.csv` 的环境、CV、漂移与后端差额，再看 `comparison.csv` 的纯 WRITE 差、混合差及两种差的差值。完整 Dispatch 要求前后配对均值漂移 ≤3%、单端及配对 CV ≤5%、前后后端差额变化 ≤100 μs。微测每点三轮 P50 跨度 ≤5%，三轮方向一致且效应超过轮间波动后选下一步。历史差额 **619–669 μs** 是旧设备组合的参考，当前一轮用自身前后基线判读。 [汇总脚本](../tools/reference_events/summarize_duplex_write.py)

| 同一轮的结果 | 下一步与验收 |
| --- | --- |
| 纯 WRITE 已稳定拉开 | 只追加固定尺寸、固定地址布局的单向／双向对照，判断差距是否依赖双向并发。诊断只在复现差距的大小做；当前通知微测强制双向，单向混合点需另实现。 |
| 纯 WRITE 接近，加入 FADD 后才拉开 | 在同一通道选真正影响输出的 WRITE/FADD 对，区分远端 GPU 看到 tail/epoch 晚、发送端 CQE 生成或读取晚。固定批次的 FADD 增量含额外 CQE 与提交，记录每个边界才能继续归因。 |
| 两组微测都接近，完整 Dispatch 仍有稳定差距 | 先把 `cached_notify` 与主 kernel 用低扰动观测分开。若准备慢，只拆 QUIET 和两次 BARRIER。若主 kernel 慢，从最晚通道的元数据有效、末批 tail/epoch 到最终输出关联。现有观测器尚未通过扰动门槛，需经前后无采集对照验收后再使用结果。 |
| 完整基线未复现，或本次漂移超门槛 | 保留新环境下的功能与底层读数，核对设备、boot、库和构建，再决定是否继续复现历史回退。 |

### 可选复现和恢复入口

- **重新量化 204 tail-off 收益。** 只有在需要复核当前设备组合上的优化时，用 `run_same_kernel_gap.sh --study gap --urma-device-plan same --action run --job <新任务> --node-rank "$RANK" --ifname "$IFACE"`。它按 verbs pre → URMA 全开、tail-off、tail-off、全开 → verbs post 运行。汇总执行 `python3 tools/reference_events/summarize_same_kernel_gap.py --root <任务目录> --output <新目录> --urma-device-plan same`。 [运行脚本](../test/reference_events/run_same_kernel_gap.sh) · [A/B 汇总](../tools/reference_events/summarize_same_kernel_gap.py)
- **如果 RC 再次失败。** 同步保留应用报错与内核增量。已有脱离 GPU/UCCL 的 64 B 主机内存单 jetty RC 复现记录。需要验证一次明确环境变更时，在两端设置 `URMA_HOST_RC_DEVICE_PLAN=same URMA_PERFTEST_BIN=/tmp/urma_perftest_custom` 后，按 202 监听、204 连接的顺序运行 `bash test/reference_events/urma_host_rc.sh "$RANK" <同名新任务>`。默认端口 34540，须使用与私有库匹配的 perftest。两端都输出 WRITE 时延且 `perftest_rc=0` 后，才恢复 128-token 短测。 [无 GPU 控制脚本](../test/reference_events/urma_host_rc.sh) · [原始复现与启动次序](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_duplex_write_host_rc_02/status_report.md)

## 5. 代码、测试与原始资料

| 内容 | 接手位置 |
| --- | --- |
| 通用 GPU 协议、Normal kernel、Python 接口 | [GPU 算子入口](../ep/include/uccl_ibgda.cuh) · [Normal kernel](../ep/src/internode.cu) · [C++ 接口](../ep/src/uccl_ep.cc) · [Python Buffer](../ep/bench/buffer.py) |
| verbs 和 URMA 生产后端 | [后端分流、提交与回收](../ep/src/proxy.cpp) · [原生 verbs](../ep/src/rdma.cpp) · [URMA 传输](../ep/src/urma_transport.cpp) · [模式和开关](../ep/include/urma_mode.hpp) |
| 正式试验 | [双端调度](../test/reference_events/run_same_kernel_gap.sh) · [URMA driver](../test/urma_mode_parity/driver.py) · [verbs driver](../test/verbs_baseline/driver.py) · [原生微测](../ep/src/urma_micro.cpp) · [verbs 微测](../ep/src/verbs_write_micro.cpp) |
| 归档原件 | [原始工作分支快照 `cbd7c640`](https://github.com/LUOQIHuang/uccl/tree/cbd7c640) · [最近成功短测](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/urma_c0_smoke_03) |

交接分支保留生产代码、可复现的执行和汇总脚本、验证用测试数据及关键证据。大型重复日志按原始提交固定链接，阅读旧试验资料时也可在独立目录打开原始 Git 快照。

```bash
git worktree add --detach ../uccl-urma-archive cbd7c640
```
