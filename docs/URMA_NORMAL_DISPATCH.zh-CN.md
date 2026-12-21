# UCCL-EP Normal Dispatch 性能优化阶段总结

**在新服务器双机各一卡、4096 tokens/rank 的测试中，URMA 已消除缓存 Dispatch 的平均时延差距。** 实验版 `guard4` 把每次同步的 QUIET 控制命令从 32 条减至 4 条，同时检查全部 32 条 FIFO。两端的 QUIET 同步时间各缩短约 187 μs。独立测量中，BF16、FP8 Dispatch 的平均时延分别比原版 URMA 降低 **4.31% 和 4.58%**，比同轮 RDMA 低 **1.23% 和 1.38%**。

| 独立 Dispatch | RDMA 原版 | URMA 原版 | URMA guard4 | 相对 RDMA 的时延差距 | guard4 比原版 URMA 更快 |
| --- | ---: | ---: | ---: | ---: | ---: |
| BF16 | 6744.87 μs | 6961.67 μs | **6661.58 μs** | +3.21% → **−1.23%** | 4/4 轮 |
| FP8 | 5985.26 μs | 6185.76 μs | **5902.62 μs** | +3.35% → **−1.38%** | 4/4 轮 |

数据取自 [quiet_01 同轮汇总](../test/server_retest/results/quiet_01/node0/quiet_summary.csv)。表中 RDMA 指原生 verbs + DMA-BUF，URMA 指 P2P 路径。差距按「目标时延 ÷ 对照时延 − 1」计算，负值表示目标更快。各项差值使用未舍入的原始数计算。

**适用范围**　优化只在隔离构建的缓存 Dispatch 中启用。两端 FADD fence 全开。连续执行 Dispatch 和 Combine 时，Dispatch 的改善仍然成立，但整段总时延尚未稳定领先 RDMA。生产源码尚未启用该策略。

## 1. 如何从性能差距定位到 QUIET

### 旧服务器先验证了 FADD 顺序约束的影响

