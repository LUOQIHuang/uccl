# ht_03 · 双机 vLLM HT 的 verbs Dispatch 超时排查

**本轮请执行 [HT05 control 同库补测](HT05_CONTROL.zh-CN.md)。** 首次构建与历史对照见 [HT05 full](HT05.zh-CN.md) 和 [HT04 URMA c12](HT04.zh-CN.md)。

**复现 ht_03 时先跑第 1、2 节。** 两端都用原来的 ht_02 容器和 EP 库，第一轮不编译、不加载模型。用短测试确认是否能在 vLLM 以外复现，再按第 3 节决定下一条命令。只有短测试通过的配置才进入完整服务验收。

## 1. 两端各准备一次

适用于 node3 / 141.61.10.45 / rank 0 和 node4 / 141.61.10.47 / rank 1。两端各用物理 GPU 1，目标 PCI 地址 `0000:26:00.0`，容器内逻辑 GPU 0。使用 `rocep165s0f0`、GID 3、DMA-BUF、RO=1，保持原来的 Combine 配置 `20,10,256,16,128`。不要和别的测试同时占用设备。

**依赖原服务器上的完整启动工具目录。** 仓库里的 [ht_02 启动快照](../results/ht_02/harness/launch.sh) 只有 launch.sh。这里复用该快照和服务器现有的 common.sh、preflight.sh、guard.sh、watch.sh、placement.py、check_policy.sh 及它们的依赖。保留原来的 Docker 镜像、目录挂载、CPU 绑定、SHA 校验和设备看护，不修改原启动器和共享库。

在两端拉到本次提交后，进入仓库根目录。用之前能跑 ht_02 的账号和环境执行。若不知道工具目录，先找候选路径。

```bash
find /home/h00918771 -name guard.sh -type f -print 2>/dev/null |
while IFS= read -r file; do
  p=$(dirname "$file")
  if [[ -f "$p/placement.py" && -f "$p/check_policy.sh" && -f "$p/common.sh" ]]; then
    printf '%s\n' "$p"
  fi
done
```

把下面的目录换成上一步确认的原工具目录。若此前有自定义 `UCCL_BUILD_ROOT`、`UCCL_UMDK_ROOT`、`UCCL_MODEL_ROOT`、`UCCL_RUN_ROOT`，沿用原值。两端都执行以下命令。

```bash
export HT_PKG=/替换为原启动工具目录
export HT=test/vllm_e2e/ht_diag/run.sh
git rev-parse --short HEAD
cat /proc/sys/kernel/random/boot_id
bash "$HT" check ht03_check
```

两端 Git 版本一致，预检应显示 `PREFLIGHT_OK`。互换刚打印的 boot ID。node3 填 node4 的值，node4 填 node3 的值。如果原预检也要求这个变量，先导出再执行 check。

```bash
export UCCL_PEER_BOOT_ID='对端本次开机的完整boot-id'
```

每轮两端使用相同的新任务名、模式和配置。脚本按主机名选择 rank。不要重复使用已有任务名。短测试用 TCP 29637，若被占用，两端设置同一个空闲端口，例如 `export HT_PORT=29638`。完整服务仍用原来的 23345 和 28100。

## 2. 首轮短测试

两台机器在 1 分钟内分别执行同一条命令。等待两个终端返回。默认 420 秒超时，只停止该任务自己的短测容器。日志从启动时即开始保存。

```bash
bash "$HT" probe ht03_p01 stock
```

[probe.py](probe.py) 使用运行时的 deep_ep.Buffer，双向 BF16，每端 256 tokens、hidden 2048、60 个专家、TopK 4、每轮重新生成 handle。输入是带来源、行号和轮次标记的合成数据。默认 20 SM 分成 10 条通道，通道 9 负责行 234～255。

| 通道 9 实际发往对端的 token 数 | 目的 |
|---:|---|
| 10 | 只覆盖槽 0～9，避开故障槽 |
| 11 | 第一次覆盖槽 10，也是这批最后一个 token |
| 12 | 槽 10 后还有一个 token |
| 22 | 该通道全部发往对端，覆盖多个 WRITE |

前 8 轮逐个等待 Dispatch 和 Combine 完成。后 4 轮仅按事件建立流依赖，连续提交后统一检查，保留 API 内部原有的 CPU 等待。每轮校验全部 BF16 数据、转换后的本地专家编号、权重和 Combine 结果。**短测没有执行真实模型，不能用它代替服务验收或比较性能。**

两端均应看到 `flags: []`、`checked: 12`、`probe_pass: 1`、`container: exited`。核对 device.bdf 和实际的 dispatch 配置。若出现 `GPU_BDF_UNCONFIRMED`，说明运行时没有返回可验证的物理卡地址，保留设备日志。若容器未启动，先处理 preflight、guard、路径或端口问题。不要跳过看护。

## 3. 按首轮结果选择下一条命令

