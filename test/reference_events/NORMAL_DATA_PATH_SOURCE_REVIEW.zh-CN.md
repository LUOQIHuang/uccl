# Normal Dispatch 的 URMA 与 verbs 源码对照

**目前优先查双向 GPU WRITE 的持续推进，以及 WRITE 与 tail/head FADD 同时运行时的资源竞争。** 现有数据已把差距缩小到跨机流水线。双向纯 WRITE 的同口径后端对照仍缺 verbs 完整结果，因此还不能把剩余差距分摊到 GPU 显存访问、链路、通知或完成生成。

对照对象为实际用于 `normal_payload_width_01` 的 MetaX Normal BF16 构建。两后端清单中的 `internode.cu`、`uccl_ibgda.cuh`、`proxy.cpp`、`rdma.cpp`、`urma_transport.cpp`、`urma_mode.hpp` 哈希一致，并与当前工作区源码一致。URMA 构建的 `USE_URMA=1`，对照构建为 `USE_URMA=0` 的原生 verbs + DMA-BUF。自然语言中的“RDMA”在本文指这个实测 verbs 后端。 [URMA 构建清单](results/normal_payload_width_01/urma_pre/node0/build_manifest.json) · [verbs 构建清单](results/normal_payload_width_01/rdma_pre/node0/module_manifest.json)

## 共同流程和真正不同的部分

```text
发送 GPU 打包 token → FIFO 发布 WRITE → 同 FIFO 发布 tail FADD
                       │
                      Proxy → verbs RC QP 或 URMA RC jetty → 远端 GPU 显存
                       │                                       │
                       └─ 本端取得 CQE，回收软件在途名额         ├─ 接收 GPU 检查 tail 和 token epoch
                                                               └─ 消费后发送 head FADD，返还远端 ring 空间
```

