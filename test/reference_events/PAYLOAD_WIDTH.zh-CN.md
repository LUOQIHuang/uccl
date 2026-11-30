# Normal BF16 Dispatch 的 WRITE 载荷对照

**本轮已完成。** 7168 组稳定缩差 533 μs。3584 组观测缩差 139 μs，CV 8.58%、前后漂移 178 μs，均超过下方门槛。仅看节点 202 时，两个宽度的缩差量分别为 533 μs 和 74 μs。下一轮直接验证纯 WRITE 能否复现差距，并对比加入 FADD 后的变化。 [本轮结果](results/normal_payload_width_01/summary/payload_interaction.csv) · [下一轮微测](DUPLEX_WRITE.zh-CN.md)

等量减负结果把问题收窄到了跨机路径。只减少 202→204 的 2030 个远端 token，BF16 的 URMA−RDMA 差距缩小 **558.68 μs**。减少 204 的 2035 个本地 token 时，只缩小 **9.19 μs**。同批原始 FP8 样本里，减远端缩差约 **53.72 μs**。FP8 还改变了数据格式与 GPU 处理，所以本轮固定 BF16，再检验每批 WRITE 字节量。 [BF16 对照](results/normal_matched_relief_01/summary/comparison.csv) · [原始 BF16/FP8 样本](results/normal_matched_relief_01)

固定每端 4096 tokens、top-k 8、256 experts、SM24、chunk 32、NVL chunk 4、原模块和 URMA 仅 204 tail-off。两个宽度用相同的路由及随机数序列。全量和减远端两种路由分别跨宽度逐行核对。保持每批的 token 数与路由，控住按 token 计的批次尺度。

| 宽度 | 每个 BF16 token 的 hidden 数据 | 每批 32 个 token 的 hidden 数据 | 测量 |
| --- | ---: | ---: | --- |
| 7168 | 14 KiB | 448 KiB | 双向全量、减半 202→204、全量复测 |
| 3584 | 7 KiB | 224 KiB | 同上 |

表中仅计 hidden 数据。完整 WRITE 还有元数据和对齐。宽度同时改变发送端打包、GPU 显存读写和两方向传输字节；命令提交/完成及 head 反馈时序也可能随之变化。统计的是字节量对整条跨机流水线的影响。

## 两端执行

保持上一轮通过的 `6.6.0-gdr_f00955680_diag`、设备、GID 和 MACA，复用现有 RDMA/URMA 模块，无需重编译。两端拉取本文档所在版本后，从仓库根目录执行。202 设 `RANK=0`，204 设 `RANK=1`。如上一轮传入过设备、接口、地址或构建路径参数，继续沿用。

```bash
bash test/reference_events/run_same_kernel_gap.sh --study payload --action check --node-rank "$RANK"
```

两端看到 `SAME_KERNEL_PAYLOAD_CHECK_PASSED` 后，在同一空闲双机窗口执行：

```bash
bash test/reference_events/run_same_kernel_gap.sh --study payload --action run --node-rank "$RANK"
```

先 URMA 再 RDMA。每个后端六轮，按 7168 全量 → 3584 全量 → 7168 减远端 → 3584 减远端 → 3584 全量复测 → 7168 全量复测。各轮保留 benchmark 正确性检查，5 预热、10 采样，丢首值后保留 9 条。默认任务 `normal_payload_width_01`，端口 `34400–34423`。两端看到 `SAME_KERNEL_PAYLOAD_RUN_PASSED` 即完成。

## 日志与判定

提供两端 `test/reference_events/results/normal_payload_width_01/` 全部轮次和预检。保留 `bench.log`、`api_samples.jsonl`、`sample_summary.jsonl`、`status.json`、运行/构建身份、`console` 和 benchmark 脚本副本。URMA 的脚本是各轮 `node*/normal.py`，RDMA 是各轮 `node*/benchmark/test_internode.py`。

```bash
python3 tools/reference_events/summarize_reverse_load.py --payload-width-contrast \
  --root test/reference_events/results/normal_payload_width_01 \
  --output test/reference_events/results/normal_payload_width_01/summary
```

先看 `decision.json`。两种宽度各要求全量前后漂移不超过 100 μs、CV 不超过 2%，并复现 7168 全量差距 ≥400 μs、减远端缩差 ≥350 μs。再看 `payload_interaction.csv` 中各宽度的「全量差距 − 减远端差距」。

- 3584 的缩差量比 7168 少 **至少 300 μs**。优先用同尺寸、同方向、同队列深度的 GPU 显存双向 WRITE 微基准复现差异，再加入通知，判断少了原子与反馈还能否复现。
- 两种宽度的缩差量相差 **不超过 100 μs**。优先查看同等 token 批次下的跨机通知、完成和接收推进。
- 中间结果或控制失败时，报告实际两组差值与漂移，按结果选择下一层观测。
