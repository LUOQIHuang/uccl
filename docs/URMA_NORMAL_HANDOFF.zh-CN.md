# UCCL-EP URMA Normal 技术交接

> **新服务器进展**　[Normal Dispatch 性能优化阶段总结](URMA_NORMAL_DISPATCH.zh-CN.md) 记录了 guard4 的源码、分段计时与功能验证。双机各一卡时，BF16、FP8 独立 Dispatch 时延较同轮 URMA 原版分别降低 4.31%、4.58%。下文的 202/204 数据和试验计划保留为旧服务器记录。

**旧服务器交接结论。** 在同内核、同工作负载的 BF16 Dispatch 对照中，204 发送侧只关闭 tail FADD 的 fence，完整调用从 **8467.83 μs 降到 8123.43 μs**，实际追回 **344.39 μs（4.07%）**。verbs 为 **7504.01 μs**，优化后仍慢 **619.42 μs（8.25%）**。双向流量干预证实剩余差距随跨机负载变化，现有观测尚不足以把这 619.42 μs 分给 DMA、设备排队、FADD 或准备阶段。最新环境已在两端均用 `udmac0d1e2` 跑通 128-token URMA 短测，4096-token 同设备组合的正式性能对照待跑。 [同内核 A/B 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) · [最新 202 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node0/normal/status.json) · [最新 204 短测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/urma_c0_smoke_03/urma_smoke/node1/normal/status.json)

