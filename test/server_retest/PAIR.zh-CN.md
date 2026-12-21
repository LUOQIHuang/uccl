# 双机 Normal 连续 Dispatch + Combine 复测

本轮验证两件事。第一，`guard4` 在反复复用缓冲区时能否正确传递当前批次并恢复输出。第二，上一轮 Dispatch 的收益能否体现到同一次 Dispatch + Combine 的总时延中。固定两台机器，各一张 GPU、一个进程、一个 Buffer，走 Normal 缓存 Dispatch。沿用 [quiet_01](QUIET.zh-CN.md) 的三组实现，不改生产源码。

## 两端操作

沿用各自的 `test/server_retest/local.sh` 或 `RETEST_CONFIG`。[环境参数说明](README.md) 中的 GPU、GPU PCI、HCA、GID、URMA 设备和 SDK 路径必须与实际分配一致。无需重跑上轮 QUIET。测试脚本变更会更新构建指纹，两端在仓库根目录执行以下命令。

```bash
git switch codex/urma-normal-handoff
git pull --ff-only
git rev-parse --short HEAD
bash test/server_retest/pair.sh prepare pair_01 both
```

两端提交号相同且各看到两个 `CHECK_OK` 后，两端相继运行同一条命令。

```bash
bash test/server_retest/pair.sh test pair_01 both
```

先自动运行 128 tokens/rank 的三组短测，再运行 4096 tokens/rank 的 12 个正式子任务。两端各出现两次 `RETEST_PASSED`，最后一次目录应为 `pair_01/node0` 或 `pair_01/node1`。默认使用 36500 至 36511 及运行时动态连接，单个子任务超时 1200 秒。

- 如果只有 URMA，将两条脚本命令末尾的 `both` 都改为 `urma`，只能比较 URMA 改动前后。
- 已有任务目录不会覆盖。重测请同步更换任务名。若短测通过、正式阶段因外部原因中断，确认两端无残留测试进程，再用 `bash test/server_retest/pair.sh formal pair_02 both` 从头跑正式组。若有数据不一致，保留失败现场并先查日志。
- 成功后只需提供 `test/server_retest/results/pair_01/node0/` 与 `node1/` 完整目录。失败时提供对应阶段两端的结果目录，包括 `status.json`、失败 case 的 `console.log`、配置与已有样本。短测目录名带 `_smoke`，编译失败时提供终端标出的 `build.log`。不需要上传构建产物或本机配置。

## 计时范围

| 项目 | 方案 |
| --- | --- |
| 同轮对照 | verbs 原版、URMA 原版、URMA guard4。两端同模式，默认 fence 全开。guard4 只改缓存 Dispatch，Combine 保留原同步 |
| 正式参数 | 每卡 4096 tokens，hidden 7168，TopK 8，256 experts，24 SM，NVL chunk 4，Dispatch chunk 32，Combine 分别测 12 和 16 |
| BF16 | 起点 → BF16 Dispatch → BF16 Combine → 终点 |
| FP8 | 起点 → FP8 Dispatch → 按本次接收的 scales 解码为 BF16 → BF16 Combine → 终点 |
| 取样 | 四轮 ABC、CBA、ABC、CBA。每项预热 5 次，采样 21 次，统计丢弃首条，正确性保留首条。每组每个配置 80 对有效时延样本 |

Combine 使用当次 Dispatch 的真实输出和同一个路由 handle。计时内没有进程组 barrier、CPU 等待、输出检查或 GPU 内部时钟打点。CUDA Event 标记起止与阶段边界。Layout、路由准备、输入打包、创建 handle 和专家计算均不计入。每次调用使用默认同步 API 的计算流与通信流依赖。计时样本之间有双端对齐。

1. 先看 `pair_summary.csv` 的 `total_us` 行。每次直接取本端起点到终点 Event 时间，再取两端较大值，最后求平均。BF16 直接对应 Dispatch + Combine。FP8 完整链路含必要解码。表中 `target` 减 `baseline`，负值表示目标耗时更短。
2. FP8 另列 `dc_us`。每端同次 Dispatch 和 Combine 两段相加，排除解码后取双端较大值。不要把两端分别最慢的 Dispatch、Combine 拼在一起。
3. `pair_rounds.csv` 逐轮给出总时间、P50、P95、波动及总时间较慢端的对应各段均值。排除解码时较慢端可能变化。`case*/samples.jsonl` 保留双端逐次事件时长与校验计数。
4. 按精度和 Combine chunk 分开比较。先看 URMA 改前改后的四轮方向和差值范围，再看改后与同轮 verbs 的差距。只用两端均通过且齐全的结果。上轮单测 Combine 约 133 ms，若只节省 0.2 至 0.3 ms，整段可能只有约 0.14% 至 0.21% 的收益，需关注逐轮波动。

## 功能性检查与适用范围

- 保留原 `test_internode.py` 路由、同步和异步、previous event、TopK、Dispatch 与 Combine 正确性检查，替换性能扫描部分。新增测试以无 bias、无 TopK 权重的缓存路径运行。
- 预检用一次 GPU 打点确认每对调用恰好经过一次目标缓存 Dispatch，FIFO 为 32 条且 guard 标志正确。随后关闭内部打点。
- 输入交替使用随机 BF16 张量、其相反数及半幅值。FP8 每份独立预打包。每端逐字节核对 Dispatch 数据及 FP8 scales，参考值来自本后端关闭 guard 的相同输入。Combine 的独立参考为本地原输入乘以该 token 路由到的不同节点数，FP8 先用本地输入解码。要求 BF16 数值逐元素相等。
- 每配置在两次各 6 对连续调用中检查复用，再检查所有 21 个计时样本。连续组内不插入显式主机同步、进程组 barrier 或逐次检查，保留各次输出待组末检查。任一校验失败，子任务不通过。
- [guard4](quiet_probe.inc) 的前提是旧生产者已结束、没有其他流抢占同一组 FIFO。先等 32 条 FIFO 被取走，再让每个 Proxy 排空在途工作。检查 [Proxy 提交与排空](../../ep/src/proxy.cpp#L1460) 可见本轮数据先提交，随后处理 QUIET。结果只适用于此双机单卡、固定路由、有序流依赖配置，不能外推至多卡、多生产者共享 Buffer 或长期并发。

[执行与统计代码](normal_pair.py) · [双机入口](pair.sh) · [接入原基准](worker.py)
