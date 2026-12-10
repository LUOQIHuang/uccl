# UCCL-EP URMA Normal 技术交接

**交接结论。** 在同内核、同工作负载的 BF16 Dispatch 对照中，204 发送侧只关闭 tail FADD 的 fence，完整调用从 **8467.83 μs 降到 8123.43 μs**，实际追回 **344.39 μs（4.07%）**。verbs 为 **7504.01 μs**，优化后仍慢 **619.42 μs（8.25%）**。双向流量干预证实剩余差距随跨机负载变化，现有观测尚不足以把这 619.42 μs 分给 DMA、设备排队、FADD 或准备阶段。最新环境已在两端均用 `udmac0d1e2` 跑通 128-token URMA 短测，4096-token 同设备组合的正式性能对照待跑。 [同内核 A/B 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) · [最新 202 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node0/normal/status.json) · [最新 204 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node1/normal/status.json)

- [算子实现与实验数据](#1-算子实现与实验数据)
- [Normal 实现与优化前后数据](#2-normal-实现与优化前后数据)
- [已确认的瓶颈证据](#3-已确认的瓶颈证据)
  - [Normal Dispatch 分阶段打点](#normal-dispatch-分阶段打点)
- [后续试验及运行脚本](#4-后续试验及运行脚本)
- [代码、测试与原始资料](#5-代码测试与原始资料)

**接手顺序。** 先从第 2 节沿 `test_internode.py → Buffer → internode.cu → Proxy → transport` 读一遍。改动涉及搬运、通知或回收时，先跑第 5 节的 CPU 检查，再用第 4 节在双机完成预检、128-token 正确性和正式对照。202 与 204 在 Normal 中都发送也都接收，节点号始终指观测所在的本机。LL 兼容性和历史数据入口列在第 2、5 节。

## 1. 算子实现与实验数据

本文的「原版」指实测的 **non-EFA 原生 verbs + DMA-BUF**。最可靠的后端对照来自同一份源码分别构建的 `USE_URMA=0` 和 `USE_URMA=1`。两端较新的构建清单逐项比对，103 个源码哈希一致，记录的编译开关只有 `USE_URMA` 不同。URMA 由 `UCCL_EP_TRANSPORT=urma` 在运行时选择，初始化完成 URMA transport 后跳过 verbs 初始化，后续提交和完成轮询进入相应后端。PyTorch 进程组、MCCL 和 TCP 引导属于单独的通信路径。 [verbs 构建清单](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/rdma_pre/node0/module_manifest.json) · [URMA 构建清单](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/urma_pre/node0/build_manifest.json) · [后端选择](../ep/include/ep_backend.hpp#L9-L23) · [Proxy 初始化](../ep/src/proxy.cpp#L372-L512) · [轮询分支](../ep/src/proxy.cpp#L885-L900) · [提交分支](../ep/src/proxy.cpp#L1603-L1616)

| 算子与 GPU 入口 | verbs 实测实现 | URMA 实测实现 |
| --- | --- | --- |
| **WRITE** · `nvshmemi_ibgda_put_nbi_warp<true>`。GPU 发布目标 rank、源/目标偏移和长度；Normal 的 FIFO 偏移按 4 B 对齐编码。 | Proxy 解码偏移，按 FIFO 选择 RC 数据 QP，经 `ibv_post_send` 提交 `IBV_WR_RDMA_WRITE`。GPU 缓冲区用 DMA-BUF MR。跨 MR 边界时可拆成子 WR，最后一条产生逻辑 WRITE 的完成记录。 | 按 FIFO 选择数据 jetty，组链交给 `urma_post_jetty_send_wr`。使用 `URMA_OPC_WRITE`，Normal 默认 `RELAX`。GPU 缓冲区用 URMA segment；对端导入使用 `NOMAP`，可用时取导入的 MVA，加数据偏移。 [GPU 命令](../ep/include/uccl_ibgda.cuh#L26-L85) · [verbs WRITE](../ep/src/rdma.cpp#L1904-L2027) · [DMA-BUF 注册](../ep/src/rdma.cpp#L700-L730) · [URMA GPU segment](../ep/src/urma_transport.cpp#L407-L433) · [导入](../ep/src/urma_transport.cpp#L555-L565) · [MVA 地址](../ep/src/urma_transport.cpp#L161-L167) · [URMA WR](../ep/src/urma_transport.cpp#L641-L680) |
| **ATOMIC／FADD** · `nvshmemi_ibgda_amo_nonfetch_add<true>`。跨机发布 `CmdType::ATOMIC`，在 Normal 携带 `Tail` 或 `Head`；同 rank 直接执行 GPU `atomicAdd`。 | 实测原生路径按 FIFO 选择数据 QP，发 `IBV_WR_ATOMIC_FETCH_AND_ADD`，显式设 `IBV_SEND_SIGNALED`。该路径没有显式设置 `IBV_SEND_FENCE`。设备能力不足时有模拟分支，本组未执行。 | 发 64 位 `URMA_OPC_FADD`，`STRONG`，按请求和角色选择 fence。WRITE 和对应 tail FADD 进同 FIFO 和数据 jetty。两边的数据 FADD 都更新对端 GPU 计数器，旧值回写**发送端主机**缓冲区，GPU 调用方不消费旧值。 [GPU 原子入口](../ep/include/uccl_ibgda.cuh#L179-L220) · [verbs QP 选择](../ep/src/rdma.cpp#L3507-L3549) · [verbs 原子](../ep/src/rdma.cpp#L3628-L3704) · [URMA 角色解码](../ep/src/proxy.cpp#L1376-L1386) · [URMA FADD](../ep/src/urma_transport.cpp#L681-L705) |
| **跨机 BARRIER** · `nvshmem_sync_with_same_gpu_idx`。每 rank 一次向 Proxy 0 发一条控制命令。 | 双节点中 204 向 202 报到，202 向 204 放行。控制 QP 发零字节 `IBV_WR_RDMA_WRITE_WITH_IMM`，对端处理带 immediate 的接收 CQE。 | Proxy 排空其跟踪的在途 WR，用控制 jetty 0 对对端已注册的**主机内存**报到/放行计数器发 `STRONG + fence` FADD，对端 Proxy 读本机计数器解锁。GPU 上的 `barrier_block` 是另外的节点内同步。 [GPU 屏障](../ep/include/uccl_ibgda.cuh#L389-L438) · [verbs 控制消息](../ep/src/proxy.cpp#L2066-L2116) · [verbs 接收](../ep/src/rdma.cpp#L2573-L2615) · [URMA 屏障](../ep/src/proxy.cpp#L2229-L2303) · [控制 jetty](../ep/src/urma_transport.cpp#L815-L826) · [节点内屏障](../ep/include/ep_utils.cuh#L1030-L1066) |
| **QUIET** · `nvshmemi_ibgda_quiet`。GPU 发控制命令并等 FIFO 确认，供缓冲区复用。 | 每 Proxy 选一条 FIFO，共 **4 条**。CPU helper 连续三次空 CQ 后记 ACK，所选 FIFO 仍按序回收。该 helper 本身没有真实在途计数检查。 | 每 Proxy 的每条 FIFO 都发，共 **32 条**。各命令排在本 FIFO 旧命令之后，Proxy 轮询真实在途 WR 到零，再记 ACK。GPU 等所有 FIFO 确认。QUIET 是本地 GPU→Proxy 命令。 [GPU 发布](../ep/include/uccl_ibgda.cuh#L326-L385) · [verbs QUIET](../ep/src/proxy.cpp#L1748-L1790) · [URMA 在途计数](../ep/src/proxy.cpp#L1300-L1339) · [URMA QUIET](../ep/src/proxy.cpp#L1468-L1483) · [FIFO 回收](../ep/src/proxy.cpp#L925-L959) |

URMA 的 `place_order`、`fence` 和完成顺序是独立设置。按公开接口说明，fence 约束前序 READ/atomic 完成与当前请求的发送，STRONG placement 约束有排序标记的事务执行。当前配置 `completion=all` 为 WRITE 与 FADD 分别请求本端完成记录。在程序里还要区分三个时间点，即**远端 GPU 看到 tail／数据、FADD 旧值回写可读、发送端 CPU 通过 SDK 取得 CQE**。这三点可以在不同时间发生。 [URMA API 说明](https://docs.openeuler.org/zh/docs/24.03_LTS_SP3/unifiedbus/unifiedbus/urma/URMA%20API%20Guide.ch.html) · [完成位及可选合并策略](../ep/src/urma_transport.cpp#L655-L731) · [URMA 完成解析](../ep/src/urma_transport.cpp#L880-L938)

接收 GPU 达到 tail 与数据有效条件后即可消费，发送端的 SDK CQE 另用于释放软件在途名额。在同一 FIFO 中保留 WRITE 与通知的对应关系、GPU 数据可见条件以及回收顺序，是修改后端时的三项验证点。历史 tail-off 下，204 的 WRITE→FADD 两个 SDK 完成观测间隔中位数由 **446.19 μs 变为 0 μs**，FADD 返回槽已可读到 SDK 取得完成仍约 **351–356 μs**。两个完成可在同一轮 poll 返回，局部间隔不能用来直接估计完整 Dispatch 收益。 [返回槽与完成边界](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/fadd_path/WRITE_FADD_PROGRESS.zh-CN.md)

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

设备端申请的发送队列深度为 **2048**，URMA JFC 和相应 verbs CQ 的申请深度为 **4096**。前述 8 是软件命令上限，数据 WRITE 和通知都占名额。正式完整调用由 runner 禁用 Proxy 应用层绑核，双向微测则每端明确绑定 4 个 worker，并核对两后端在同一节点的放置。 [线程与深度常量](../ep/include/common.hpp#L63-L82) · [URMA 队列](../ep/src/urma_transport.cpp#L269-L315) · [verbs CQ](../ep/src/rdma.cpp#L1065-L1092) · [URMA benchmark 环境](../test/urma_mode_parity/driver.py#L230-L250) · [微测核对](../tools/reference_events/summarize_duplex_write.py#L28-L37)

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

### 模式适配与历史版本

| 工作 | 已验证结果与代码入口 |
| --- | --- |
| **Normal／LL 分流** | LL 每 Proxy 对每远端使用单数据端点，默认 WRITE STRONG，FADD STRONG 及原有 fence。LL Dispatch 以 token 粒度写入并向计数槽通知，Combine 写回结果并递增对应通知，Normal 的 tail-off 开关在 LL 不生效。benchmark 默认 **128 tokens/rank**。 [模式与原子值](../ep/include/urma_mode.hpp#L71-L89) · [LL Dispatch WRITE](../ep/src/internode_ll.cu#L289-L308) · [LL Dispatch FADD](../ep/src/internode_ll.cu#L427-L473) · [LL Combine](../ep/src/internode_ll.cu#L1032-L1140) · [默认参数](../ep/bench/test_low_latency.py#L584-L599) |
| **GPU 显存注册修复** | v2_01/v2_02 遇到 GPU atomic segment 注册失败。v2_03 使用满足注册页对齐的 fine-grained 视图，同时保留原始分配的所有权，两端 Normal 和 LL 正确性均通过。此次修复覆盖已复现的注册故障。 [对齐修复](https://github.com/LUOQIHuang/uccl/commit/90f1c905) · [对齐分配](../ep/src/uccl_proxy.cpp#L15-L44) · [释放所有权](../ep/src/urma_transport.cpp#L343-L371) · [注册检查](../ep/src/urma_transport.cpp#L464-L479) · [两端验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_mode_v2_03/ANALYSIS.zh-CN.md) |
| **早期版本对照** | 204 BF16 Dispatch，私有旧 URMA **7.4452 ms**、v2_03 **8.5632 ms**，为异版本描述性对照。另一组历史 202 的 LL 无 hook 全调用，verbs **2.009 ms**、URMA **21.151 ms**，构建和内核不同，仅有 202 样本。历史私有版本、带 hook 的 SEND/RECV 分段与这组 LL 全调用属于不同口径。上面的 **4.07%** 只以同轮全开 fence 为基线。 [v2_03 与旧私有版](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_mode_v2_03/ANALYSIS.zh-CN.md) · [LL 无 hook 基线](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_phase_v1/ANALYSIS.zh-CN.md) |

## 3. 已确认的瓶颈证据

| 已验证项 | 具体证据 | 可下的结论 |
| --- | --- | --- |
| **204 tail FADD 的 fence 有净代价** | 同内核单因素 A/B 追回 **344.39 μs**，两组反向配对方向一致。 | 这是目前有实测因果支持的部分成本。 [A/B](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) |
| **剩余差距与双向跨机负载相关** | 仅把 202→204 的远端 token 从 **4076 减到 2046**，204→202 保持 **4080**。verbs **7467.04→7379.88 μs**，URMA **8136.33→7515.99 μs**；差距 **669.30→136.11 μs**，缩小 **533.19 μs**。另一独立匹配实验仅减少 204 的本地 token，差距只缩小 **9.19 μs**。 | 干预同时影响 WRITE 字节数、接收工作量和通知节奏。hidden=3584 的窄负载对照未通过稳定门槛，结论限于通过验收的 7168 点。 [路由计数](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/routing.csv) · [载荷宽度验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/decision.json) · [7168 控制结果](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/controls.csv) · [本地减载对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_matched_relief_01/summary/comparison.csv) |
| **URMA 局部阻塞落在前序 WRITE 的 CQE 可读前** | 204 最晚被取走的第 6 块，9/9 次被同通道第 2 条 WRITE 占住队首。窗口满、其 CQE 仍不可读的等待下界中位数 **671.90 μs**。 | 后续定点干预未观察到这一位置的额外等待传到整体结束时间。细分数字见下节。 [阻塞实测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/ANALYSIS.zh-CN.md) |
| **该配置下可排除等 head 腾远端环空间** | 24 SM→12 通道。每通道最多 `ceil(4096/12)=342` 个输入 token，对一个远端最多写一份。每个远端接收环 **512 槽**，head 初始为 0，最大可能 tail 索引为 **341**，进不了 `tail_idx - head >= 512` 的等待条件。 | head 仍可争用共享资源。此处排除的是本配置下远端 token 环满导致后续 WRITE 停发。 [通道切分](../ep/include/ep_utils.cuh#L1068-L1075) · [512 槽设置](../ep/bench/test_internode.py#L191-L233) · [发送端等空间条件](../ep/src/internode.cu#L878-L918) · [head/tail 清零](../ep/src/internode.cu#L1954-L1968) |
| **两项软件干预没有追回差距** | 两端每 FIFO 软件在途额度 **8→32**，两配对 BF16 分别 **+1.659%／+0.271%**。URMA 将提交从 `lane-mixed` 改为 `writes-first`，两配对 **+0.033%／−0.124%**。 | 已测试的扩窗和 WRITE/FADD 分阶段提交均没有稳定收益，交接后无需再扫同一参数。 [扩窗数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_credit32_01/summary/decision.csv) · [提交组织数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_writes_first_batch_01/summary/decision.csv) |

### Normal Dispatch 分阶段打点

#### 11 月 26 日 · 追到实际挡住 FIFO 的 WRITE

在 `normal_blockers_04` 中，窗口满时只读检查下一条 FIFO 命令是否已到，并记录回收前的实际队首 WR。当 SDK 取到该 WR，按 Proxy、调用序号和 WR ID 找到实际消费的 CQ 位置，再回查该位置的 owner 位何时仍无效。直接探针原先只跟踪各 Proxy 的 ring 0。共享 JFC 快照为 204 找回了其余 8 个最慢通道的对应 CQE。开启采集相对前后控制，202 **+0.20%**、204 **+0.47%**，通过 5% 门槛。 [原始运行控制](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/summary/controls.csv) · [FIFO 探针注入](../test/normal_completion/overlay.py#L160-L177) · [消费位置回查](../tools/reference_events/review_blocker_cq.py#L33-L70)

| 每次最晚被收走的位置 | 确认已到 FIFO 且满窗 | 实际挡路的 WRITE | 满窗等待下界中位数 | CQE 不可读下界中位数 |
| --- | ---: | --- | ---: | ---: |
| 202 第 6 块 | 4/9 | 第 2 条 | 362.72 μs | 356.99 μs，覆盖 4/9 |
| 202 末块 | 0/9 | 未捕获 | 未覆盖 | 未覆盖 |
| 204 第 6 块 | 9/9 | 第 2 条 | 677.32 μs | **671.90 μs**，覆盖 9/9 |
| 204 末块 | 9/9 | 第 7 条 | 254.86 μs | 245.12 μs，仅覆盖 2/9 |

204 第 6 块这 9 次累计满窗等待中，**至少 99.16%** 的时间队首 CQE 仍不可读。该 CQE 一旦可读，SDK 取到的逐请求上界为 **4.18–7.05 μs**，上界中位 **4.47 μs**。SDK 取到后至名额回收的中位数为 **0.37 μs**。起点是 CPU 首次确认命令已到 FIFO，所以等待给的是下界。第三列表示本端实际占住名额的请求，设备执行开始和完成发布的精确时间仍缺。 [逐调用记录](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/shared_cq_review/latest_full_intervals.csv) · [汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/shared_cq_review/summary.csv)

**同一时间还拆了 FADD 的完成路径。** `normal_completion_01` 采了 204 的 36 条对应 tail FADD。逐请求界限的中位数为提交结束→发送端旧值槽可读 **2320.40–2324.61 μs**、旧值槽可读→CQE 可读 **481.52–490.14 μs**、CQE 可读→SDK 取到 **≤4.44 μs**。两条 CQE 可以同一次 poll 被取到。该采集的时延门槛通过，归档身份校验仍有缺项。这里的 FADD 属于固定抽样，与上表实际挡路的第 2 条 WRITE 来自不同实验。 [FADD 分界原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_completion_01/raw_review/fadd_readability_summary.csv) · [采集口径及缺项](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md)

#### 11 月 27 日 · 同内核拆到 202 最后完成的接收通道

同内核 Receiver 时间线按每次调用实际最后结束的通道选样。下表为各端各自计时后取得的 202 均值，单位 μs。跨端只对应通道和样本，时间戳在本机相减。 [接收时间线实现与字段](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/SAME_KERNEL_RECEIVE.zh-CN.md) · [汇总实现](../tools/reference_events/summarize_receive_gap.py#L22-L58)

| 202 接收打点 | verbs | URMA | URMA − verbs |
| --- | ---: | ---: | ---: |
| 首次本地 payload WRITE 标记 → 开始本通道最后一批的 tail 检查 | 6461.69 | 6607.36 | +145.66 |
| 末批 tail 检查 → tail 可用 | 5.60 | 6.06 | +0.46 |
| tail 可用 → 开始检查最后一个 token 的 epoch | 160.05 | 166.88 | +6.83 |
| 最后一个 token 的 epoch 检查 → token 有效 | 4.07 | 4.05 | −0.02 |
| 最后 token 有效 → Receiver 输出完成 | 122.43 | 128.78 | +6.35 |

这组打点使完整 API 差额从 **+660.71 μs** 变到 **−211.37 μs**。末批成功检查和输出的读数可复核，整组无法用作原始后端差距的关键路径预算。 [分段数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_receive_01/summary/receive_comparison.csv) · [扰动验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_receive_01/summary/decision.json)

| 同期补点或干预 | 实测结果与结论 |
| --- | --- |
| **定点延后 204 第 6 块** | 两对实验实际延后 204 收取 **302.05／302.25 μs**。202 完整 Dispatch 分别变化 **+5.49／−18.09 μs**，未观察到稳定传导。前一节确认的局部队首阻塞成立，其对完整回退的贡献未量出。 [干预和结果](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_chunk_gate/README.zh-CN.md) |
| **verbs FIFO 对应位置** | 204 的探针扰动 **+0.16%**，第 6 块／末块的本端等待中位数 **158.29／478.21 μs**。同轮 202 探针扰动 **+10.48%**，整组判为不可用于双后端归因。verbs 观测止于 SDK 完成及回收，与 URMA owner 位的可读下界属于不同边界。 [等待明细](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/verbs_fifo/results/verbs_same_kernel_fifo_01/summary/summary.csv) · [探针控制](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/verbs_fifo/results/verbs_same_kernel_fifo_01/summary/controls.csv) |
| **通信流拆 cached_notify 和主 kernel** | 202 的 `cached_notify` 为 **646.91／797.24 μs**，主 Dispatch **6926.90／7228.62 μs**，均为 verbs／URMA。四个 CUDA Event 使整体差额移动 **140.19 μs**，超出 **100 μs** 门槛。 [注入位置](../test/reference_events/prepare_stream_timing.py#L90-L106) · [分段数字](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_stream_01/summary/comparison.csv) · [扰动验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_stream_01/summary/decision.json) |
| **全程 Receiver 等待计数** | 202 最晚通道拆了仅剩远端 token 时的 tail 查找 **6.21／6.16 μs**、本地和远端同时待处理时的 tail 查找 **466.34／479.95 μs**、epoch 轮询、NVL 转发空间和其他 Forwarder 活动。关闭采集时，诊断构建已把 API 差额移动 **432.64 μs**，所以这些以 GPU 标称时钟换算的数字只保留作参考。 [注入位置](../test/reference_events/prepare_stream_timing.py#L25-L71) · [等待明细](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_waits_02/summary/receiver_comparison.csv) · [构建扰动验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_waits_02/summary/decision.json) |

#### 11 月 28 日至 12 月 8 日 · 验证双向负载影响

降低 202→204 的跨机流量后，三组稳定对照的双端 Dispatch 差额分别缩小 **515.27、558.68、533.19 μs**。其中包含独立的 204 本地减载对照，后端差额仅缩小 **9.19 μs**。这决定了后续优先拆双向纯 WRITE 与 WRITE+FADD。12 月 1 日的隔离微测 URMA 通过 3 轮，verbs 首轮因共享指纹写入顺序失败，修复后尚未取得完整对照。12 月 8 日两端同选 `udmac0d1e2` 只验证了 128-token 短测。最新归档仍缺能把设备排队、远端执行和完成发布逐请求对起来的双后端数据。 [反向流量](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_reverse_load_02/summary/decision.json) · [同配置本地减载对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_matched_relief_01/summary/comparison.csv) · [7168 载荷宽度对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/decision.json) · [微测运行报告](https://github.com/LUOQIHuang/uccl/blob/ab0c6d06/test/reference_events/results/normal_duplex_write_01/status_report.md) · [指纹修复](https://github.com/LUOQIHuang/uccl/commit/32ab734f) · [12 月短测](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/urma_c0_smoke_03)

<details>
<summary>早期粗分与逐命令观测（含原始柱状图）</summary>

#### 整次调用内的观测区间

历史匹配组使用 4096 tokens/rank、BF16、chunk 32。两后端各用当时的内核，开启采集相对各自关闭采集的 BF16 时延变化均低于 1.6%。以下先在每端同一次调用内计算，再取 9 次有效调用的均值，单位 μs。此表与第 2 节的同内核、关闭采集的尾通知 A/B 使用不同批次。 [采集验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/BACKEND_MATCHED_ANALYSIS.zh-CN.md) · [逐窗数据](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/coverage_samples.csv) · [柱状图](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/01_dispatch_coverage.png)

| 节点与后端 | 首 token → 首次 WRITE 发布前 | 首次 WRITE 发布前 → 最后入站 token 有效 | 未单独测量的余量 | 同窗 Dispatch API |
| --- | ---: | ---: | ---: | ---: |
| 202 verbs | 401.17 | 6389.10 | 457.49 | 7247.76 |
| 202 URMA | 421.52 | 7110.29 | 626.52 | 8158.32 |
| **202 差值** | **+20.35** | **+721.19** | **+169.03** | **+910.56** |
| 204 verbs | 451.87 | 6020.27 | 457.86 | 6930.01 |
| 204 URMA | 445.26 | 5528.55 | 755.43 | 6729.24 |

首个 WRITE 是本机 GPU 即将发布的首个 **payload** WRITE，末入站 token 是本机 Forwarder 确认有效的最后一个对端 token。两个点都记录在同一台机器上。中间覆盖两端多通道的准备、发布、传输、通知和接收推进。余量由 API 减去前两段得到，无法归给某个阶段。202 的 **721.19 μs** 用来缩小排查范围。 [原始均值](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/coverage_means.csv) · [首 token](../ep/src/internode.cu#L929-L933) · [首次 WRITE](../ep/src/internode.cu#L1178-L1196) · [最后 token 可见](../ep/src/internode.cu#L1449-L1458) · [匹配汇总](../tools/reference_events/compare_matched.py)

#### 沿命令路径的细拆

| 打点区间 | 归档读数 | 代码与口径 |
| --- | --- | --- |
| GPU 继续准备、发布末块 | URMA 202／204。首次 WRITE 发布前 → 末块数据就绪 **1868／1886 μs**。末块 WRITE 及 tail FADD 发布 **16.84／20.04 μs**。 | GPU 边界 3、4。URMA 稀疏观测组，108 条通道记录取中位数。 [发布前](../ep/src/internode.cu#L1178-L1196) · [发布后](../ep/src/internode.cu#L1221-L1244) · [原始报告](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/README.zh-CN.md#第4步补边界发现命令已发布cpu却很晚才读到) |
| 末块已发布 → Proxy 收取 | 同组 URMA 202／204 为 **1922／3578 μs**。后续低扰动采集另用 CPU 首次确认命令已在 FIFO 为起点，验证了上表的第 6 块队首 WRITE 阻塞。 | GPU 发布事件与本端 CPU `collect`、`ack_slot` 关联。两轮的起点不同。 [FIFO 收取](../ep/src/proxy.cpp#L1004-L1078) · [边界汇总](../tools/reference_events/summarize_boundaries.py) · [实际阻塞复算](../tools/reference_events/review_blocker_cq.py) |
| Proxy 解码 → 准备 → 提交 | 历史 204 verbs／URMA，中位数依次为解码到准备 **3.02／3.22 μs**、准备到 SDK 开始 **0.47／0.56 μs**、SDK 调用 **0.70／0.75 μs**。 | 从 Proxy 已读到命令之后开始。 [准备记录](../ep/src/proxy.cpp#L1339-L1350) · [verbs SDK 打点](../ep/include/verbs_stage_diag.hpp#L19-L35) · [URMA SDK 打点](../ep/src/urma_transport.cpp#L747-L755) · [CPU 阶段对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/backend_matched_comparison_01/cpu_stage_comparison.csv) |
| 提交结束 → 本端完成观测 | 同期 204 大 WRITE 的 P50 **2082.37／1989.20 μs**、P95 **2289.92／3449.89 μs**。逐对关联 1188 个 WRITE/FADD 后，平均增量 **741.54 μs** 中，**153.87 μs** 出现在 WRITE 自身，**587.67 μs** 出现在两个 CQE 观测之间。 | P95 报告长尾。配对均值只在同一请求对内分解。各通道并行，不能将 587.67 μs 计入整体回退占比。 [URMA CQE](../ep/src/urma_transport.cpp#L904-L920) · [回收](../ep/src/proxy.cpp#L925-L959) · [完成长尾](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/backend_matched_comparison_01/cpu_completion_tails.csv) · [逐对汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/notify_pair_span_means.csv) |
| 接收 GPU 看 tail、epoch → 输出 | URMA 稀疏组 202／204 最后一次 tail 检查 **6.18／6.15 μs**，末 token 的 epoch 检查 **4.55／4.77 μs**。 | 只覆盖最后位置，前面各批 token 可重叠推进。 [tail、epoch](../ep/src/internode.cu#L1353-L1458) · [Forwarder 结束](../ep/src/internode.cu#L1555-L1563) · [Receiver 结束](../ep/src/internode.cu#L1819-L1827) |

</details>

## 4. 后续试验及运行脚本

### 优先运行同一窗口的基线和双向微测

最新成功的是 **c0/c0**，两端均为 `udmac0d1e2`。128-token 短测只验证了这个环境能够走通。202 在该次短测的 BF16 Dispatch 为 **2150.02 μs**，仅 2 个有效样本，使用旧 4096-token 数据前，先在新设备组合上重新取得正式基线。若当前 boot 和构建仍是成功短测所用组合，可直接做正式预检。 [最新设备和短测结果](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/urma_c0_smoke_03)

**内核和配套文件。** 原发行版内核 `6.6.0-145.3.34.165.oe2403sp3.aarch64` 已验证 verbs。该部署能枚举 UDMA，但未找到匹配的 MetaX GPU P2P bridge，PCIe Atomic Request 状态也未满足 URMA GPU 预检。诊断内核 `6.6.0-gdr_f00955680_diag` 上已分别跑通原生 verbs + DMA-BUF 和 URMA GPU，正式对照使用该内核。私有 UMDK 库及头文件、MetaX Python/Torch、MACA/KMD 和 UB 配置由实验环境提供。构建的 `manifest.json`、运行的 `preflight.json` 和实际模块 SHA 可核对身份。 [内核差异实测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/kernel_diag/kernel_env_01_analysis.zh-CN.md) · [诊断内核 verbs 验收](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/verbs_same_kernel_01) · [源码及扩展身份检查](../test/urma_mode_parity/support.py#L19-L51)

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

先看 `decision.json` 和 `dispatch_anchors.csv` 的环境、CV、漂移与后端差额，再看 `comparison.csv` 的纯 WRITE 差、混合差及两种差的差值。汇总会核对 URMA 微测与完整 Dispatch 的私有库清单。完整 Dispatch 要求前后配对均值漂移 ≤3%、单端及配对 CV ≤5%、前后后端差额变化 ≤100 μs。微测每点三轮 P50 跨度 ≤5%，三轮方向一致且效应超过轮间波动后选下一步。`runs.csv` 的 `tx_GBps` 用单端提交的 WRITE 字节数除以本端完成的计时窗口，配对行取双端本地历时较大值。它是有效发送吞吐，端口线速和完整 Dispatch 带宽另有口径。历史差额 **619–669 μs** 是旧设备组合的参考，当前一轮用自身前后基线判读。 [汇总脚本](../tools/reference_events/summarize_duplex_write.py)

| 同一轮的结果 | 下一步与验收 |
| --- | --- |
| 纯 WRITE 已稳定拉开 | 只追加固定尺寸、固定地址布局的单向／双向对照，判断差距是否依赖双向并发。诊断只在复现差距的大小做；当前通知微测强制双向，单向混合点需另实现。 |
| 纯 WRITE 接近，加入 FADD 后才拉开 | 在同一通道选真正影响输出的 WRITE/FADD 对，区分远端 GPU 看到 tail/epoch 晚、发送端 CQE 生成或读取晚。进一步拆设备内部，需要同一 WR 的执行开始、传输确认和 CQE 事件，能通过 jetty/WQE 序号关联请求。私有 provider 与驱动接口按实机 `srcversion` 核对。 [已归档的接口缺口](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/MATCHING_SOURCES_01_ANALYSIS.zh-CN.md) |
| 两组微测都接近，完整 Dispatch 仍有稳定差距 | 先把 `cached_notify` 与主 kernel 用低扰动观测分开。若准备慢，只拆 QUIET 和两次 BARRIER。若主 kernel 慢，从最晚通道的元数据有效、末批 tail/epoch 到最终输出关联。现有观测器尚未通过扰动门槛，需经前后无采集对照验收后再使用结果。 |
| 完整基线未复现，或本次漂移超门槛 | 保留新环境下的功能与底层读数，核对设备、boot、库和构建，再决定是否继续复现历史回退。 |

### 可选复现和恢复入口

- **重新量化 204 tail-off 收益。** 只有在需要复核当前设备组合上的优化时，用 `run_same_kernel_gap.sh --study gap --urma-device-plan same --action run --job <新任务> --node-rank "$RANK" --ifname "$IFACE"`。它按 verbs pre → URMA 全开、tail-off、tail-off、全开 → verbs post 运行。汇总执行 `python3 tools/reference_events/summarize_same_kernel_gap.py --root <任务目录> --output <新目录> --urma-device-plan same`。 [运行脚本](../test/reference_events/run_same_kernel_gap.sh) · [A/B 汇总](../tools/reference_events/summarize_same_kernel_gap.py)
- **如果 RC 再次失败。** 先比较两端 GPU/PCIe 状态、UDMA/EID、UB 服务和内核增量与成功快照。过去在 `urma_bind_jetty` 失败时，64 B 主机内存单 jetty RC 也复现了故障，当时测试数据尚未开始发送。验证环境变更时，在两端设置 `URMA_HOST_RC_DEVICE_PLAN=same URMA_PERFTEST_BIN=/tmp/urma_perftest_custom`，以 202 监听、204 连接的顺序运行 `bash test/reference_events/urma_host_rc.sh "$RANK" <同名新任务>`。默认端口 34540，使用与私有库匹配的 perftest。两端 `perftest_rc=0` 且输出 WRITE 时延后，再做 128-token 短测。 [无 GPU 控制脚本](../test/reference_events/urma_host_rc.sh) · [原始复现与启动次序](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_duplex_write_host_rc_02/status_report.md) · [UB 配置排查归档](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/URMA_QUICK_TRIAGE.zh-CN.md)

## 5. 代码、测试与原始资料

| 内容 | 接手位置 |
| --- | --- |
| 通用 GPU 协议、Normal kernel、Python 接口 | [GPU 算子入口](../ep/include/uccl_ibgda.cuh) · [Normal kernel](../ep/src/internode.cu) · [C++ 接口](../ep/src/uccl_ep.cc) · [Python Buffer](../ep/bench/buffer.py) |
| verbs 和 URMA 生产后端 | [后端分流、提交与回收](../ep/src/proxy.cpp) · [原生 verbs](../ep/src/rdma.cpp) · [URMA 传输](../ep/src/urma_transport.cpp) · [模式和开关](../ep/include/urma_mode.hpp) |
| 正式试验 | [双端调度](../test/reference_events/run_same_kernel_gap.sh) · [URMA driver](../test/urma_mode_parity/driver.py) · [verbs driver](../test/verbs_baseline/driver.py) · [原生微测](../ep/src/urma_micro.cpp) · [verbs 微测](../ep/src/verbs_write_micro.cpp) |
| 无 GPU 的代码检查 | `python3 -m unittest discover -s test/reference_events -p 'test_*.py'` 验证配置和汇总路径。Linux 上有 C++17 编译器和配套头文件时，再跑 `python3 ep/tests/run_urma_tests.py --sdk-include "$URMA_DIAG_INCLUDE_DIR"`，覆盖模式、注册所有权、提交、完成和 FIFO 等。 [C++ 测试入口](../ep/tests/run_urma_tests.py) |

### 历史实验索引

| 归档主题 | 保留的结论和入口 |
| --- | --- |
| 初始复测、绑核、调优与 tokens 扫描 | 旧 URMA 的 BF16 绑核收益不到 1%。verbs 64–4096 tokens 扫描有原始值，Dispatch 各点未全部通过稳定门槛，缺匹配 URMA 曲线。旧调优数据保留用于查询配置，当前用第 2 节固定配置。 [URMA 复测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/bench_results/urma_diag_home_01/ANALYSIS.zh-CN.md) · [verbs 复测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/bench_results/verbs_diag_home_01/ANALYSIS.zh-CN.md) · [tokens 扫描](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_tokens/results/normal_tokens_01/summary_verbs/REPORT.zh-CN.md) |
| 提交策略、队列窗口、完成合并和通知 | 缩窗、提前回收、合并 CQE、链内交替、串行/多队列及 FADD 返回值探针均有记录。它们涵盖哪些负载、哪些测量受到扰动，以及为何保留默认配置，可按归档账本核对，优先复用已有数据。 [全实验账本](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/NORMAL_REVIEW_20261123.zh-CN.md#4-大部分实验的证据账本) · [WRITE/FADD 专项](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/fadd_path/WRITE_FADD_PROGRESS.zh-CN.md) |
| LL 与已有打点 | 参考分支保留已运行的 LL GPU/CPU 打点和 SDK 头文件。交接分支的稀疏 Normal 事件按独立的采集扰动门槛判定。LL WRITE 顺序仍有单变量入口，默认 STRONG。 [参考分支源码位置](https://github.com/LUOQIHuang/uccl/tree/940f7c7b/reference/f00955680_ll28_maca39_build_a3) · [LL 顺序运行文档](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/ORDER_AB.zh-CN.md) · [Normal 事件入口](../test/reference_events/run.sh) |

交接分支保留生产代码、复现脚本、测试数据和关键证据。归档脚本按其原始目录结构运行，旧 runbook 里的相对路径也在原始快照下解析。下面是无需双机即可复核的两项主要结果。 [原始工作分支快照](https://github.com/LUOQIHuang/uccl/tree/cbd7c640)

```bash
python3 tools/reference_events/summarize_same_kernel_gap.py \
  --root test/reference_events/results/normal_same_kernel_gap_01 \
  --output /tmp/uccl-handoff-gap

git worktree add --detach ../uccl-urma-archive cbd7c640
(cd ../uccl-urma-archive && python3 tools/reference_events/review_blocker_cq.py \
  --root test/normal_completion/results/normal_blockers_04 \
  --output /tmp/uccl-handoff-blockers)
```

两条汇总命令各用一个尚未存在的输出目录。若本地浅克隆没有历史快照，先从项目远端补齐历史再建归档 worktree。
