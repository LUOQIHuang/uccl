# ht_05 · URMA 组合优化（guard4 + node4 tail-fence-off）端到端复测

依据 `test/vllm_e2e/ht_diag/HT05.zh-CN.md` 完成 **full** 配置的单轮端到端测试：两端 c12 Dispatch/Combine 配置不变，在新隔离 EP 库（HT05 overlay）上启用 guard4（每同步点向 4 个 Proxy 各收一条 QUIET 确认）并关闭 node4/rank1 的 tail FADD fence。正确性全部通过，但**整轮性能相对上轮 ht04_u05 为回退**，未按预期提升。

## 结果

固定 128 请求压测（128 in/out tokens、并发 128、temperature 0、ignore_eos、request_rate inf），通过 check.json 基础校验：

| 指标 | ht04_u05 (URMA 原版 c12) | **ht05_f01 (full)** | 变化 |
|---|---|---|---|
| output_throughput (tok/s) | 249.71 | **228.73** | **-8.40%** |
| request_throughput (req/s) | 1.95 | **1.79** | -8.40% |
| mean_ttft_ms | 15390 | **14586.6** | -5.25% |
| mean_tpot_ms | 329.75 | **380.96** | **+15.53%** |
| mean_e2el_ms | 57270 | **62968.1** | +9.95% |
| duration (s) | 65.6 | **71.6** | +9.17% |

`compare.py --reference ht_04/ht04_u05`：`same_rank0_schedule=true`，三个阶段的 rank0 时差（full − ht04_u05）：

- `context_or_mixed`: **-1783.98 ms**（改善）
- `decode_64`: **+5696.70 ms**（显著恶化，满并发解码）
- `decode_below_64`: **+2130.69 ms**（恶化）

默认对照（ht03_final01，verbs 基线）：output_throughput **-30.77%**，与 URMA 整体慢于 verbs 的既有结论一致。

## 正确性

- 预检：两端 `PREFLIGHT_OK`（重启后需恢复 GPU 根端口 0000:20:08.0 的 PCIe AtomicOp Requester 位，`setpci -s 0000:20:08.0 CAP_EXP+28.w=0040:0040`，现值 0060）。
- 短测 probe `ht05_p01`：两端 `checked:12`、`probe_pass:1`、`flags:[]`、退出码 0。
- 服务 `ht05_f01`：两端容器 running、`flags:[]`；日志含 `[HT05_CONFIG]`（dispatch=20,24,256,12,132 / combine=20,10,256,16,128）、`profile=full quiet_per_site=4`、`[HT05_DRAIN]` site 1&2 proxy 0-3 均 `outstanding=0`、`[URMA_FADD_ROLE]` node3 `fence=on` / node4 `fence=off` 均 `order=strong`。
- request 测试：node3 两条请求均返回 42。
- runtime verify 两端通过、pair verify 通过；check.json `pass_basic_checks=true`、128/128 成功、输出 token 校验和与历史参考一致（`output_differs_from_historical_reference: 0`）。

## 结论与说明

- **结论（方向性，单轮）**：HT05 的 full 组合（guard4 + node4 tail-fence-off）相对同一 URMA 库版本的 ht04_u05 **没有提升吞吐，反而回退**（-8.4%），恶化集中在满并发 `decode_64` 阶段（+5.7s）。`ttft` 有小幅改善（-0.8s）。按文档"结果以 EVIDENCE 为准"与"吞吐变化看 output_throughput"，本轮 full 未证明优化收益。
- **工具链适配披露（重要）**：服务器上 `pkg/verify_runtime.py`（HT04 版，2026-12-18）按旧 `[URMA]` 日志格式断言（`write_order=relax$` 行尾 + `transport initialized` 行）。新库（ad6a382）把这两类合并为一条 `mode=... write_order=relax ...` 配置行并删除 `transport initialized`（改为 `[Proxy] UCCL_EP_TRANSPORT=urma initialized`）。为完成 HT 既有的 runtime/pair 校验链，本次将 verify_runtime.py 两行正则最小适配（保留 `.ht04-orig` 备份），并使新库 deps 恢复符号链接结构（`libibverbs.so`/`libnuma.so` → 实体，容器需在修复后重启以消除 `(deleted)` 映射）。
- 构建附加：链接阶段补 `--gcc-install-dir=/usr/lib/gcc/aarch64-openEuler-linux/12`（setup.py 漏加该链接 flag 导致 `crtbeginS.o` 找不到）。
- 单轮值受 ~10% 波动影响，推断方向仅供参考；未重测 guard/control 组（full 未现收益，不再扩大机时）。actual 库 SHA `7729d509…`，原版 `e4671d0d…`。

## 环境备注

- 两端机器均已重启（node3 boot `4a67edcf…`，node4 boot `d05c7452…`），重启后需重新设置 PCIe AtomicOp Requester 位。
- 服务停止后证据目录保留在 `/home/h00918771/vllm-ht-4547/ht05_f01/`（rank0/rank1）。
