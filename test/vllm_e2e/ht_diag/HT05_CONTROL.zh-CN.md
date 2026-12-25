# HT05 补测 · 复用同一份 URMA 库跑 control

**本轮只做一次 control 短测和一次 128 请求压测。** 复用 `ht05_f01` 成功运行的两端构建、容器镜像、模型和服务器工具。无需编译、切换内核、跑 RDMA、重跑 full 或另测 guard。

[上轮 full](../results/ht_05/README.md) 为 228.73 tok/s，比 [HT04](../results/ht_04/README.md) 低 8.40%。期间两端重启且 EP 库变化。这次固定 HT05 库，同时恢复两项原始行为，观察解码速度是否恢复。单轮对照只能筛选方向。

| 项目 | 已完成的 full | 本次 control |
|---|---|---|
| 正式任务 | `ht05_f01` | `ht05_c01` |
| EP 库 | `7729d509…` | 同一文件，完整 SHA 在第 1 节校验 |
| Dispatch 每处 QUIET | 4 条，guard4 | **32 条，原路径** |
| node3 / node4 发送侧 tail FADD fence | 开 / 关 | **开 / 开** |
| Dispatch / Combine | c12 / c16 | 不变 |
| 后端、hook | urma、off | 不变，结果目录仍叫 `urma_off` |

## 1. 两端各准备一个 Bash 终端

node3 为 141.61.10.45 / rank 0，node4 为 141.61.10.47 / rank 1。沿用上轮账号和环境，在仓库根目录执行下列命令。后续各节保持同一终端。若对端还在运行其他任务，先等设备释放。

```bash
git pull --ff-only
git rev-parse --short HEAD
hostname -s
cat /proc/sys/kernel/random/boot_id
export HT="$PWD/test/vllm_e2e/ht_diag/ht05.sh"
export HT05_ROOT="${HT05_ROOT:-$HOME/uccl-ht05-build}"
export UCCL_RUN_ROOT="${UCCL_RUN_ROOT:-/home/h00918771/vllm-ht-4547}"
export PROBE=ht05_pc01
export JOB=ht05_c01
printf 'HT_PKG=%s\nHT05_ROOT=%s\n' "${HT_PKG:-}" "$HT05_ROOT"
```

`HT_PKG` 指向上轮实际使用的服务器工具目录，包含 `common.sh`、`guard.sh` 和已适配新版日志的 `verify_runtime.py`。`HT05_ROOT` 指向已修复依赖链接的构建根目录，包含 `ht05.json`、`out/runtime/` 和 `deps/`。**不要把它设成仓库里的结果目录。** 若路径已正确，跳过以下查找步骤。若上次任务名已存在，两端同时改用未使用过的同一组名字，例如 `ht05_pc02`、`ht05_c02`。

```bash
# 可选。仅在忘记上轮目录时查找，排除结果目录里的同名清单
find /home/h00918771 -type f \( -name verify_runtime.py -o -name ht05.json \) \
  ! -path '*/evidence/*' -print 2>/dev/null
# 按实际路径设置后再继续
# export HT_PKG=/实际工具目录
# export HT05_ROOT=/实际构建根目录
```

两端互换刚刚打印的 boot ID。在 node3 填 node4 当前值，在 node4 填 node3 当前值。上轮 node3 的 ID 以 `4a67edcf` 开头，node4 以 `d05c7452` 开头。若已变化，记录这次重启，仍以当前值执行预检。

```bash
export UCCL_PEER_BOOT_ID='替换为对端当前完整boot-id'
ht05_control_check() {
  local settings
  test -s "${HT_PKG:-}/common.sh" && test -s "${HT_PKG:-}/guard.sh" || {
    echo '请先恢复 HT_PKG'; return 1
  }
  settings=$(bash "$HT" env) || return 1
  source <(printf '%s\n' "$settings") || return 1
  printf 'BUILD=%s\nSHA=%s\n' "$UCCL_BUILD_ROOT" "$UCCL_EXPECTED_SO_SHA"
  [[ "$UCCL_EXPECTED_SO_SHA" == 7729d509f0c7e8059bcf16ef22736b1c7f17e9db37145690050340e88f7e6cc5 ]] || {
    echo '与 ht05_f01 的 EP 库不一致，请检查 HT05_ROOT'; return 1
  }
  bash "$HT" check ht05_control_check control
}
ht05_control_check
```

**通过条件**　两端 Git 版本一致，SHA 校验通过且均有 `PREFLIGHT_OK`。核对物理 GPU 1 / `0000:26:00.0`、`udmac1d1e2`，上轮 `ATOMIC_CTL=0060`。若预检失败，先保留输出并暂停，不跳过设备看护或修改共享机器设置。

## 2. 两端同时执行短测

```bash
bash "$HT" probe "$PROBE" control
```

两端都应有 `profile=control`（报告中为 JSON 字段）、`checked=12`、`probe_pass=1`、`flags=[]`、容器正常退出且命令返回 0。最后四轮连续切换 256、128、64、1 行。失败时保留两端短测证据，停止本轮，不启动模型。

## 3. 两端启动服务

等短测退出、设备空闲后，两端都执行。**必须写最后的 control，省略会默认启动 full。**

```bash
bash "$HT" serve "$JOB" control
bash "$HT" status "$JOB"
```

