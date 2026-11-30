# Normal BF16 Dispatch：区分 204 本地处理负担与跨机负载

上一轮只减少 202→204 的远端 token，从 4076 降到 2046。双机 URMA−RDMA 差距从 **650.38 μs** 降到 **135.11 μs**。这同时减少了跨机传输、204 接收侧的远端处理和相关反馈。本轮保持双向跨机路由全量，再对 204 做一次接近等量的本地减负。 [上一轮数据](results/normal_reverse_load_02/summary/comparison.csv)

| 负载 | 202→204 远端 token | 204→202 远端 token | 204 本地 token | 204 总输出 token |
| --- | ---: | ---: | ---: | ---: |
| 全量，前后各一次 | 4076 | 4080 | 4086 | 8162 |
| 减远端 | 2046 | 4080 | 4086 | 6132 |
| 减本地 | 4076 | 4080 | 2051 | 6127 |

表中为上一轮固定路由预计值。分析器以两端实际路由为准，要求两个干预减少的 204 输出 token 数相差不超过 1%。减本地仅从 204 原本同时发本地和远端的 token 中隔一个移除本地专家槽位。保留每个 token 的远端目标和每节点 4096 个输入 token。固定 BF16 hidden 7168、top-k 8、专家 256、chunk 32、URMA 仅 204 tail-off，以及上一轮模块、内核与网卡。

204 本地减负同时减轻本地打包、转发和输出。因此它检验本地 GPU 工作量能否复现缩差。远端减负还会改变 202 发送和 204 的跨机接收、通知及反馈。两种干预的差值可指导下一步选哪条路径，无法单凭该值区分网络、设备队列、反馈或 CQE 各占多少。

## 双机执行

两端拉取本文档所在版本，在仓库根目录运行。沿用上一轮成功的 `6.6.0-gdr_f00955680_diag` 环境和现有两个后端模块，无需重新编译。202 执行 `RANK=0`，204 执行 `RANK=1`。如果上一轮传入过 `--verbs-build`、`--urma-build`、`--hca`、`--ifname` 或地址参数，本次在两条命令中沿用相应节点的值。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study relief --action check --node-rank "$RANK"
```

两端预检通过后，在同一空闲双机窗口执行：

```bash
bash test/reference_events/run_same_kernel_gap.sh --study relief --action run --node-rank "$RANK"
```

每个后端依次执行 `pre → half → local → post`，每轮保留完整正确性检查，计时预热 5 次、采样 10 次，汇总使用后 9 条。默认任务 `normal_matched_relief_01`，端口 `34380–34395`。两端出现 `SAME_KERNEL_RELIEF_RUN_PASSED` 表示八轮均完成。失败时保留已生成日志，避免直接覆盖同名任务。

## 提供的日志

提供两端 `test/reference_events/results/normal_matched_relief_01/`。保留预检、八轮的 `console`、`bench.log`、`api_samples.jsonl`、`sample_summary.jsonl`、`status.json`、运行/构建身份和自动收集的 benchmark 副本。RDMA 副本在各轮 `node*/benchmark/test_internode.py`，URMA 副本在各轮 `node*/normal.py`，离线汇总需要它们核对源码哈希。

## 结果判定

```bash
python3 tools/reference_events/summarize_reverse_load.py --matched-relief \
  --root test/reference_events/results/normal_matched_relief_01 \
  --output test/reference_events/results/normal_matched_relief_01/summary
```

先核对两端正确性、路由和模块身份。各组 CV 须不超过 2%，前后满载均值漂移须不超过 100 μs。满载差距须至少 400 μs，减远端至少缩差 350 μs，才视为同窗口复现上一轮现象。

| 通过门槛后的结果 | 后续排查方向 |
| --- | --- |
| 减本地与减远端的剩余差距相差不超过 100 μs | 在跨机路由保持全量时，204 本地减负也能复现大部分缩差。优先细查 204 打包和接收转发/输出对持续推进的影响。 |
| 减本地缩差不超过 150 μs，且比减远端少缩至少 300 μs | 204 总输出量的变化不足以解释上一轮结果。优先查跨机接收、反馈与另一方向发送推进的耦合。 |
| 两个条件之外，或基线不稳定 | 报告两个干预的实际缩差量和基线漂移，保留混合影响或复现失败的判定。 |

主口径为同序号两端本地 API 耗时的较大值，同时核对 202、204 单端的 `comparison.csv`。本轮使用原生产二进制，在正式计时之外记录路由。