| 观察 | 下一步 | 可以回答的问题 |
|---|---|---|
| 原配置短测两端通过 | 跑下方 A | 真实模型预热在哪一次 API 调用停止推进 |
| 原配置出现相同 epoch 超时，或 A 重现原故障 | 跑下方 B | 改变 WRITE 分批能否绕开异常 |
| 原配置只有异步连续提交失败，或 A 出错而两组短测都通过 | 跑下方 C | 强制等待每次调用结束是否改变结果 |
| 任一校验错误、GPU 不匹配、环境或导入错误 | 先保留证据并停止这轮 | 避免把错误输出或环境失败当成通信问题 |
| 原配置或候选配置已通过短测及带记录的服务验证 | 跑第 4 节 | 去掉观察代码后能否独立运行 |

### A. 原始 vLLM 工作负载，记录调用顺序

两端执行。命令在容器启动后返回，模型预热仍在进行。首次启动可能超过 13 分钟。

```bash
bash "$HT" trace ht03_t01 stock
bash "$HT" status ht03_t01
```

可反复执行 status。只在 node3 出现 `startup_seen: true` 后发请求。node4 为 headless，通常没有该标记。

```bash
# 仅 node3
bash "$HT" request ht03_t01
```

**进入下一轮前，两端都要保存状态并停止本轮容器。** 如果 node3 已报 CPU 超时，给 node4 留约 2 分钟输出 GPU 错误，或看到 epoch 报错后立即收集。脚本只操作与本轮 ID 一致的容器，不删除容器和目录。status、stop 在识别到异常时可能返回非零，分别执行。

```bash
bash "$HT" status ht03_t01
bash "$HT" stop ht03_t01
```

### B. 保持接收环容量，改动 WRITE 分批

两端执行。该配置仍然保留原有的同步、FADD、有效性校验和超时保护。

```bash
bash "$HT" probe ht03_p02 c12
```

若通过，在两端执行以下命令，然后按 A 的方式检查、请求和停止，把任务名换成 `ht03_t02`。

```bash
bash "$HT" trace ht03_t02 c12
```

| 配置 | Dispatch 设置 | 实际接收槽数 | 槽 10 落在第几次 WRITE |
|---|---|---:|---|
| stock | 不覆盖运行时，仓库默认 20,24,256,6,128 | 132 | 第 2 次 |
| c12 | 20,24,256,12,132 | 132 | 第 1 次 |
| c16 | 20,24,256,16,128 | 128 | 第 1 次 |