- [算子实现与实验数据](#1-算子实现与实验数据)
- [Normal 实现与优化前后数据](#2-normal-实现与优化前后数据)
  - [如何发现并验证优化点](#如何发现并验证优化点)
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

接收 GPU 达到 tail 与数据有效条件后即可消费。发送端通过 SDK 取得 CQE 后，Proxy 才能按序归还软件在途名额。修改后端时应验证同一 FIFO 内 WRITE 与通知的对应关系、接收侧数据可见性以及回收顺序。

### 算子实验记录

完整调用中，WRITE 的最新有效打点见第 3 节，tail FADD 的 fence 效果见第 2 节同内核 A/B。缓存准备阶段每端观测到的控制命令为 verbs **4 QUIET + 2 BARRIER**、URMA **32 QUIET + 2 BARRIER**。纯 WRITE 与 WRITE+FADD 的双后端隔离对照仍待补齐，QUIET 和 BARRIER 暂无已验收的独立双后端时延。 [控制计数核对](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/BACKEND_IMPLEMENTATION_AUDIT_20261125.zh-CN.md#3-新确认的重要差异quiet数量和完成条件)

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

### 如何发现并验证优化点

1. **配对 WRITE 与 tail FADD，找到完成间隔的异常。** 在 204 发送端，按同一 Proxy、FIFO 和端点，把每批 payload WRITE 与对应的 tail FADD 关联起来。历史对照每个后端各 **1,188 对**。CPU 从取得 WRITE 完成记录到取得对应 FADD 完成记录，verbs 的中位数为 **4.18 μs**，URMA 为 **659.75 μs**。这些 FADD 都在 CPU 看到 WRITE 完成之前提交，排除了 Proxy 等 WRITE 完成才提交 FADD 的解释。两后端当时使用不同内核，这组间隔用于选择验证对象。 [请求配对与计时边界](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/fadd_path/WRITE_FADD_PROGRESS.zh-CN.md#2-严格配对-write-和通知找到增量较大的区间)
2. **对比源码，单独改 fence。** URMA 的数据 FADD 同时使用 `STRONG` placement 与 fence。fence 给当前请求的发送附加了前序 READ／原子请求的完成条件。实测的原生 verbs FADD 路径设置 `IBV_SEND_SIGNALED`，未显式设置 `IBV_SEND_FENCE`。由此选定 fence 位做单因素对照，并保留 WRITE 的 `RELAX` 和 FADD 的 `STRONG`。 [URMA FADD 标志](../ep/src/urma_transport.cpp#L681-L705) · [verbs FADD 标志](../ep/src/rdma.cpp#L3628-L3704)
3. **先验证数据 FADD fence 的成本，再缩小到 tail。** 关闭探针，仅关闭 204 的全部 Normal 数据 FADD fence，完整 BF16 Dispatch 的两组反向配对均变快，平均节省 **277.52 μs（3.43%）**。随后加上 tail/head 角色区分，把改动缩到 **204 发送侧的 tail 通知**，再做下方的同内核 A/B。该轮验证的是最终改动对整次 Dispatch 的净效果。 [首轮 fence A/B](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/fadd_path/WRITE_FADD_PROGRESS.zh-CN.md#4-从实现差异干预-fadd-fence首次得到完整调用收益) · [角色区分实现](https://github.com/LUOQIHuang/uccl/commit/30939c8c)

两条完成记录之间的间隔包含设备推进、完成发布与本端发现。优化收益以完整 Dispatch 的 A/B 为准，前序请求的设备内部等待仍未完全分解。

### 优化做了什么

当 **204 的 Normal 数据 FADD 角色为 `Tail`** 时，`tail-off` 清除该请求的 fence 位。202 仍全开，204 的 Head 与控制 BARRIER 仍带 fence，数据 FADD 仍是 STRONG。配置也保持 WRITE RELAX、全部完成记录、每 FIFO 8 个名额和 `lane-mixed`，因此本次 A/B 测的是这一项约束。实现从 GPU 的 `NormalAtomicRole::Tail` 经 Proxy 解码传给 `UrmaTransport::prepare`。此开关在**两个 Normal 主 kernel**都生效。有限功能测试通过，生产默认仍为 on。若要启用到默认配置，应单独验证 Combine 输出、连续缓冲区复用及环回条件。 [角色定义](../ep/include/normal_atomic_role.hpp) · [开关解析](../ep/include/urma_mode.hpp#L29-L45) · [204 生效计划](../test/urma_mode_parity/driver.py#L232-L254) · [实际 fence 位](../ep/src/urma_transport.cpp#L681-L705) · [Combine Tail 调用](../ep/src/internode.cu#L3025-L3043)

### 性能前后对照

最新完成的优化 A/B 使用同内核 `6.6.0-gdr_f00955680_diag`，202/204 各一张 MetaX C500，4096 tokens/rank，hidden=7168，experts=256，top-k=8，SM24，NVL chunk 4，BF16 Dispatch chunk 32。口径为每次取两端本地 CUDA Event 时延的较大值再平均，5 次预热、10 次采样、丢首个。URMA 使用 202 c1 / 204 c0 设备组合。 [运行条件](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/SAME_KERNEL_GAP.zh-CN.md) · [配对样本](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/paired_calls.csv)

| BF16 Dispatch | 两端配对均值 | 对 verbs 差距 |
| --- | ---: | ---: |
| verbs + DMA-BUF | **7504.01 μs** | 基准 |
| URMA，全开 fence | **8467.83 μs** | **+963.81 μs / +12.84%** |
| URMA，204 仅 tail-off | **8123.43 μs** | **+619.42 μs / +8.25%** |

两组反向配对分别节省 **399.50／289.28 μs**，收回原差距的 **35.73%**。通过验收的优化收益限于 BF16 Dispatch。FP8 和 Combine 暂无稳定的优化收益结论。 [tail-off 原始汇总](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json)

### 模式适配与显存注册

| 工作 | 已验证结果与代码入口 |
| --- | --- |
| **Normal／LL 分流** | LL 每 Proxy 对每远端使用单数据端点，默认 WRITE STRONG，FADD STRONG 及原有 fence。LL Dispatch 以 token 粒度写入并向计数槽通知，Combine 写回结果并递增对应通知，Normal 的 tail-off 开关在 LL 不生效。benchmark 默认 **128 tokens/rank**。 [模式与原子值](../ep/include/urma_mode.hpp#L71-L89) · [LL Dispatch WRITE](../ep/src/internode_ll.cu#L289-L308) · [LL Dispatch FADD](../ep/src/internode_ll.cu#L427-L473) · [LL Combine](../ep/src/internode_ll.cu#L1032-L1140) · [默认参数](../ep/bench/test_low_latency.py#L584-L599) |
| **GPU 显存注册修复** | GPU atomic segment 使用满足注册页对齐的 fine-grained 视图，同时保留原始分配的所有权，两端 Normal 和 LL 正确性均通过。 [对齐修复](https://github.com/LUOQIHuang/uccl/commit/90f1c905) · [对齐分配](../ep/src/uccl_proxy.cpp#L15-L44) · [释放所有权](../ep/src/urma_transport.cpp#L343-L371) · [注册检查](../ep/src/urma_transport.cpp#L464-L479) · [两端验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/urma_mode_parity/results/urma_mode_v2_03/ANALYSIS.zh-CN.md) |

## 3. 已确认的瓶颈证据

### Normal Dispatch 分阶段打点

`normal_blockers_04` 是通过验收的最新 URMA 局部打点。它关联同一条挡路请求的 FIFO 队首身份、实际消费的 CQ 位置和名额回收。开启探针后，202／204 的整次 Dispatch 分别变化 **+0.20%／+0.47%**，通过 5% 门槛。 [采集控制](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/summary/controls.csv) · [FIFO 探针](../test/normal_completion/overlay.py#L160-L177) · [CQ 消费位置回查](../tools/reference_events/review_blocker_cq.py#L33-L70)

| Normal BF16 Dispatch 阶段 | 已有证据 | 瓶颈判断 |
| --- | --- | --- |
| **1. GPU 准备首批数据 → 发布首个 WRITE** | 历史同窗观测中，202 端 verbs **401.17 μs**、URMA **421.52 μs**，相差约 **20 μs**。两后端当时使用不同内核，结果用于确定排查优先级。 [历史观测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_progress_20261116/coverage_means.csv) | **排查优先级低。** 现有读数未显示首批准备是主要瓶颈。 |
| **2. GPU 准备并发布后续 WRITE／FADD** | 204 第 6 块出现长等待时，命令已经在 FIFO。其他批次的准备与发布时间缺少通过验收的双后端对照。 [阻塞实测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/ANALYSIS.zh-CN.md) | **尚未证实。** 第 6 块已观测的等待发生在发布之后。 |
| **3. 命令已在 FIFO → Proxy 取走并提交** | 204 最晚被取走的第 6 块 **9/9 次**遇到窗口满，队首为同通道第 2 条 WRITE。满窗等待下界中位数为 **677.32 μs**。 [逐调用记录](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/shared_cq_review/latest_full_intervals.csv) | **确认局部阻塞。** 将第 6 块再延后约 **302 μs** 后，202 的完整 Dispatch 在两组配对中分别变化 **+5.49／−18.09 μs**，未观察到稳定传导。 [定点延后对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_chunk_gate/README.zh-CN.md) |
| **4. 前序请求提交 → CQE 可读 → SDK 取到 → 名额回收** | 队首 WRITE 的 CQE 不可读下界中位数为 **671.90 μs**，至少占上述 9 次累计满窗等待的 **99.16%**。CQE 可读→SDK 取到的上界中位数为 **4.47 μs**，SDK 取到→归还名额的中位数为 **0.37 μs**。 [完成与回收实测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/normal_completion/results/normal_blockers_04/ANALYSIS.zh-CN.md) | **确认该批请求主要等在 CQE 可读前。** 设备排队、传输和完成记录生成的各自耗时仍未区分。 |
| **5. 接收 GPU 看到 tail／有效 token → 转发并写出** | 已打点到 tail 检查、epoch 检查和最终输出，接收探针改变了原有的后端时延差。 [接收端打点验收](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_receive_01/summary/decision.json) | **尚未判定。** 缺少通过扰动验收的同口径对照。 |

第 3、4 段观测的是同一次阻塞。第 3 段记录后续命令等名额，第 4 段定位前序 WRITE 何时释放名额。两个数有重叠，整体回退中有多少来自这条链仍待验证。

### 双向跨机负载对照

在最新通过稳定性验收的 hidden=7168 对照中，只将 **202→204** 的远端 token 从 **4076 降到 2046**，反向保持 **4080**。同内核 BF16 Dispatch 的双端配对均值如下。 [路由核对](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168/routing.csv) · [对照数据与验收](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/normal_payload_width_01/summary/hidden7168)

| 跨机负载 | verbs | URMA | URMA − verbs |
| --- | ---: | ---: | ---: |
| 完整双向负载 | 7467.04 μs | 8136.33 μs | 669.30 μs |
| 仅减少 202→204 远端 token | 7379.88 μs | 7515.99 μs | 136.11 μs |

差距缩小 **533.19 μs**。另一组有匹配本地减载的完整对照里，只减少 204 的本地 token，差距缩小 **9.19 μs**。这些结果确认了跨机负载对回退的影响。远端减载同时改变 WRITE 字节数、FADD 通知及接收工作量，下一步用第 4 节的纯 WRITE 和 WRITE+FADD 对照区分。 [匹配本地减载对照](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_matched_relief_01/summary/decision.json)

## 4. 后续试验及运行脚本

**新服务器复测入口**见 [双机各选一张 GPU 的 Normal 与算子测试](../test/server_retest/README.md)。按本机 GPU、PCI 地址、网卡和 SDK 配置。该入口的独立数据算子包含 GPU 发令和同 FIFO 的 QUIET 确认，与下表按整批 CQE 取齐计时的微测口径不同。

### 接手后需新增的测试

两项测试均待实现。第 1 项单向和双向都使用**并发 WRITE**。沿用每个发送端 **4 个 worker × 8 条通道，每批 32 条 WRITE**。单向只有一端发送，双向两端各发 32 条。WRITE+FADD 组在每条通道按 WRITE→对应 FADD 的顺序提交，CPU 无需在提交 FADD 前等待 WRITE 的完成记录。

| 顺序 | 新增测试 | 具体怎么测 | 结果怎么用 |
| --- | --- | --- | --- |
| **1. 隔离发送方向与 FADD 的影响** | 给固定批次微测新增单向模式，形成 **单向／双向 × 纯 WRITE／WRITE+FADD** 四组对照。 | 两后端保持相同的 WRITE 大小、地址布局、每端批次数和在途数。比较方向时，保持被测端发送量不变，只在双向组加入反向流量。记录本端从提交到整批 CQE 取齐的耗时。 | 纯 WRITE 就拉开差距，优先查数据搬运与完成路径。加入 FADD 才拉开，优先查通知路径。隔离微测均未拉开，就追完整 Dispatch 的最后完成通道。 |
| **2. 验证候选等待是否拖慢整次 Dispatch** | 在完整 Dispatch 中，对第 1 项选出的环节做定点观测和单因素干预。 | 关联同一批数据的发送请求、接收端 tail／token 可见和最终输出。先验收打点扰动，再只改变一个候选因素，同时记录最晚通道的输出与完整调用时延。 | 最晚通道提前输出、完整调用的后端差距也稳定缩小后，用缩小的幅度量化追回的时延。若只观察到局部等待缩短，结论限于该局部区间。 |

### 现有基线和双向微测脚本

当前确认可用的 URMA 设备组合为 **c0/c0**（两端均为 `udmac0d1e2`），已通过双端 128-token 正确性短测。4096-token 正式性能对照需在这套设备组合上先取得基线。同内核实测使用 `6.6.0-gdr_f00955680_diag`，两种后端均已在该内核跑通。实验环境提供匹配的私有 UMDK 库及头文件、MetaX Python/Torch、MACA/KMD 和 UB 配置。构建的 `manifest.json`、运行的 `preflight.json` 和模块 SHA 用于核对身份。 [URMA 短测](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/urma_c0_smoke_03) · [诊断内核 verbs 验收](https://github.com/LUOQIHuang/uccl/tree/cbd7c640/test/reference_events/results/verbs_same_kernel_01)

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

### 原始资料与离线复算

旧实验、原始日志和历史运行手册从固定提交查阅，LL 打点参考保存在独立分支。运行旧脚本时使用原始快照的目录结构。 [实验归档](https://github.com/LUOQIHuang/uccl/tree/cbd7c640) · [LL 打点参考](https://github.com/LUOQIHuang/uccl/tree/940f7c7b/reference/f00955680_ll28_maca39_build_a3)

下面是无需双机即可复核的两项主要结果。 [原始工作分支快照](https://github.com/LUOQIHuang/uccl/tree/cbd7c640)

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