| 环节 | verbs | URMA | 对性能定位的意义 |
| --- | --- | --- | --- |
| GPU 发布 | BF16 数据按同样的 chunk 和 token 布局发布 WRITE，尾部另发 tail FADD | 非 EFA Normal 下走同一实现，URMA 构建的诊断标记使用零 atomic offset，仍由独立 tail 命令通知 | 历史同形态事件计数为每端 144 WRITE、252 FADD，两后端一致。差距没有体现为额外的数据 WR 数量。 [发布代码](../../ep/src/internode.cu#L1151-L1235) · [命令计数](BACKEND_IMPLEMENTATION_AUDIT_20261125.zh-CN.md#1-先排除几种容易误判的解释) |
| Proxy 提交 | 先提交各 QP 的数据 WRITE，再提交独立 FADD | 默认按 jetty 组成链，可在一次 SDK 提交中混合 WRITE 和 FADD | URMA 改为分 WRITE/FADD 两阶段提交的配对变化仅 +0.033% / −0.124%，降低了应用层组链方式作为主因的优先级。 [verbs 提交](../../ep/src/proxy.cpp#L1706-L1728) · [URMA 组链](../../ep/src/urma_transport.cpp#L792-L842) · [实测](results/urma_writes_first_batch_01/ANALYSIS.zh-CN.md) |
| GPU 数据通路 | DMA-BUF MR，WR 携带 IOVA 与 key，RoCE RC QP 的 MTU 取端口配置 | GPU segment 标记 `is_gpu_seg=1`，远端导入 `NOMAP` / `NON_CACHEABLE`，有 MVA 时优先使用。传输走 UB RC jetty | 两边均预注册显存。与每批数据相关的是设备在已注册映射上访问显存的方式、并发 DMA 服务和链路推进。该 verbs 实测端口 MTU 为 1024 B。当前数据缺少对应 UB 的有效分包和双向带宽对照。 [verbs 注册](../../ep/src/rdma.cpp#L700-L730) · [URMA 注册](../../ep/src/urma_transport.cpp#L407-L433) · [远端地址](../../ep/src/urma_transport.cpp#L161-L167) · [URMA 导入](../../ep/src/urma_transport.cpp#L555-L565) · [verbs 端口](results/normal_payload_width_01/rdma_pre/node0/ibv_devinfo.txt) |
| tail/head FADD | 原生 `IBV_WR_ATOMIC_FETCH_AND_ADD`，代码显式设置 `IBV_SEND_SIGNALED`。连接配置 `max_rd_atomic=1` | `URMA_OPC_FADD` 使用 STRONG，Normal WRITE 默认 RELAX。已测优化为只关 204 tail fence，204 head 和 202 两类仍带 fence | 既有 A/B 证实顺序约束有可追回成本。RDMA RC 仍有自身的顺序和资源约束，源码中的 flag 不足以推断两套设备内部原子并发或排队行为等价。 [verbs FADD](../../ep/src/rdma.cpp#L3630-L3655) · [verbs RC 配置](../../ep/src/rdma.cpp#L1512-L1527) · [URMA flags](../../ep/src/urma_transport.cpp#L665-L696) · [fence 同内核 A/B](results/normal_same_kernel_gap_01/summary/gap.json) |
| 完成与通知 | 轮询 CQ，依据 WR ID 回收 | SDK 每次最多取 16 条，可连续 drain，再将 token/generation 还原为 WR ID | 本端 CQE 影响软件槽位何时回收。远端 GPU 看的是 tail 和 token epoch。两条路径可以重叠，局部 CQE 延迟需要影响末端关键通道才会推高整个 Dispatch。 [URMA 轮询](../../ep/src/urma_transport.cpp#L876-L939) · [FIFO 回收](../../ep/src/proxy.cpp#L925-L951) · [远端检查](../../ep/src/internode.cu#L1353-L1433) |

历史现象中，204 被选中的慢 WRITE 从提交到 SDK 交付约 2794 μs，但 CQE 已可读到交付的上界中位数仅 4.44 μs。两端把每 FIFO 的软件窗口从 8 改为 32，完整 BF16 Dispatch 两个配对分别慢 1.659% 和 0.271%。额外阻挡 204 第 6 块约 302 μs 的干预，也未显著拖慢 202。应用层排队、回收和远端可见性仍然需要区分，其中已有证据最弱的是“CPU 很晚才读到已可读的 CQE”和“扩软件窗口就能补回差距”。 [CQE 可读性](../normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md) · [8→32 对照](results/urma_credit32_01/ANALYSIS.zh-CN.md) · [第 6 块干预](../normal_chunk_gate/results/normal_chunk6_gate_01/summary/decision.json)

准备阶段每次 `QUIET` 的命令数是 URMA 32 条、verbs 4 条。历史采集的 URMA 单 Proxy 每次调用 CPU `QUIET` 累计最大值约 1.07 μs。这个值只覆盖 CPU 处理，GPU 发布和等 ACK 的完整代价仍缺测量。Normal Combine 的跨机阶段也走相同后端的 WRITE、tail 和 head，但其本地归约及接收输出不同。后期两后端的 Combine 绝对时延都有数量级异常，当前结论限于 Dispatch。 [QUIET 发布](../../ep/include/uccl_ibgda.cuh#L326-L350) · [QUIET 实测](../normal_completion/results/normal_completion_01/ANALYSIS.zh-CN.md#3-quiet处理是不是额外排空瓶颈) · [Combine 调用点](../../ep/src/internode.cu#L2991-L3079) · [Combine 口径复核](COMBINE_BASELINE_AUDIT_20261124.zh-CN.md)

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
2. **返回 head 用不同 FIFO，仍和本端 WRITE 共用 Proxy 与完成队列。** 24 SM 对应 12 个逻辑 channel。数据和 tail 的逻辑键为 `channel_id`，head 为 `channel_id + 12`。映射为 `proxy = key % 4`、`ring = key / 4`。因此每个 Proxy 的 ring 0–2 承担本端 WRITE/tail，ring 3–5 承担对反方向入站数据的 head 反馈。以 channel 0 为例，两者都在 Proxy 0，走 ring 0 和 ring 3。在两节点场景，它们走不同 QP/jetty，仍共享本端 Proxy、CQ/JFC 和设备。202 的发流量因此可能影响它向 204 返还的 head。只有 head 推进慢到让 204 的接收 ring 空间不足时，这条路径才会反过来阻塞 204 的后续数据发送。现有试验还未确认该条件在整体关键通道上的贡献。 [12 个逻辑 channel](../../ep/src/internode.cu#L590-L596) · [FIFO 映射](../../ep/include/uccl_ibgda.cuh#L35-L53) · [head 键](../../ep/src/internode.cu#L1585-L1609) · [发送侧空间条件](../../ep/src/internode.cu#L843-L858) · [URMA JFC 绑定](../../ep/src/urma_transport.cpp#L282-L313) · [verbs 共用 CQ](../../ep/src/rdma.cpp#L1197-L1251)

## 可复用的双向 WRITE 对照

历史首轮 202 的三轮 URMA 微测已通过。每方向每批 32 条等长 WRITE，地址低 12 位为零，每条 data lane 一条 WRITE，混合点同 lane 再加一条 FADD。以下为三轮单节点 P50 的中位数，单位 μs。计时覆盖本端提交至全部完成，和完整 Dispatch 的 API 延迟口径不同。 [历史原始记录](https://github.com/LUOQIHuang/uccl/tree/ab0c6d06/test/reference_events/results/normal_duplex_write_01)

| 每条 WRITE | 纯 WRITE，202 | WRITE + FADD，202 | 纯 WRITE 的三轮 P50 最大跨度 |
| --- | ---: | ---: | ---: |
| 459264 B | 1535.65 | 1502.80 | 1.01% |
| 229888 B | 740.87 | 743.06 | 2.44% |

两条大小来自 `num_bytes_per_token × 32`，含 token 元数据和对齐。它们在完整批次中的地址步长都满足 `stride % 4096 = 512`，而微测把每条地址的低 12 位固定为零。该微测保留数据路径、双向并发和可选的同 lane FADD。完整 Normal 还会持续补充多轮 WRITE，GPU 在线观察 tail/epoch，并执行 head 反馈和环回。历史单侧 P50 只用于了解量级，早期部分轮次也存在长尾，verb 同任务对照仍欠缺。 [WRITE 大小计算](../../ep/src/internode.cu#L1167-L1177) · [微测点位](../urma_mode_parity/normal_notify_support.py#L10-L21) · [URMA 微测循环](../../ep/src/urma_micro.cpp#L139-L173) · [verbs 微测循环](../../ep/src/verbs_write_micro.cpp#L137-L162)

## 环境恢复后按结果选择下一步

- **大包纯 WRITE 已稳定拉开差距。** 下一步只做同尺寸、同地址布局的单向与双向对照，区分单方向 GPU/链路服务能力与双向竞争。保留各端每批完成和载荷吞吐。
- **纯 WRITE 接近，加入 FADD 后差距才打开。** 聚焦同 lane WRITE→tail FADD 的设备顺序、返值和 CQE 可读性，并检查哪个阶段的延迟随大包负载增加。
- **两组都接近。** 回到 Normal 的持续供给和 head 反馈。最有价值的边界是真正最晚完成通道的 `head 已发布→远端发送 GPU 看到空间→下一批 WRITE 已发布`，同时检查 ring 满条件是否实际成立。优先用已有测点与无采集基线校验扰动。

先完成已有[双向 WRITE/FADD 对照](DUPLEX_WRITE.zh-CN.md#两端执行正式微测)即可选出上述分支。当前为离线源码和归档数据复核，Normal 性能仍无新增实机样本。
