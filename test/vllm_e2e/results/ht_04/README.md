# ht_04 · URMA c12 vLLM 高吞吐对照（ht_diag 流程）

**TL;DR**：按照 `test/vllm_e2e/ht_diag/HT04.zh-CN.md` 完整跑完 URMA c12 serve（原始 EP 库、无观察代码），与 ht03_final01 的 verbs c12 基线使用**完全相同的 Dispatch/Combine 分批配置**。结果：URMA c12 通过全部校验（128/128 OK，输出 token 校验和与 verbs 基线一致），但仍比 verbs c12 慢 24.4%（249.71 vs 330.42 tok/s）。**分批敏感性假说得到证实**：ht_03 中异常集中的"最后 37 步"差距从 15.27 s 骤降至 2.39 s；剩余差距转移到满并发解码阶段（decode_64 反而恶化到 +7.78 s）。

## 环境

| 项目 | 值 |
|---|---|
| 代码 | codex/urma-normal-handoff @ `08d019b` |
| 节点 | node3 (141.61.10.45, rank0) / node4 (141.61.10.47, rank1) |
| 内核 | 6.6.0-gdr-ai-innovation-v2 |
| GPU | MetaX C500 ×2，两端各用物理 GPU 1（`0000:26:00.0`，容器内逻辑 0） |
| 传输 | URMA：`udmac1d1e2` + rc + relax + host_atomics=0（verbs 基线：rocep165s0f0，GID 3） |
| 模型 | qwen15-uccl-test（DeepEP deepep_high_throughput，128 并发） |
| EP 库 | 与 ht03_final01 完全相同（so_sha256 `e4671d0d…`，maca runtime `20935386…`），仅 backend 不同 |
| 预检 | 两端 `PREFLIGHT_OK`；boot id 与 ht_02/ht_03 一致（未重启） |

## 执行时间线（2026-12-22～23，Asia/Shanghai）

| 任务 | 结果 |
|---|---|
| `check ht04_check` | 两端 PREFLIGHT_OK |
| `serve ht04_u01` | ❌ node4 EngineCore Gloo 连接失败：g00953922 在 node3 上 `systemctl start firewalld`（20:37:32），public zone 拦截 node4→node3。加运行时 rich rule（仅放行 141.61.10.47）后恢复 |
| `serve ht04_u02` | ❌ node3 看护中止：g00953922 两个残留 `ib_write_lat` server 进程占用 `/dev/infiniband/uverbs0`（等待永不连接的 client 约 11.5 h）。经确认后 kill，设备释放 |
| `serve ht04_u03` | ⚠️ bench 完成且 BENCH_VERIFIED（273.91 tok/s），但 stop 窗口（bench 完成后 49 s）l00971118 的 `p0_persist` 占用 `udmac1d1e2`，双端被看护判 GUARD。测量期全程 GUARD_OK，数据本身有效，但证据带 GUARD 标志，按用户指示重跑 |
| `serve ht04_u04` | ❌ 启动阶段 node4 被 `gpu_put_probe`（l00971118）实际占用 GPU 1，看护中止 |
| `serve ht04_u05` | ✅ **通过**：双端 `flags: []`、watch 以 GUARD_OK 收尾，无任何 GUARD 标志 |

## 128 请求压测结果（ht04_u05，URMA + c12）

```
Successful requests:      128/128（0 失败）
Benchmark duration:       65.61 s
Request throughput:       1.95 req/s
Output token throughput:  249.71 tok/s
Mean TTFT:                15394.19 ms
Mean TPOT:                329.75 ms
Mean ITL:                 329.75 ms
Mean E2EL:                57271.85 ms
pass_basic_checks:        true（全部 8 项校验 0 失配）
output_token_sha256:      72c51ff80c04…9135e80e ×128（与 verbs 基线完全一致）
BENCH_VERIFIED
```

## 三方对比

| 指标 | ht_01 URMA stock | ht_03 verbs c12 | ht_04 URMA c12 | URMA c12 vs verbs c12 |
|---|---:|---:|---:|---:|
| 成功请求 | 128/128 | 128/128 | 128/128 | — |
| Request throughput | 1.68 req/s | 2.58 req/s | 1.95 req/s | −24.4% |
| Output tok/s | 215.17 | 330.42 | 249.71 | **−24.4%** |
| Mean TTFT | 16.22 s | 11.89 s | 15.39 s | +29.5% |
| Mean TPOT | 357.36 ms | 241.39 ms | 329.75 ms | +36.6% |
| Mean E2EL | 61.61 s | 42.55 s | 57.27 s | +34.6% |

## node3 引擎迭代阶段对比

URMA 默认 / verbs c12 数据沿用 [HT04.zh-CN.md](../../test/vllm_e2e/ht_diag/HT04.zh-CN.md)；URMA c12 为本次 ht04_u05（compare.py 输出，`same_rank0_schedule: true`，两端调度规模一致）。

| 阶段 | URMA 默认 | verbs c12 | URMA c12 | URMA c12 − verbs c12 |
|---|---:|---:|---:|---:|
| 含输入处理，38 步 | 23.08 s | 16.19 s | 22.01 s | +5.82 s |
| 纯解码，每步 64 token，90 步 | 25.75 s | 21.35 s | 29.13 s | **+7.78 s** |
| 纯解码，每步不足 64 token，37 步 | 26.94 s | 11.67 s | 14.06 s | +2.39 s |
| 客户端总用时 | 76.14 s | 49.59 s | 65.61 s | — |

## 结论

1. **分批敏感性假说证实**：ht_03 中差距异常集中的"最后 37 步"（低并发解码）从 **15.27 s 骤降到 2.39 s**。ht_03 里尾段的异常放大确实是 URMA 默认 Dispatch 分批（6 批）造成的，c12（12 批）基本消除了这一项。
2. **引擎总差距收窄但未消除**：URMA − verbs 差额从 26.56 s 缩至 15.96 s（−40%）。吞吐差距（默认 vs c12）从 −34.9% 收窄到 −24.4%。
3. **剩余差距转移到稳态满并发解码**：decode_64 阶段（90 步）差额反而从 +4.40 s 扩大到 **+7.78 s**——URMA c12 的该阶段（29.13 s）比 URMA 默认（25.75 s）更慢。后续应查 URMA 在满载解码下的每步传输开销，而不是低并发等待。
4. **注意单轮方差**：u03（未采用）与 u05 同配置，吞吐 273.91 vs 249.71 tok/s（±5%量级），单轮对照的精确数值仅供参考；但 URMA 慢于 verbs 的方向一致。
5. **环境事件**：本轮遭遇 4 次外部干扰（firewalld、残留 ib_write_lat、p0_persist、gpu_put_probe），其中 node3 的 firewalld 仍处于 active 状态，当前依赖运行时 rich rule 放行 node4——若 firewalld 重启该规则即失效，后续实验前需复查。

## 目录结构

```
ht04_u05/  rank0/rank1 evidence + metrics/performance（干净：无 GUARD 标志，watch 以 GUARD_OK 收尾）
```

u01～u04 为受干扰尝试，证据保留在服务器 `/home/h00918771/vllm-ht-4547/ht04_u0{1..4}/`（u03 的 bench 数据完整有效，仅 stop 窗口带 GUARD 标志）。所有任务只包含两端 evidence 目录（`live.log` 已按文档要求省略，`service.log` 完整）；超过 50KB 的文件按 60KB 分片，`cat <前缀>part-* > <原名>` 可还原，原始 SHA256 见同目录 `SPLIT_NOTE.txt`。