在 202 和 204 上，早期排查发现发送侧 WRITE 完成记录与相邻 tail FADD 完成记录之间有明显间隔。单独关闭 204 发送侧 Normal tail FADD 的 fence 后，该间隔中位数从 446.19 μs 降至 0 μs。不过，从读到 FADD 返回值到取得其完成记录仍需约 351～356 μs。两条记录的观测顺序发生变化，底层等待仍有一部分存在。[历史完成观测](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/NORMAL_REVIEW_20261123.zh-CN.md#L74)

| 旧机同内核对照 | BF16 Dispatch | 相对 RDMA |
| --- | ---: | ---: |
| RDMA | 7504.01 μs | 基准 |
| URMA 全开 fence | 8467.83 μs | +12.84% |
| URMA 仅 204 tail-off | 8123.43 μs | +8.25% |

[旧机同内核 A/B](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/results/normal_same_kernel_gap_01/summary/gap.json) 中，tail-off 节省 344.39 μs，收回原差距的 35.73%。关闭 fence 会放宽前序请求的完成约束。新机实验保留了原有 fence，单独检验 QUIET。两项收益不能相加，旧机 12.84% 的差距也不能全部归给 QUIET。

### 新服务器的独立算子对照改变了排查重点

换至 node3 和 node4 后，首次复测中 BF16 和 FP8 Dispatch 分别多用 106.54 和 139.78 μs。此时需要区分数据搬运和同步开销。下表来自同一轮 [server_full_02](../test/server_retest/results/server_full_02/node0/comparison.csv)。

| 观测项 | RDMA（μs） | URMA（μs） | URMA 时延变化 |
| --- | ---: | ---: | ---: |
| 32 条并发 WRITE，每条 229888 B | 752.05 | 564.96 | −24.88% |
| 32 对并发 WRITE + FADD，每条 WRITE 229888 B | 832.35 | 597.34 | −28.23% |
| 32 条并发 WRITE，每条 459264 B | 1196.54 | 966.06 | −19.26% |
| 32 对并发 WRITE + FADD，每条 WRITE 459264 B | 1261.07 | 1013.54 | −19.63% |
| 空载单次 QUIET | 60.66 | 243.78 | **+301.86%** |

数据算子按双向、每端一批 32 条统计，含同 FIFO 完成确认。大消息整批耗时在 URMA 上更低，而空载 QUIET 多出 **183.12 μs**。这个差值与完整 Dispatch 的差距同量级，因此下一步直接在 Dispatch 内测 QUIET，并只改变同步策略。空载算子和真实调用的时序不同，不能用前者直接扣减后者。

## 2. 原因与改动

QUIET 位于缓存 Dispatch 开始时的 `cached_notify` 中，负责让先前的通信操作完成，随后才可安全清理和复用缓冲区。它在主 Dispatch 数据搬运之前执行。

```text
上一次通信留下的请求
          ↓
缓存 Dispatch 开始
          ↓
  ┌─ 原 URMA ─ 每条 FIFO 各发一条 QUIET，4 个 Proxy 各串行处理 8 条 ─┐
  │                                                                  │
  └─ guard4 ── 并行检查全部 32 条 FIFO → 4 个 Proxy 各处理 1 条 QUIET ─┘
          ↓
第一次 RDMA Barrier → 节点内同步与缓冲区清理 → 第二次 RDMA Barrier
          ↓
主 Dispatch kernel 发送、接收和转发本批 token → 返回结果
```

### 为什么原实现会多等

1. 每卡 4 个 Proxy，每个管理 8 条 FIFO。[原版 QUIET](../ep/include/uccl_ibgda.cuh#L326-L387) 在 verbs 下按 Proxy 发 4 条控制命令，URMA 按 FIFO 发 32 条。
2. [Proxy 的 quiet_inflight](../ep/src/proxy.cpp#L1036-L1073) 限制同一个 Proxy 同时只处理一条 QUIET。因此每个 Proxy 的 8 条控制命令串行推进，4 个 Proxy 之间仍可并行。
3. URMA 先提交本轮已收集的数据请求，随后调用 [ensure_urma_capacity(limit)](../ep/src/proxy.cpp#L1461-L1480)。[排空条件](../ep/src/proxy.cpp#L1324-L1340) 覆盖该 Proxy 已提交的所有在途请求。只要全部 FIFO 的前序命令都已被收集，就有机会合并重复的排空和确认操作。

### 为什么不能直接删掉 28 条 QUIET

如果 FIFO 0 的 QUIET 已到达 Proxy，而 FIFO 1 还有一条 WRITE 没被取走，设备在途计数可能已经为零。此时提前复用缓冲区会漏掉 FIFO 1 上的请求。实验版保留两层检查。

| 步骤 | 实现 | 保证的条件 |
| --- | --- | --- |
| 等待命令被取走 | [qs_collect()](../test/server_retest/quiet_probe.inc#L26-L35) 用 32 个 GPU 线程分别读取 FIFO 的 head，等待相应 tail 追上，再在块内同步 | 在前序生产者已结束的前提下，所有旧命令都已经被 Proxy 收集。此时数据传输仍可能在途 |
| 等待在途请求完成 | [qs_drain()](../test/server_retest/quiet_probe.inc#L37-L49) 向每个 Proxy 的首条 FIFO 各提交一条 QUIET，等待全部确认 | 每个 Proxy 先提交已收集的数据，再完成在途排空并返回确认 |

[实验接入代码](../test/server_retest/quiet_overlay.py#L15-L60) 仅在 Normal 缓存 Dispatch 中切换策略。WRITE 和 FADD 的提交方式、顺序和完成条件、两次 RDMA Barrier、每 FIFO 8 个在途名额均不变。Combine、非缓存 Dispatch 和 Low Latency 保持原实现。

## 3. 如何验证节省的时间

### 在完整 Dispatch 内观测同步耗时

[quiet_01 分阶段数据](../test/server_retest/results/quiet_01/node0/quiet_stages.csv) 由同一 GPU 线程读取时钟，按本卡校准结果折算为 μs。下表为四轮均值。guard4 合计包含新增的 FIFO 检查。两端并行运行，不能将两行节省量相加。

| 精度与节点 | RDMA QUIET | URMA 原版 QUIET | guard4 检查 | guard4 排空及确认 | guard4 合计 | 每端节省 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| BF16 · rank 0 | 23.73 | 216.35 | 4.23 | 23.94 | **28.17** | 188.17 |
| BF16 · rank 1 | 22.88 | 213.09 | 4.16 | 22.81 | **26.97** | 186.13 |
| FP8 · rank 0 | 23.91 | 216.59 | 4.23 | 23.67 | **27.91** | 188.69 |
| FP8 · rank 1 | 22.95 | 213.52 | 4.16 | 23.07 | **27.23** | 186.29 |

**控制命令减少 87.5%，实际同步时间降低约 87%。** 为检查等待是否挪到了后续 Barrier，还比较了从 QUIET 开始到第二次 RDMA Barrier 返回的整个区间。

| 观测区间（μs） | BF16 rank 0 | BF16 rank 1 | FP8 rank 0 | FP8 rank 1 |
| --- | ---: | ---: | ---: | ---: |
| URMA 原版 | 574.52 | 265.66 | 555.32 | 265.31 |
| URMA guard4 | 300.62 | 78.53 | 320.95 | 79.20 |

四组区间均缩短，后续等待没有抵消 QUIET 的收益。该区间还含对端到达时间、块同步和缓冲区清理，不能把整个差值都算成 QUIET 本身的开销。

### 关闭内部打点后测完整调用

在 [quiet_01 逐轮对照](../test/server_retest/results/quiet_01/node0/quiet_comparison.csv) 中，BF16 和 FP8 分别平均节省 **300.09 和 283.14 μs**。两种精度均四轮优于原版 URMA，分别有 3/4、4/4 轮优于 verbs。BF16 第一轮节省 582.18 μs，明显高于其余三轮的 179.03～222.98 μs。保留全部样本作为主结果，单看后三轮仍节省 206.06 μs。

因此，最稳定的直接证据是 QUIET 每端节省约 187 μs。完整 API 的收益还受两端同步和轮间波动影响，不能承诺每次调用固定节省 300 μs。

## 4. 连续运行 Dispatch 和 Combine 后是否仍然有效

[pair_01 逐轮记录](../test/server_retest/results/pair_01/node0/pair_rounds.csv) 让 Combine 直接使用本次 Dispatch 的输出。下表只列同次总耗时较慢端的 **Dispatch 阶段**，单位为 μs。变化的是 Combine chunk，Dispatch chunk 始终为 32。

| 精度 | Combine chunk | RDMA | URMA 原版 | URMA guard4 | 较 URMA 原版降低 | 优于 RDMA 的轮次 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| BF16 | 12 | 6865.95 | 6858.63 | **6703.41** | 2.26% | 4/4 |
| BF16 | 16 | 6775.77 | 6924.73 | **6709.12** | 3.11% | 3/4 |
| FP8 | 12 | 6113.37 | 6132.42 | **5942.47** | 3.10% | 4/4 |
| FP8 | 16 | 6024.72 | 6121.02 | **5911.08** | 3.43% | 4/4 |

**四种配置各四轮，guard4 的 Dispatch 在 16/16 组中优于原版 URMA，在 15/16 组中优于 RDMA。** 各配置平均节省 155～216 μs，与内部打点观察到的改善量级相符。

[完整链路总时延](../test/server_retest/results/pair_01/node0/pair_summary.csv) 只有 8/16 组优于原版 URMA。当前 Combine 约 133 ms，占全程约 95%，轮间波动足以掩盖 Dispatch 的改善。旧机曾记录约 7 ms 的 Combine，之后同机也出现约 133 ms 的读数。[历史基线核查](https://github.com/LUOQIHuang/uccl/blob/cbd7c640/test/reference_events/COMBINE_BASELINE_AUDIT_20261124.zh-CN.md) 记录了这次变化。跨版本原因尚未确定，本文结论只针对 Dispatch。

## 5. 正确性与交接边界

[输出校验代码](../test/server_retest/normal_pair.py#L37-L122) 保留原基准的同步、异步、前序事件和 TopK 检查，另对以下场景逐次检查。

- **数据一致性**　同一后端、同一缓存 handle 下，逐字节比较 Dispatch 数据及 FP8 scales。Combine 按输入和每个 token 路由到的节点数独立计算参考值，要求 BF16 输出逐元素一致。
- **缓冲区复用**　交替使用随机输入、相反数和半幅值，每组执行两次各 6 对连续调用，组内不插入显式主机同步或进程组屏障。所有 21 个计时样本也检查输出，包括统计时舍弃的第一条。
- **检查结果**　guard4 每端 4 种配置 × 4 轮 ×（12 次连续检查 + 21 次计时检查）= 528 次。两端合计 1056 次输出检查全部通过。[rank 0 状态](../test/server_retest/results/pair_01/node0/status.json) · [rank 1 状态](../test/server_retest/results/pair_01/node1/status.json)

**合入生产代码前仍需验证**　当前方案依赖前序生产者已经结束，且没有其他流同时向同一组 FIFO 发布命令。多卡、多流共享 Buffer 和长时间压力运行尚未覆盖。接手时应先核对这些前提，再决定是否扩大启用范围。

## 6. 复现入口与统计口径

新机使用 node3 和 node4 各一张 GPU，内核 `6.6.0-gdr-ai-innovation-v2`，verbs 使用 `rocep165s0f0`、GID 3，URMA 两端使用 `udmac1d1e2`。固定每卡 4096 tokens、hidden 7168、TopK 8、256 experts、24 SM、NVL chunk 4、Dispatch chunk 32。

`quiet_01` 与 `pair_01` 各运行四轮，三组顺序按 ABC、CBA、ABC、CBA 交替。每轮预热 5 次，记录 21 次，性能统计剔除首次，每组每配置保留 80 对样本。独立测试按每次两端较大的 Dispatch 时延取均值。连跑测试按每次两端较大的全程时延选择节点，并保留该端的分段读数。两个实验各自做同轮比较。

| 要复核的问题 | 操作文档 | 测试入口 |
| --- | --- | --- |
| WRITE、FADD、QUIET 的独立开销 | [新机算子与 Normal 复测](../test/server_retest/README.md) | [run.sh](../test/server_retest/run.sh) |
| 32 条与 4 条 QUIET 的差异、内部打点 | [QUIET 对照](../test/server_retest/QUIET.zh-CN.md) | [quiet.sh](../test/server_retest/quiet.sh) |
| 连续调用时延、数据一致性及缓冲区复用 | [Dispatch + Combine 复测](../test/server_retest/PAIR.zh-CN.md) | [pair.sh](../test/server_retest/pair.sh) |

对应分支为 `codex/urma-normal-handoff`。QUIET 实验代码提交 `4f93bd48`，数据提交 `d4866a65`。连跑实验代码提交 `de17ba17`，数据提交 `9ceb704e`。旧机算子和传输实现见[技术交接文档](URMA_NORMAL_HANDOFF.zh-CN.md)。
