# Normal 模式的 URMA 与 verbs 源码对照

**已证实的回退来源是 204 发送侧 tail FADD 的 fence。** 同内核 A/B 中，仅关这一个 fence，完整 BF16 Dispatch 从 **8467.83 μs** 降至 **8123.43 μs**，追回 **344.39 μs**。相对 verbs 的 **7504.01 μs** 仍有 **619.42 μs（8.25%）** 差距。剩余差距对双向远端负载敏感。源码另确认两处边界：**本轮远端 token 接收环不会因等 head 回传而满**，而计时中的 **QUIET 和跨机 BARRIER** 确实有后端差异，需要和主 kernel 的数据推进区分。 [同内核 fence A/B](results/normal_same_kernel_gap_01/summary/gap.json)

## 审阅对象和计时边界

对照对象为 `normal_payload_width_01` 实际使用的两个 MetaX Normal 构建。202 和 204 两端的 verbs 与 URMA 清单各记录 **103 个相同的源码哈希**，清单中 UCCL 编译开关仅 `USE_URMA` 不同。两端归档的 benchmark 在统一换行后也一致，运行在同一内核且同一轮实验中每台机器的 boot ID 一致。两边均使用 FIFO 和每 FIFO 8 个软件在途名额。URMA 这轮用 `lane-mixed`、`completion=all`、按序回收和 RELAX WRITE，202 的数据 FADD fence 全开，204 只关 tail fence。verbs 后端为原生 RC + DMA-BUF。 [URMA 构建](results/normal_payload_width_01/urma_pre/node0/build_manifest.json) · [verbs 构建](results/normal_payload_width_01/rdma_pre/node0/module_manifest.json) · [202 运行配置](results/normal_payload_width_01/urma_pre/node0/normal/runtime.json) · [204 运行配置](results/normal_payload_width_01/urma_pre/node1/normal/runtime.json)

