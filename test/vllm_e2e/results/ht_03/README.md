# ht_03 · vLLM HT verbs Dispatch 超时诊断（ht_diag 流程）

**TL;DR**：按照 `test/vllm_e2e/ht_diag/README.zh-CN.md` 完整跑完 ht_03 诊断流程。stock 配置（`20,24,256,6,128`）在真实模型下**确定性复现**了 ht_02 上报的卡死（第 ~49 次 API 调用起 channel 9 / slot 10 epoch 超时）；将 Dispatch 发送分批从 6 改为 12 的候选配置 **c12（`20,24,256,12,132`）完全规避了该问题**：短测、带记录的真实模型 trace、无观察代码的 serve + 128 请求压测全部通过（**128/128 OK**，输出 token 校验和全部一致）。

## 环境

| 项目 | 值 |
|---|---|
| 代码 | codex/urma-normal-handoff @ `9f0396d` |
| 节点 | node3 (141.61.10.45, rank0) / node4 (141.61.10.47, rank1) |
| 内核 | 6.6.0-gdr-ai-innovation-v2 |
| GPU | MetaX C500 ×2，两端各用物理 GPU 1（`0000:26:00.0`，容器内逻辑 0） |
| HCA | rocep165s0f0，GID index 3，200 Gb/sec |
| 注册/RO | DMA-BUF + relaxed ordering=1 |
| 模型 | qwen15-uccl-test（DeepEP deepep_high_throughput，128 并发） |
| 预检 | 两端 `PREFLIGHT_OK`；boot id 与 ht_02 时一致（未重启） |

## 执行时间线（2026-12-22，Asia/Shanghai）

| 任务 | 模式 | 结果 |
|---|---|---|
| `check ht03_check` | 预检 | 两端 PREFLIGHT_OK |
| `probe ht03_p01` | probe stock | 首次尝试被看护中止（对方测试套件 bw22ub 正在占用设备，GPU busy） |
| `probe ht03_p01b` | probe stock | **12/12 轮全过**，两端 `checked: 12`、`probe_pass: 1`、无任何 epoch 超时；但容器在 probe_pass 之后、退出阶段崩溃（`mcEventRecord: context is destroyed` → 非零退出），review 报 `NONZERO_EXIT` + `PROBE_NOT_VERIFIED` |
| `trace ht03_t01` | trace stock | **复现原故障**：node3 在第 49 次 combine 调用停止推进（99 enter / 98 returned，BARRIER slot 1150 等待，约 14 分钟时 `timeout (dispatch CPU)`）；node4 报 `EP epoch timeout: ch:9 rdma:1 src:0 token:10 slot:10 raw:0xbe14be87 expect:0xb00`（`TAIL_VISIBLE_TAG_MISMATCH`）。与 ht_02 的 attempt1/2/3 症状完全一致 |
| `probe ht03_p02` | probe c12 | 失败的首次尝试：node4 被看护中止（前一轮容器停止后 GPU 释放的瞬时窗口），node3 因此 TCPStore 集合超时（`1/2 clients joined`） |
| `probe ht03_p02b` | probe c12 | **12/12 轮全过**（同样只有收尾崩溃 flag） |
| `trace ht03_t02` | trace c12 | **通过**：约 12 分钟 `startup_seen: true`，两端 512/512 次 API 全部 returned，`flags: []`，request 两次均严格返回 `42` |
| `serve ht03_final01` | serve c12 | **通过**：无观察代码，启动 + request 2/2 `42`；两 rank runtime verify + pair verify 通过后执行 128 请求压测 |
| `status`/`stop ht03_final01` | 收尾 | 两端 `flags: []`，干净退出 |

## 128 请求压测结果（ht03_final01，verbs + c12）

```
Successful requests:      128/128（0 失败）
Benchmark duration:       49.59 s
Request throughput:       2.58 req/s
Output token throughput:  330.42 tok/s
Mean TTFT:                11891.74 ms
Mean TPOT:                241.39 ms
Mean ITL:                 241.39 ms
Mean E2EL:                42548.43 ms
pass_basic_checks:        true（全部 8 项校验 0 失配）
output_token_sha256:      72c51ff80c04…9135e80e ×128（128 个请求输出完全一致）
BENCH_VERIFIED
```

## 与 ht_01（URMA，stock）对比

| 指标 | ht_01 URMA stock | ht_03 verbs c12 |
|---|---:|---:|
| 成功请求 | 128/128 | 128/128 |
| Request throughput | 1.68 req/s | 2.58 req/s |
| Output tok/s | 215.17 | 330.42 |
| Mean TTFT | 16.22 s | 11.89 s |
| Mean TPOT | 357.36 ms | 241.39 ms |
| Mean E2EL | 61.61 s | 42.55 s |

> **注意**：两者 Dispatch 配置不同（stock=6 批 vs c12=12 批），这不是纯粹的传输层对比；且 c12 是**候选规避方案**，按 README 要求不能据此断言 WRITE 长度错误。

## 结论

1. **stock 配置在真实模型下确定性卡死**：症状与 ht_02 完全一致（node4 在 ch:9/slot:10 读到 `0xbe14be87`、期待 `0xb00`，node3 dispatch/combine CPU 超时）。trace 模式定位到模型预热第 ~49 次 API 调用。
2. **短测（probe）无法复现**：stock 与 c12 的 12 轮双向数据校验全部通过，说明问题依赖真实模型的负载模式，不是单纯的协议/数据通路错误。
3. **c12 是有效规避方案**：真实模型 + 无观察代码 serve + 128 请求压测全部通过，且无任何 epoch 超时或 GPU Trap。
4. **独立问题**：probe 脚本退出阶段存在清理崩溃（`probe_pass` 之后 `mcEventRecord: context is destroyed`），导致 `NONZERO_EXIT`/`PROBE_NOT_VERIFIED` flag；不影响 12/12 数据校验结果，serve/trace 模式无此问题。
5. 未触发需要 `c16` 的条件（stock 与 c12 短测均未复现），无需继续。

## 目录结构

```
ht03_p01b/  probe stock        rank0/rank1 evidence（12/12 过，收尾崩溃）
ht03_p02/   probe c12 失败尝试  node3 TCPStore 超时 / node4 看护中止
ht03_p02b/  probe c12          rank0/rank1 evidence（12/12 过，收尾崩溃）
ht03_t01/   trace stock        rank0/rank1 evidence（复现：node4 epoch 超时 + node3 CPU 超时）
ht03_t02/   trace c12          rank0/rank1 evidence（通过，512/512，request 2×42）
ht03_final01/                  rank0/rank1 evidence + metrics/performance（128 请求压测，BENCH_VERIFIED）
```

所有任务只包含两端 evidence 目录（`live.log` 已按文档要求省略，`service.log` 完整）；超过 50KB 的文件按 60KB 分片，`cat <前缀>part-* > <原名>` 可还原，原始 SHA256 见同目录 `SPLIT_NOTE.txt`。