[Config 构造函数](../../../ep/include/ep_config.hpp#L48-L57) 会按发送批量向上取整。只有 stock 的实测参数符合上表，才能把 c12 当作固定容量对照。分批改变也会影响通知次数和时序。若只有 c12 能跑通，它是候选规避方案，不能据此断言 WRITE 长度错误。**只有 stock 和 c12 都复现时**，可补 `bash "$HT" probe ht03_p03 c16`，同时变动接收布局和批量。通过后才考虑对应的 trace、serve。

### C. 定位异步等待与数据标记

两端执行。在首 256 次 Dispatch 和首 256 次 Combine 的返回处增加 GPU 同步，记录 GPU 完成边界和通道 9 远端行数。按 A 的方式收集并停止。

```bash
bash "$HT" sync ht03_s01 stock
bash "$HT" status ht03_s01
```

[观测代码](audit.py) 在同步诊断和前 8 轮短测中尝试对卡住超过 3 秒的 Dispatch 另开流，读取槽 9、10、11 的发送和接收标记，最多 3 次。设备挂死、运行时阻塞或 scratch 未暴露时可能读不到。普通 trace 不增加设备同步，也不做旁路读取。trace 和 sync 只记录各算子前 256 次调用。同步模式只用于诊断。

| 证据 | 可以得出的判断 |
|---|---|
| `enter` 后未见 `returned` | 该 API 未返回，可结合 notify 计数器超时排查。前一轮异步工作也可能尚未完成 |
| `returned` 后没有 `gpu_done` | 仅在 sync 或短测前 8 轮有意义。设备同步未完成，可能包含其他流 |
| `route.covers=true` | 该端通道 9 本轮确实应发送槽 10。node3 的 send 对应 node4 的 recv |
| `calibration` | 首轮短测覆盖槽 10 时的正常快照。检查两端高 24 位，若不符先确认布局 |
| `slot_sample` | 数组中间是槽 10。正确条件是 `raw & 0xffffff00 == 0xb00`，低 8 位是路由信息 |
| `reader_begin` 后没有样本 | 取样未完成，不能判定数据丢失 |
| 只有 sync 成功 | 提高异步时序或缓冲区复用的排查优先级，不能直接证明原因 |

相同槽位跨轮复用，标记只编码槽序号。两端不能只靠相同时间、相同槽号或相同标记判定同一条 WRITE 成功。两端 API 序号可能相差一轮。GPU 已看到 tail 并进入标记检查，也不能证明是哪一次 FADD 使它推进。

## 4. 不加观察代码的最终验收

以下以 c12 为例。若原配置恢复，改用 stock。先停止所有之前的诊断服务。**使用原始 EP 库**，不要使用第 6 节的重编译库。

```bash
# 两端
bash "$HT" serve ht03_final01 c12
bash "$HT" status ht03_final01
# node3 显示 startup_seen=true 后，仅在 node3 执行
bash "$HT" request ht03_final01
```

serve 保持 ht_02 的 DeepEP HT 后端与模型参数，不注入 Python 记录器。request 检查 /health，再发两次固定算术请求，期望两次严格返回 42。仅格式不同要看原始回复。之后沿用 ht_01 的外部压测客户端做原始 128 请求验收，核对 128/128、输出 token 校验和、双端日志无超时或 Trap。仓库没有该客户端的完整运行环境，两个请求通过只代表基础服务可用。正式验收结束后两端各执行一次。

```bash
bash "$HT" status ht03_final01
bash "$HT" stop ht03_final01
```

## 5. 需要上传的内容

每个实际运行的任务只需要两端打印的 `EVIDENCE` 目录。默认路径为 `/home/h00918771/vllm-ht-4547/<任务名>/verbs_off/rank{0,1}/evidence/`。保留 config.txt、ht_diag、preflight、guard、watch.log、state.json、events-*.jsonl、service.log 和 request-*.json。如果 service.log 已完整，live.log 可以省略。若容器提前退出且没有 service.log，请保留 live.log。正式压测再附请求结果摘要与输出校验。无需上传模型、库、缓存、完整输入或显存。

离线复核时可直接传包含 rank0 和 rank1 的目录。发现故障会返回非零。

```bash
python3 test/vllm_e2e/ht_diag/review.py test/vllm_e2e/results/ht_02/attempt2_1312_full_container_logs
```

## 6. 可选的实际 WRITE 打点

**仅当同一槽位反复失败，且已具备原始编译环境时使用。** 前面所有步骤都无需这一节。Python 的 target 是按源码推算的偏移。要看到真实提交地址，需要在独立副本上编译 [wr_build.py](wr_build.py) 的打点。与原有二进制可能存在构建差异，不用于性能对比。

先在两端原有 aarch64 Python 3.10、MACA 3.7、torch、nanobind、编译器、verbs 和私有 UMDK 开发环境里执行。继承原构建的 `MACA_PATH`、`CUCC_TARGETS`、`URMA_INCLUDE_DIR`、`URMA_LIBRARY_DIR`，不要在共享安装上覆盖文件。目标目录必须尚不存在。若只有推理镜像，先发第 5 节证据即可。

```bash
export NEW="$HOME/ht03-wr-build-01"
python3.10 test/vllm_e2e/ht_diag/wr_build.py "$NEW"
```

在两端**新开子 Shell**，用刚才实际生成的库计算 SHA，保留原来的预检。两端确认源码和构建环境一致。先跑短测，只有短测不复现时才按 A 跑完整 trace。停止诊断任务后退出子 Shell 恢复原库。

```bash
bash
export UCCL_BUILD_ROOT="$NEW"
export UCCL_EXPECTED_SO_SHA=$(sha256sum "$NEW/out/runtime/uccl/ep.cpython-310-aarch64-linux-gnu.so" | awk '{print $1}')
bash "$HT" check ht03_wrcheck
bash "$HT" probe ht03_wr01 stock
# 如需完整模型，在此子 Shell 中执行 trace、status 和 stop 后再 exit
exit
```

- `HT_SRC` 在 [发送协调 warp 发布 WRITE 前](../../../ep/src/internode.cu#L1164-L1190) 读取 node3 通道 9 槽 10 的实际标记，打印相对 MR 的源偏移、目的偏移、长度与标记在本次 WRITE 内的偏移。GPU printf 可能延迟或丢失。
- `HT_POST` 在 [verbs 提交后](../../../ep/src/rdma.cpp#L1885-L1902) 打印目标偏移在 18～22 MiB 的 WR、QP、地址偏移、实际字节数及返回码，覆盖当前两种布局。该范围也可能有 Combine 写入。rc=0 只证明本地提交被接受，不代表完成或对端可见。
- 以 BF16、2048、TopK 4、132 槽为例，步长 4144 B，node3 发送标记偏移 10438692，node4 接收标记偏移 20831844。核对 `delta + 4 <= bytes`，并对照源和目的区间。[接收端](../../../ep/src/internode.cu#L1405-L1447) 按高 24 位校验。review 中 matching_posts 只统计同一地址和长度出现过多少次，不进行逐轮因果配对。不能把没有日志等同于没有提交。

所有模式均保留原始 epoch 校验、屏障和超时保护。不要通过跳过标记检查、伪造 tail 或关闭设备看护来获得成功结果。
