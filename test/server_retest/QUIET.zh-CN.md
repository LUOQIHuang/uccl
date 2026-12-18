# 新服务器 Normal Dispatch 的 QUIET 对照实验

**目标**　判定减少 QUIET 控制请求能否缩短完整 Dispatch，并量化还剩多少差距。[上轮正式结果](results/server_full_02/node0/comparison.csv) 中 BF16 和 FP8 分别落后 106.54 和 139.78 μs。空载 QUIET 相差 183.12 μs，不能直接从 Dispatch 中扣掉。

## 一、两台机器都执行

沿用 `server_full_02` 的 `test/server_retest/local.sh` 或各自的 `RETEST_CONFIG`。node3 选 rank 0，node4 选 rank 1，两端各用 GPU 0。上轮均为 `udmac1d1e2`、`rocep165s0f0`、GID 3。设备分配有变化时按[配置说明](README.md)核对。沿用已通过测试的 PCIe AtomicOp、驱动与 SDK 环境。脚本不会更改系统设置。

在仓库根目录，两端分别拉取、构建并本机预检。

```bash
git switch codex/urma-normal-handoff
git pull --ff-only
git rev-parse --short HEAD
bash test/server_retest/quiet.sh prepare quiet_01 both
```

确认两端提交号相同，两个后端均打印 `CHECK_OK`。这一步使用独立构建目录。两端都准备好后，在两端相继启动下列同一条命令。

```bash
bash test/server_retest/quiet.sh test quiet_01 both
```

先跑 128 tokens 的三组短测，通过后自动跑 4096 tokens 的正式测试。短测和正式测试各显示一次 `RETEST_PASSED`。正式测试共 12 个子任务，端口从 `RETEST_PORT` 起依次递增，默认 36500 至 36511。每个子任务超时 1200 秒。

- 如本轮只可使用 URMA，两条命令均把 `both` 改为 `urma`。能判断改动收益，无法得出同轮 verbs 差距。
- 已存在的结果不会覆盖。需重试时两端同步换新任务名，如 `quiet_02`。若仅正式阶段失败，修复后可跳过短测，两端执行 `bash test/server_retest/run.sh run --quiet-study --job quiet_02 --backend both --tokens 4096 --warmups 5 --samples 21 --repeats 4`。源码改变后先重新 prepare。
- 预览执行顺序可运行 `bash test/server_retest/quiet.sh plan quiet_01 both`，无需 GPU。

## 二、只改变缓存 Dispatch 的 QUIET 策略

| 组别 | 运行方式 | 回答的问题 |
| --- | --- | --- |
| `verbs/stock` | 原版每 Proxy 一条 QUIET，共 4 条 | 复核同轮差距，取得同口径内部时间 |
| `urma/stock` | 原版每 FIFO 一条，共 32 条 | 完整 Dispatch 里 QUIET 实际等了多久 |
| `urma/guard4` | 32 条 FIFO 并行确认前序命令已被取走，再向 4 个 Proxy 各发一条 QUIET 并等完成 | 加上保护开销后能否缩短总时间，等待是否转移到 Barrier |

两端同步切换。正式测试每卡 4096 tokens，hidden 7168、TopK 8、256 experts、24 SM、NVL chunk 4、RDMA chunk 32。固定双向、每 FIFO 在途上限 8、URMA WRITE RELAX、全部完成记录、两端 fence 均开。四轮按 ABC、CBA、ABC、CBA 排列，固定路由并核对摘要。保留原程序正确性检查，额外对同一 handle 和配置的 FP8 数据及 scales、BF16 数据与本后端原版输出按字节比较。跳过 Combine 的性能扫描和独立算子扫描。

每种精度先用 CUDA Event 测完整 Dispatch，再单独运行带 GPU 打点的 Dispatch。每轮每种计时预热 5 次，记录 21 次、剔除第 1 次，各保留 20 次。正式总时延按同次双端较大值取均值，每组共 80 对。关闭打点和打开打点使用同一个实验构建。

## 三、数据与判定

两端上传 `test/server_retest/results/quiet_01/node0/` 和 `node1/` 完整目录即可。成功时无需上传短测、构建目录和个人配置。若失败，保留失败阶段两端的目录，包括 `status.json`、对应 case 下的 `console.log`、`case.json`、已有的运行与采样文件。若编译失败，提供终端打印的对应 `build.log`。

| 先看哪个文件 | 读数 |
| --- | --- |
| `quiet_summary.csv` | 按 FP8、BF16 分别看三组对比。target 减 baseline，负值代表目标更快。先看 URMA 改动收益，再看改后对 verbs 的差距 |
| `quiet_comparison.csv` | 每轮关闭打点的完整 Dispatch 差值。核对正反顺序下能否重复 |
| `quiet_stages.csv` | 每轮每端分别列出保护、QUIET、后续同步和打点扰动。每行都含双端总时延，勿将两行相加 |
| `case*/samples.jsonl` | 双端 Event 样本、GPU 原始周期及校准数据，含被剔除的首条 |

同一 GPU 线程在 `cached_notify` 的 block 0 依次读 `clock64()`，每次采集前后用本卡 Event 包围固定周期的校准 kernel，折算为近似 μs。没有跨机时间戳相减。

```text
开始 → 等待各 FIFO 被取走 → QUIET 返回 → 第一次 RDMA Barrier 返回 → 第二次 RDMA Barrier 返回
       guard_us             quiet_drain_us  to_barrier1_us          to_barrier2_us
|----------- quiet_total_us -----------|
|---------------------------- through_barrier2_us --------------------------------|
```

原版的 `guard_us` 为零。第一段 Barrier 区间包括块同步，第二段包括 NVL 同步、缓冲区清理和第二次 RDMA Barrier。末尾还有块同步与主 Dispatch kernel。以上时间不能与双端完整时间相加。若校准极差超过中位数 5% 或打点前后本端平均总时延变化超过 3%，`inspect_timing=True` 标记该行需复核。优先依赖关闭打点的完整计时。

- 若正确性通过、四轮完整 Dispatch 同向改善且到第二次 Barrier 的时间也下降，支持这项策略有收益。用同轮改前、改后对 verbs 的差值量化收回多少。
- 若 QUIET 变短但后续等待增加、总时间没有稳定下降，停止沿控制命令数量继续优化。若当前基线差距本身不稳定，不计算回收比例。
- 若校验失败、超时或缺样，先排查该组。仅用两端均成功的完整轮次做正式结论。

## 四、实现边界

[构建补丁](quiet_overlay.py)只改隔离副本中 [cached_notify](../../ep/src/internode.cu#L1907) 的缓存 Dispatch 路径。[GPU 代码](quiet_probe.inc) 先读取各 FIFO 的 head，等待对应 tail 追上，再由每个 Proxy 的首条 FIFO 提交 QUIET。普通数据命令在 [Proxy 收集](../../ep/src/proxy.cpp#L991) 时就会出队，仍需 [URMA 排空在途请求](../../ep/src/proxy.cpp#L1470) 后才能确认完成。保留两次 RDMA Barrier、原顺序约束和缓冲区清理。只用于本次双机、单进程单卡、相邻 kernel 有流依赖且无其他生产者的实验。正确性检查通过也不能证明多流并发场景安全。生产源码、Combine 和 LL 路径不启用该策略。