| Normal 入口 | 实际执行及计时范围 |
| --- | --- |
| Layout 与首次 Dispatch | Layout kernel 在本地生成路由和计数。未缓存的 Dispatch 运行 `notify_dispatch` 交换每个 rank 和 expert 的 token 数，取得接收数量后启动主 kernel。首次通知包括 **2 次 QUIET、3 次跨机 BARRIER**。后续计时复用这一步生成的 handle。 [Layout 调用](../../ep/src/uccl_ep.cc#L624-L699) · [首次通知调用](../../ep/src/uccl_ep.cc#L1035-L1134) · [元数据交换](../../ep/src/internode.cu#L167-L272) · [第三次 BARRIER](../../ep/src/internode.cu#L386-L391) |
| 已缓存 BF16 Dispatch | benchmark 将 `x`、`handle`、`config` 一起传给 `buffer.dispatch`。通信流先运行 `cached_notify`，然后运行主 `dispatch` kernel。调用流上的事件包住整个调用，因此 API 耗时含准备及流衔接。计时器自身的 `dist.barrier()` 在事件外。路由的 top-k 为 8，缓存调用未附带 top-k 张量，跨机 payload 不携带这些张量。 [归档 benchmark](results/normal_payload_width_01/urma_pre/node0/normal.py#L447-L485) · [PyTorch 计时边界](event_runtime.py#L89-L129) · [C++ 调用](../../ep/src/uccl_ep.cc#L1177-L1244) |
| Normal Combine | `cached_notify` 执行跨机准备和接收索引整理，主 kernel 走本地归约、按 chunk WRITE、tail 通知、等待预期 tail、归约写出及 head 反馈。跨机算子仍由同一 Proxy 后端执行。后期两个后端的 Combine 都出现约 133 ms 的数量级变化，本文的性能归因限于 Dispatch。 [C++ 调用](../../ep/src/uccl_ep.cc#L1288-L1338) · [Combine 准备](../../ep/src/internode.cu#L1972-L2020) · [Combine 发送](../../ep/src/internode.cu#L2991-L3037) · [Combine 接收和反馈](../../ep/src/internode.cu#L3090-L3215) · [Combine 口径复核](COMBINE_BASELINE_AUDIT_20261124.zh-CN.md) |

选中 URMA 时，Proxy 初始化完成 URMA transport 后直接返回，跳过 verbs 初始化。运行中的 CQE 轮询、命令提交和屏障也进入对应后端。这里确认的是 UCCL Normal 的跨机操作。进程组初始化及 benchmark 自身的进程组通信有单独路径。 [Proxy 初始化](../../ep/src/proxy.cpp#L372-L512) · [完成轮询选择](../../ep/src/proxy.cpp#L885-L900) · [提交选择](../../ep/src/proxy.cpp#L1603-L1616)

## Normal 算子的实现和调用位置

| GPU 侧入口 | 实测 verbs 后端 | 实测 URMA 后端 |
| --- | --- | --- |
| `nvshmemi_ibgda_put_nbi_warp<true>` 发布 `CmdType::WRITE` | `IBV_WR_RDMA_WRITE`，按 FIFO 对应的 RC 数据 QP 提交到对端 DMA-BUF MR。跨 MR 分段时，最后一条子 WR 产生该逻辑命令的 CQE。 | `URMA_OPC_WRITE`，按 FIFO 对应的数据 jetty 提交到对端显存 segment，本轮设置 `RELAX`。GPU 侧共用 Normal 的 4 B 对齐偏移编码。 [GPU 命令](../../ep/include/uccl_ibgda.cuh#L26-L85) · [verbs WRITE](../../ep/src/rdma.cpp#L1890-L2027) · [URMA WRITE](../../ep/src/urma_transport.cpp#L641-L680) |
| `nvshmemi_ibgda_amo_nonfetch_add<true>` 对远端发布 `CmdType::ATOMIC` | 原生 `IBV_WR_ATOMIC_FETCH_AND_ADD`，按 FIFO 选 QP，置 `IBV_SEND_SIGNALED`，此处无显式 `IBV_SEND_FENCE`。verbs 代码另有根据设备能力选用的原子模拟分支。 | `URMA_OPC_FADD`，按 FIFO 选数据 jetty，目标为对端 GPU 的原子计数区。使用 64 位加法、`STRONG` 和逐请求 fence；204 的 `tail-off` 只关数据 `Tail` 的 fence。两后端都把旧值写入发送端主机 scratch，GPU 调用方不消费该返回值。同 rank 直接走 GPU `atomicAdd`。 [GPU ATOMIC](../../ep/include/uccl_ibgda.cuh#L179-L220) · [verbs 原子与分支](../../ep/src/rdma.cpp#L3628-L3704) · [URMA 角色解码](../../ep/src/proxy.cpp#L1376-L1386) · [URMA FADD](../../ep/src/urma_transport.cpp#L681-L705) |
| `nvshmem_sync_with_same_gpu_idx` 发布 `CmdType::BARRIER` | 每 rank 的 GPU 只向 Proxy 0 发布一条。对照运行中 204→202 报到、202→204 放行走零字节 `WRITE_WITH_IMM`，对端 Proxy 从接收 CQE 取得控制消息。 | GPU 同样只向 Proxy 0 发布一条。控制 jetty 0 向对端主机内存的到达或放行字执行 `STRONG + fence FADD`。对端 Proxy 读取本机字判断条件。该 FADD 属于 `Kind::Barrier`，不受数据 `Tail` 的 fence 开关控制。代码中的 `barrier_block` 另做节点内 GPU 同步。 [GPU BARRIER](../../ep/include/uccl_ibgda.cuh#L389-L438) · [verbs 控制发送](../../ep/src/proxy.cpp#L2066-L2116) · [verbs 控制接收](../../ep/src/rdma.cpp#L2573-L2615) · [URMA 屏障流程](../../ep/src/proxy.cpp#L2229-L2303) · [控制 jetty 选择](../../ep/src/urma_transport.cpp#L815-L826) · [节点内屏障](../../ep/include/ep_utils.cuh#L1030-L1066) |

Normal 的跨机主 kernel 使用上述算子的顺序如下。

| 程序位置 | 实际调用和等待条件 |
| --- | --- |
| 首次及缓存 **Dispatch 主 kernel** | 每条逻辑通道先 WRITE token 计数和前缀到对端元数据区。1 GPU/节点时为 **16 B**，对端等四个元数据字变为负数。随后每批发布 **payload WRITE → 同 FIFO 的 tail FADD**，tail 增加该批 token 数。接收 GPU 先等 tail，再判断 token epoch 并转发。消费进度达到条件后从 **`channel_id + num_channels`** 发 head FADD。旧打点里的首次 WRITE 是首个 **payload** WRITE，前面的元数据 WRITE 已发布。 [元数据发送](../../ep/src/internode.cu#L738-L811) · [元数据等待](../../ep/src/internode.cu#L1252-L1288) · [首次 payload 标记与 tail](../../ep/src/internode.cu#L1155-L1235) · [接收检查](../../ep/src/internode.cu#L1353-L1448) · [head 反馈](../../ep/src/internode.cu#L1581-L1609) |
| **Combine 主 kernel** | 本地逐批归约后发布 **结果 WRITE → 同 FIFO 的 tail FADD**。目标为 token 的原始来源节点。接收 GPU 用 Dispatch handle 中的索引等待预期 tail，随后读结果并归约输出。MetaX 分支经接收侧协调逻辑发 head FADD。该读取路径没有 Dispatch 的 token epoch 检查。两个主 kernel 的 tail 都传 `NormalAtomicRole::Tail`，所以相同的进程级 `tail-off` 会作用于 **Dispatch 和 Combine**。 [Combine 发送](../../ep/src/internode.cu#L2893-L3043) · [MetaX head 反馈](../../ep/src/internode.cu#L3058-L3113) · [按 tail 等待和读取输出](../../ep/src/internode.cu#L3115-L3160) |

实测 non-EFA Normal 把 payload WRITE 和 tail FADD 发布成独立命令，**GPU 顺序发布、远端看到 tail、发送端 Proxy 取得 CQE**是不同的观测边界。URMA 的数据 FADD 角色、`place_order`、fence 和 CQE 策略也各自独立。本轮 `completion=all`，WRITE 与 FADD 各自请求完成记录。Dispatch 的 fence 优化实测收益不能直接套到 Combine；评估 Combine 的 tail-off 时需要单独核对输出正确性和时延。另一个诊断边界是 Normal 的 Combine WRITE 和 head/tail 调用同样将 `is_combine` 传为 `false`，按该命令位分类的 Proxy 计数不能区分两个 Normal 主 kernel，应按 benchmark 的调用窗口区分。 [独立命令](../../ep/src/internode.cu#L1185-L1233) · [完成策略](../../ep/src/urma_transport.cpp#L655-L690) · [策略分支](../../ep/src/urma_transport.cpp#L707-L731) · [Proxy 诊断分类](../../ep/src/proxy.cpp#L1346-L1357)

## 共同流程和真正不同的部分

```text
缓存准备        QUIET → 跨机屏障 → 清零元数据和计数器 → 跨机屏障
                                                         ↓
主 kernel       发送 GPU 打包并发布 WRITE 和同 FIFO 的 tail FADD
                                                         ↓
                Proxy → verbs RC QP 或 URMA RC jetty → 远端 GPU 显存
                              ↓                         ↓
                本端拿 CQE 后按序回收软件在途名额        远端 GPU 看到 tail，再检查 token epoch
                                                        ↓
                                          转发、写出结果，并通过独立 FIFO 返还 head
```

### 缓存准备中的 QUIET 和 BARRIER

| 操作 | verbs | URMA |
| --- | --- | --- |
| 一次 QUIET | GPU 每 Proxy 发一条，共 **4 条**。CPU helper 连续看到三次空 CQ 后给 QUIET 记 ACK。FIFO 仍按序回收，QUIET 须到其 FIFO 队首才会被 pop。 | GPU 每 FIFO 发一条，共 **32 条**，等这些命令全部被 pop。Proxy 提交这轮数据后，将自己跟踪的数据及控制 WR 排空，再给 QUIET 记 ACK。 |
| 每次跨机 BARRIER | GPU 只向 **Proxy 0** 发布一条命令。204→202 报到、202→204 放行，控制 QP 发送零字节 `IBV_WR_RDMA_WRITE_WITH_IMM`，对端用接收 CQE 处理消息。 | GPU 同样只向 **Proxy 0** 发布。Proxy 排空已跟踪请求后推进屏障，报到和放行走控制 jetty，向对端注册的主机内存计数器执行 **STRONG + fence 的 FADD**。Proxy 读取本机计数器决定何时放行。204 的 tail-off 不改变这个控制 FADD。 |

以上是一次缓存准备内 **1 次 QUIET、2 次 BARRIER**。控制 FADD 与主 kernel 的 tail/head FADD 使用不同的端点和目标内存。历史 URMA CPU `QUIET` 累计最大约 **1.07 μs**，只覆盖 CPU 执行。历史通信流事件观察到 `cached_notify` 差 **150.33 μs**、主 kernel 差 **301.71 μs**，但打点使整体后端差距从 **588.67 μs** 变为 **448.48 μs**，变化 **140.19 μs**，超出 **100 μs** 验收线。这两项只用于指导边界选点，不能作为无打点基线的分摊。 [GPU 调用顺序](../../ep/src/internode.cu#L1927-L1977) · [QUIET/BARRIER 发布和等待](../../ep/include/uccl_ibgda.cuh#L326-L438) · [verbs QUIET](../../ep/src/proxy.cpp#L1748-L1790) · [verbs 控制消息](../../ep/src/proxy.cpp#L2066-L2116) · [URMA 排空](../../ep/src/proxy.cpp#L1468-L1483) · [URMA 屏障推进](../../ep/src/proxy.cpp#L2229-L2303) · [QUIET 历史观测](../normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md) · [通信流观测](results/normal_same_kernel_stream_01/summary/comparison.csv) · [扰动判定](results/normal_same_kernel_stream_01/summary/decision.json)

### 主 kernel 的数据与完成路径

| 环节 | verbs | URMA | 对性能定位的意义 |
| --- | --- | --- | --- |
| GPU 发布 | BF16 数据按同样的 chunk 和 token 布局发布 WRITE，尾部另发 tail FADD | 非 EFA Normal 下走同一实现，URMA 构建的诊断标记使用零 atomic offset，仍由独立 tail 命令通知 | 历史同形态事件计数为每端 144 WRITE、252 FADD，两后端一致。差距没有体现为额外的数据 WR 数量。 [发布代码](../../ep/src/internode.cu#L1151-L1235) · [命令计数](BACKEND_IMPLEMENTATION_AUDIT_20261125.zh-CN.md#1-先排除几种容易误判的解释) |
| Proxy 取走与回收 | 每条 FIFO 最多 8 个软件在途命令。普通数据命令被 Proxy 取走时就 pop，收到完成后才按 FIFO 顺序归还在途名额。WRITE 和独立 FADD 都计名额。 | 使用同一套在途和顺序回收逻辑。另有每 Proxy 1024 个物理在途 WR 的软件上限。这组每 Proxy 8 条 FIFO × 8 个名额最多接纳 64 个普通数据命令，数据路径上的 1024 上限远高于正常在途规模。 | 旧数据看到的是软件额度因队首完成晚而用尽。用来传命令的 FIFO 槽、Proxy 在途名额、远端 GPU 存 token 的环是三个不同资源。 [FIFO 收取](../../ep/src/proxy.cpp#L1004-L1078) · [顺序回收](../../ep/src/proxy.cpp#L925-L959) · [URMA 物理 WR 上限](../../ep/src/proxy.cpp#L1324-L1367) |
| Proxy 提交 | 先提交各 QP 的数据 WRITE，再提交独立 FADD | 默认按 jetty 组成链，可在一次 SDK 提交中混合 WRITE 和 FADD | URMA 改为分 WRITE/FADD 两阶段提交的配对变化仅 +0.033% / −0.124%，降低了应用层组链方式作为主因的优先级。 [verbs 提交](../../ep/src/proxy.cpp#L1706-L1728) · [URMA 组链](../../ep/src/urma_transport.cpp#L792-L842) · [实测](results/urma_writes_first_batch_01/ANALYSIS.zh-CN.md) |
| GPU 数据通路 | DMA-BUF MR，WR 携带 IOVA 与 key，RoCE RC QP 的 MTU 取端口配置 | GPU segment 标记 `is_gpu_seg=1`，远端导入 `NOMAP` / `NON_CACHEABLE`，有 MVA 时优先使用。传输走 UB RC jetty | 两边均预注册显存。与每批数据相关的是设备在已注册映射上访问显存的方式、并发 DMA 服务和链路推进。该 verbs 实测端口 MTU 为 1024 B。当前数据缺少对应 UB 的有效分包和双向带宽对照。 [verbs 注册](../../ep/src/rdma.cpp#L700-L730) · [URMA 注册](../../ep/src/urma_transport.cpp#L407-L433) · [远端地址](../../ep/src/urma_transport.cpp#L161-L167) · [URMA 导入](../../ep/src/urma_transport.cpp#L555-L565) · [verbs 端口](results/normal_payload_width_01/rdma_pre/node0/ibv_devinfo.txt) |
| tail/head FADD | 原生 `IBV_WR_ATOMIC_FETCH_AND_ADD`，代码显式设置 `IBV_SEND_SIGNALED`。连接配置 `max_rd_atomic=1` | `URMA_OPC_FADD` 使用 STRONG，Normal WRITE 默认 RELAX。已测优化为只关 204 tail fence，204 head 和 202 两类仍带 fence | 既有 A/B 证实顺序约束有可追回成本。RDMA RC 仍有自身的顺序和资源约束，源码中的 flag 不足以推断两套设备内部原子并发或排队行为等价。 [verbs FADD](../../ep/src/rdma.cpp#L3630-L3655) · [verbs RC 配置](../../ep/src/rdma.cpp#L1512-L1527) · [URMA flags](../../ep/src/urma_transport.cpp#L665-L696) · [fence 同内核 A/B](results/normal_same_kernel_gap_01/summary/gap.json) |
| 完成与通知 | 正常数据用普通 WRITE，原生 FADD 的旧值返回本端 host scratch。WRITE 最后一条子 WR 和 FADD 各有 CQE，软件按 WR ID 回收。 | 本端 FADD 旧值返回按 WR 分配的 host scratch。测试使用全部完成记录，SDK 每次最多取 16 条，可连续 drain，再将 slot/generation 还原为 WR ID。 | 本端 CQE 影响软件名额回收。远端 GPU 看的是 tail 和 token epoch，两者可独立向前推进。旧值写回、CQE 可读和 Proxy 取得 CQE 是不同事件。 [verbs 数据 WRITE](../../ep/src/rdma.cpp#L1968-L2027) · [verbs FADD 返回位置](../../ep/src/rdma.cpp#L3627-L3655) · [URMA FADD 返回位置](../../ep/src/urma_transport.cpp#L681-L705) · [URMA 轮询](../../ep/src/urma_transport.cpp#L880-L937) · [远端检查](../../ep/src/internode.cu#L1353-L1448) |

历史现象中，204 被选中的慢 WRITE 从提交到 SDK 交付约 2794 μs，但 CQE 已可读到交付的上界中位数仅 4.44 μs。两端把每 FIFO 的软件窗口从 8 改为 32，完整 BF16 Dispatch 两个配对分别慢 1.659% 和 0.271%。额外阻挡 204 第 6 块约 302 μs 的干预，也未显著拖慢 202。应用层排队、回收和远端可见性仍然需要区分，其中已有证据最弱的是“CPU 很晚才读到已可读的 CQE”和“扩软件窗口就能补回差距”。 [CQE 可读性](../normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md) · [8→32 对照](results/urma_credit32_01/ANALYSIS.zh-CN.md) · [第 6 块干预](../normal_chunk_gate/results/normal_chunk6_gate_01/summary/decision.json)

### 排除远端 token 环满导致的 head 反压

实测每节点 4096 个输入 token，24 SM 分成 12 个逻辑 channel。GPU 按源 token 序号切分，每 channel 最多 `ceil(4096 / 12) = 342` 个输入 token。同一个输入 token 对同一远端节点最多写入一份。每 channel 对每个来源的远端接收环为 **512 个 token 槽**，配置中发送 chunk 为 32，接收容量为 512，按 32 对齐后仍为 512。准备会把 head/tail 清零。即使 head 一次也未更新，发送端最后一个可能的 tail 索引为 **341**，达不到 `tail_idx - head >= 512` 的等待条件。此结论适用于这组 4096 tokens、24 SM、512 槽的 Dispatch，包括双向全量和减载点。 [实测参数](results/normal_payload_width_01/urma_pre/node0/normal/bench.log#L409-L417) · [接收环配置](results/normal_payload_width_01/urma_pre/node0/normal.py#L223-L233) · [chunk 配置注入](results/normal_payload_width_01/urma_pre/node0/normal.py#L461-L470) · [对齐规则](../../ep/include/ep_config.hpp#L32-L58) · [按 channel 切分](../../ep/include/ep_utils.cuh#L1068-L1075) · [ring 布局](../../ep/src/internode.cu#L628-L641) · [等待条件](../../ep/src/internode.cu#L878-L918) · [清零](../../ep/src/internode.cu#L1954-L1968)

head 请求仍会发出，仍使用本端设备、Proxy 和 CQ/JFC。它可能争用资源或被后续调用的 QUIET 等待。本轮数据发送因远端 token 环用尽而等待 head 的机制可以排除。这个结论不排除独立的 Proxy 软件名额等待。

## 为什么只减 202 的发流量也能缩短 202 的 Dispatch

7168 BF16 这组只改 202→204 的远端 token，由 **4076 减到 2046**。204→202 仍为 **4080**，两个后端的路由哈希一致。按两端同序号本地耗时的较大值统计。

| 7168 BF16 Dispatch | 双向全量 | 减少 202→204 | 耗时减少 |
| --- | ---: | ---: | ---: |
| verbs | 7467.04 μs | 7379.88 μs | 87.15 μs |
| URMA | 8136.33 μs | 7515.99 μs | 620.34 μs |
| URMA − verbs | 669.30 μs | 136.11 μs | **533.19 μs** |

减去大致等量的 204 本地 token 的另一次匹配对照只缩差 **9.19 μs**。3584 宽度的同类对照观测到 **139.08 μs** 缩差，但最高 CV 为 8.58%、前后漂移 178.18 μs，超过预定门槛。7168 结果证明剩余差距对跨机负载敏感。减载也改变了通知和反馈节奏，533 μs 是干预后缩小的整体差额。 [7168 路由](results/normal_payload_width_01/summary/hidden7168/routing.csv) · [7168 原始汇总](results/normal_payload_width_01/summary/hidden7168/controls.csv) · [宽度对照](results/normal_payload_width_01/summary/payload_interaction.csv) · [本地减载](results/normal_matched_relief_01/summary/comparison.csv)

代码给出了两条具体的耦合路径。

1. **两方向的显存和设备推进相互影响。** 202 发送时，设备从 202 的发送显存读数据，同时 204 的数据写入 202 的接收显存。把 202→204 减半，同时减少 202 本地设备读和 204 本地设备写。以该结果单独区分瓶颈在 202、204、GPU 映射还是链路还不够。 [WRITE 源和目标](../../ep/src/internode.cu#L1167-L1193)
2. **返回 head 用不同 FIFO，仍和本端 WRITE 共用 Proxy、完成队列和设备。** 数据和 tail 的逻辑键为 `channel_id`，head 为 `channel_id + 12`。映射为 `proxy = key % 4`、`ring = key / 4`。本端 WRITE/tail 使用每 Proxy 的 ring 0–2，反方向入站数据的 head 使用 ring 3–5，分别走对应的 QP 或 jetty。结合 342/512 的容量上界，剩下可验证的影响是共享资源竞争以及下一次准备阶段的排空。 [12 个逻辑 channel](../../ep/src/internode.cu#L590-L596) · [FIFO 映射](../../ep/include/uccl_ibgda.cuh#L35-L53) · [head 键](../../ep/src/internode.cu#L1585-L1609) · [URMA JFC 绑定](../../ep/src/urma_transport.cpp#L282-L313) · [verbs 共用 CQ](../../ep/src/rdma.cpp#L1197-L1251)

## 可复用的双向 WRITE 对照

历史首轮 202 的三轮 URMA 微测已通过。每方向每批 32 条等长 WRITE，地址低 12 位为零，每条 data lane 一条 WRITE，混合点同 lane 再加一条 FADD。以下为三轮单节点 P50 的中位数，单位 μs。计时覆盖本端提交至全部完成，和完整 Dispatch 的 API 延迟口径不同。 [历史原始记录](https://github.com/LUOQIHuang/uccl/tree/ab0c6d06/test/reference_events/results/normal_duplex_write_01)

| 每条 WRITE | 纯 WRITE，202 | WRITE + FADD，202 | 纯 WRITE 的三轮 P50 最大跨度 |
| --- | ---: | ---: | ---: |
| 459264 B | 1535.65 | 1502.80 | 1.01% |
| 229888 B | 740.87 | 743.06 | 2.44% |

两条大小来自 `num_bytes_per_token × 32`，含 token 元数据和对齐。它们在完整批次中的地址步长都满足 `stride % 4096 = 512`，微测把每条地址的低 12 位固定为零。该微测保留双向并发和可选的同 lane FADD。完整 Normal 还会持续发布多轮 WRITE，GPU 在线观察 tail 和 epoch，并执行 head 反馈。历史单侧 P50 只用于了解量级，早期部分轮次也存在长尾，verbs 同任务对照仍欠缺。 [WRITE 大小计算](../../ep/src/internode.cu#L1167-L1177) · [微测点位](../urma_mode_parity/normal_notify_support.py#L10-L21) · [URMA 微测循环](../../ep/src/urma_micro.cpp#L139-L173) · [verbs 微测循环](../../ep/src/verbs_write_micro.cpp#L137-L162)

## 环境恢复后按结果选择下一步

- **大包纯 WRITE 已稳定拉开差距。** 下一步只做同尺寸、同地址布局的单向与双向对照，区分单方向 GPU/链路服务能力与双向竞争。保留各端每批完成和载荷吞吐。
- **纯 WRITE 接近，加入 FADD 后差距才打开。** 聚焦同 lane WRITE→tail FADD 的设备顺序、返值和 CQE 可读性，并检查哪个阶段的延迟随大包负载增加。
- **两组都接近。** 优先区分 `cached_notify` 和主 kernel，使用已有同流事件探针与无打点基线验证扰动。准备偏慢时缩到 GPU 发出 QUIET、QUIET/上一轮排空完成、两次 BARRIER 完成。主 kernel 偏慢时锁定最后完成的通道，追最后一批数据从 WRITE 提交到远端看到 tail、token epoch 有效再到输出完成。既有同流探针未通过扰动门槛，需先满足验收再量化时延。

先完成已有[双向 WRITE/FADD 对照](DUPLEX_WRITE.zh-CN.md#两端执行正式微测)即可选出上述分支。当前为离线源码和归档数据复核。源码读到了实际加载的用户态库调用和完成观测层。归档中仍缺与运行模块匹配的 UDMA 内核源码及私有 provider 源码，设备内部分包、DMA 调度、FADD 排序执行与 CQE 生成的具体时延也缺乏匹配观测，暂不能给剩余 619 μs 逐项定量。 [驱动及 provider 源码核对](MATCHING_SOURCES_01_ANALYSIS.zh-CN.md)