后台加载期间可以单独重复 `bash "$HT" status "$JOB"`，不要重复 serve。初始化时日志尚未齐全可能返回非零。等两端均为 `running`、`profile` 为 `control`、`flags` 为空，node3 的 `startup_seen` 为 true。node4 是 headless，无需等待 HTTP 就绪。

| 需要核实 | 两端 service.log 预期 |
|---|---|
| QUIET | `[HT05] profile=control`、`fifos=32 quiet_per_site=32`，本轮**不应出现** `[HT05_DRAIN]` |
| FADD | `normal_fadd_fence=on`，`[URMA_FADD_ROLE] role=tail fence=on order=strong` |
| 分批 | `dispatch=20,24,256,12,132` 和 `combine=20,10,256,16,128` |

若配置不符、触发 GUARD、超时或容器异常退出，跳至第 5 节收集。不要将 full 的 `quiet_per_site=4` 当成 control 成功。

## 4. 验收并压测一次

**仅 node3** 执行一次。这个命令发送两条验收请求，预期 `exact_42=true`。它不包含正式压测。

```bash
bash "$HT" request "$JOB" control
```

继续使用上轮成功的服务器工具。仓库只保存了启动快照，没有外部验收和固定提示词客户端的完整命令行。复用 `ht05_f01` 的以下三步命令，将任务名和证据路径中的 `ht05_f01` 全部换成 `ht05_c01`，保持 `backend=urma`、`hook=off`。第 1 节已为当前终端导出库路径和 SHA，若另外开终端需恢复相同环境。

| 顺序 | 执行端 | 操作与通过条件 |
|---|---|---|
| 1 | 两端 | 用上轮已适配的 runtime verify，生成本轮各自的 `runtime_verified.json`。实际加载的库 SHA 应与第 1 节相同 |
| 2 | node3 | 沿用原配对流程，读取本轮两端的运行记录，生成 `pair_verified.json`，确认 `pass=true`、任务名正确 |
| 3 | node3 | 固定提示词客户端只跑一轮，128 请求、最大并发 128、输入和输出各 128 tokens、temperature 0、ignore_eos、request_rate inf、额外预热 0 |

若工具仍在匹配旧版 `transport initialized`，确认使用了上轮适配后的工具目录。出现库映射 `(deleted)` 时停止并保存日志，不在运行中替换库。

**node3 压测结束后**检查结果。要求 128/128 成功、基础检查通过、历史输出差异为 0。若失败也保留结果，不要在同一服务上追加第二轮。

```bash
python3 - "$UCCL_RUN_ROOT/$JOB/urma_off/rank0/metrics/performance/check.json" <<'PY'
import json, sys
with open(sys.argv[1]) as f:
    d = json.load(f)
for key in ("output_throughput", "duration", "mean_ttft_ms", "mean_tpot_ms"):
    print(key, d["metrics"][key])
if (d["pass_basic_checks"] is not True or d["request_count"] != 128
        or d["checks"]["request_failed"] != 0
        or d["checks"]["output_differs_from_historical_reference"] != 0):
    raise SystemExit("CHECK_FAILED")
print("CONTROL_CLIENT_OK")
PY
```

## 5. 两端收集、停止和回传

两端分别执行，status 返回非零也要单独执行 stop。只对本轮已经启动的任务操作。若失败的是短测且容器仍在运行，将下方 `"$JOB"` 替换为 `"$PROBE"`。

```bash
bash "$HT" status "$JOB"
bash "$HT" stop "$JOB"
```

以脚本打印的 `EVIDENCE` 为准。建议在 `test/vllm_e2e/results/ht_05/` 下按任务名保留下列结构。

```text
ht05_pc01/
  rank0/evidence/
  rank1/evidence/
ht05_c01/
  rank0/evidence/
  rank1/evidence/
  rank0/metrics/performance/
```

- 保留完整 `service.log`、`state.json`、`config.txt`、`ht05.json`、`launch_env.txt`、preflight、watch、短测 events、两端 runtime 校验、本轮 pair 校验和验收请求记录。service.log 完整时可省略 live.log 和重复的 startup.log。
- 正式性能目录保留 `check.json`、`result.json`、`tokens.json`、`client.log`，可沿用原有分片方式。无需上传 home、tmp、cache、nvcc 或动态库。
- 若启动前失败，保留两端失败命令和完整报错即可。

## 6. 分析端使用，服务器无需再测

合并 rank0、rank1 后执行。第一条以 full 为分母，吞吐正值表示 control 更快。第二条以 HT04 为历史参考。

```bash
D=test/vllm_e2e
C="$D/results/ht_05/ht05_c01"
python3 "$D/ht_diag/compare.py" "$C" --reference "$D/results/ht_05/ht05_f01"
python3 "$D/ht_diag/compare.py" "$C" --reference "$D/results/ht_04/ht04_u05"
```

先核对输出、实际 SHA 和调度。调度一致时比较满并发解码的 90 步总耗时、低于 200 ms 的步数和 TPOT。HT04 有 27 步低于 200 ms，full 为 0 步。第 40～63 步是历史观测区间，新一轮的快速区间可能移动。

- 若 control 恢复较高吞吐且快速解码步骤重新出现，下一步才考虑单独验证 guard4，区分两项改动。
- 若 control 仍接近 full，优先核对共同的库、运行环境和解码波动。若机器再次重启或调度不同，单独标注，不将单轮差值归因给某个开关。
