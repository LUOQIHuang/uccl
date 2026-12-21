# 新服务器双机复测 Normal 和通信算子

测量连续 Dispatch + Combine 并检查缓冲区复用，请按[双机 Normal 总时延复测](PAIR.zh-CN.md)执行。

进一步验证缓存 Dispatch 的 QUIET 开销，请按[双机 QUIET 对照实验](QUIET.zh-CN.md)执行，可直接沿用本页配置。

每台机器选一张 MetaX GPU，各运行一个进程。两台可以选不同的物理卡、不同的网卡和不同路径的 Python。测试沿用交接分支的 Normal GPU 命令、Proxy 和后端，比较 verbs + DMA-BUF 与 URMA P2P。默认两侧 fence 开启，可额外测试只关闭 rank 1 的 Normal tail FADD fence。

## 1. 两端分别准备环境

在 `codex/urma-normal-handoff` 仓库根目录操作。两端需要同一版代码、配套的 MetaX 驱动、MACA/cu-bridge、MetaX PyTorch（含 MCCL 和 FP8 支持）、Python 3.10+、numpy、nanobind、setuptools、ninja、g++，以及 ibverbs、libnl、libnl-route、numa 开发包。URMA 还需要兼容 GPU P2P 的内核驱动、用户库、provider 和 SDK 头文件。脚本不修改系统驱动、PCIe 设置或系统 Python。

```bash
git branch --show-current
git rev-parse --short HEAD
D=test/server_retest
bash "$D/run.sh" inventory
cp -n "$D/env.example.sh" "$D/local.sh"
vi "$D/local.sh"
```

`inventory` 打印 GPU 与 PCI 地址、IPv4、URMA 设备、verbs 端口及非零 GID、可见的 SDK 路径。找不到 `mx-smi` 时先加载本机 MACA 环境。填写各自的 `local.sh`，脚本会自动读取。共用仓库时不要共用同一份配置，可在两端分别设置 `export RETEST_CONFIG=/本机绝对路径/配置.sh`，文件内容参照模板。

| 配置 | 如何选择 |
| --- | --- |
| `RETEST_RANK` | 主机填 0，对端填 1 |
| `RETEST_MASTER`、`RETEST_IFACE` | 前者两边都填 rank 0 的可达 IPv4，后者填各自用于建连的本地接口名。两端 IP 要不同 |
| `RETEST_GPU`、`RETEST_GPU_PCI` | 分别填本机分配到的单个卡号、同一张卡的完整 PCI 地址。例如 `2` 与 `0000:45:00.0`。两端可以各不相同。进程只暴露一张卡，内部统一使用逻辑 0。按实际 PCI 地址复核，选错即停止 |
| `RETEST_PYTHON` | 直接填能导入 MetaX torch 的解释器路径，保留虚拟环境的 bin/python 路径 |
| `MACA_PATH`、`CUCC_TARGETS` | 本机 MACA 目录和该卡对应的 cucc 目标。模板按之前 C500 的 `xcore1000` 填写，换型号请按本机工具链修改 |
| `RETEST_HCA`、`RETEST_GID` | 仅 verbs 需要。端口 1 要 ACTIVE，填精确 HCA 名和可互通的 GID 索引。RoCE 使用同一可达网络上的 v2 GID。要求支持原生 FADD |
| `RETEST_URMA_DEVICE` | 仅 URMA 需要。填 `/dev/uburma/` 下的直连设备名，排除 bonding。后端采用设备的首个 EID，先确认两端设备互通 |
| `URMA_INCLUDE_DIR`、`URMA_LIBRARY_DIR` | 仅 URMA 需要。前者直接含 `urma_api.h`、`urma_types.h`，后者直接含 `liburma.so`。两端使用一致 SDK。额外依赖通过 `RETEST_EXTRA_LIBS` 指定 |
| `RETEST_PORT` | 默认 36500，每个子任务递增 1。还需允许 UCCL Proxy、MCCL 的动态 TCP 连接 |

在调度系统中只使用获分配的设备。检查时如进程仍可见多张卡或者实际 PCI 地址不一致，先核对卡号映射和调度器掩码。

## 2. 编译和本机预检

两端都执行。只有一种后端时，把本节及后续的 `BACKEND` 统一改为 `verbs` 或 `urma`，无需准备另一后端的运行设备。新开终端重新设置 `RUN` 和 `BACKEND`。

```bash
RUN=test/server_retest/run.sh
BACKEND=both
bash "$RUN" build --backend "$BACKEND"
bash "$RUN" check --backend "$BACKEND" --job server_check_01
```

每个后端应显示 `BUILD_OK`、`CHECK_OK`。核对输出的 GPU PCI 地址和 OOB IP。预检不发跨机请求，只有下一步能确认双端建连、注册和传输。构建目录在 `test/server_retest/build/<主机名>/<后端>/<指纹>/`。自动复用同配置构建。若更新驱动或编译器后需要重编，使用新的 MACA 路径或设置新的 `RETEST_BUILD_TAG` 并在后续步骤保持一致。

## 3. 先短测，再正式测

以下每条双机命令均由 **rank 0 先启动，rank 1 随即启动**。两端在每一步使用相同任务名和选项，等两边均显示 `RETEST_PASSED` 再进行下一步。重跑要换新任务名。共享目录下按 node0、node1 分开保存。

```bash
# 短测。128 tokens/端，保留 Normal 正确性校验，算子只测 4 KiB WRITE。
bash "$RUN" smoke --backend "$BACKEND" --job server_smoke_01

# 正式复测。两个后端的默认配置，4096 tokens/端，3 轮。
bash "$RUN" run --backend "$BACKEND" --job server_full_01
```

想一次覆盖历史优化和单向、双向对照时，短测通过后直接用下方命令**替换**上面的正式复测，避免重复基线。适用于 `both` 或 `urma`。单向只影响独立数据算子，完整 Normal 仍是双向。

```bash
bash "$RUN" run --backend "$BACKEND" --job server_matrix_01 \
  --fence compare --tokens 128,4096 --directions duplex,0to1,1to0 \
  --warmups 5 --samples 20 --repeats 3
```

只跑部分项目时按需选一条。默认编译产物通用，无需再编译。`plan` 可代替 `run` 在本机打印任务顺序，不访问设备。

```bash
# 只测 Normal，不依赖独立算子测试的运行成功
bash "$RUN" run --backend "$BACKEND" --suite normal --tokens 4096 --job normal_01

# 只测算子，含两个单向和一个双向
bash "$RUN" run --backend "$BACKEND" --suite ops --job ops_01 \
  --directions duplex,0to1,1to0 --sizes 4096,229888,459264 --samples 50

# 如需复测不同 token 数
bash "$RUN" run --backend "$BACKEND" --suite normal --job tokens_01 \
  --tokens 64,128,256,512,1024,2048,4096
```

## 4. 测量内容与边界

| 项目 | 测量范围 | 如何读数 |
| --- | --- | --- |
| Normal Layout | 原始 `get_dispatch_layout` | GPU Event 包住整个 API |
| Normal Dispatch | 缓存 handle，FP8 和 BF16，NVL chunk 4、RDMA chunk 32 | 包含缓存通知及主 kernel。没有独立 notify 时延 |
| Normal Combine | BF16，NVL chunk 4、RDMA chunk 12 和 16 | 两种配置分列，比较时固定同一 chunk |
| WRITE | GPU 发布 → Proxy → 跨机写 → 同 FIFO 确认返回 | 每端 1 条或并发 32 条，默认每条 4096、229888、459264 B |
| ATOMIC / FADD | 每条通道对远端独立的 64 位计数器加 1，标记为 Tail，等同 FIFO 确认 | 校验对端所有计数器的累计增量，包括未参与的通道 |
| WRITE+FADD | 每通道先发 WRITE，紧接对应 tail FADD，两者之间无 CPU 完成等待 | 核对最终 payload 与计数。该校验不能证明每一轮的远端可见顺序 |
| QUIET | 空载单次调用生产 `nvshmemi_ibgda_quiet` | verbs 4 条、URMA 32 条控制命令。反映完整空载调用成本 |
| BARRIER | 双端生产 `nvshmem_sync_with_same_gpu_idx` 进入至返回 | 包含等待对端到达，不能视为单向链路时延 |
| marker | 每个参与 FIFO 单发一个 QUIET 并等待 | 单独列出测量附带的确认开销，区别于上面的完整 QUIET |

- Normal 固定每节点 1 个 rank、24 SM、hidden 7168、256 experts、top-k 8、top-k groups 2、按 rank 设种子。复用 [test_internode.py](../../ep/bench/test_internode.py) 的正确性检查及调用，只缩小调优范围并换用整次 API 计时。两后端独立编译，4 个 Proxy，每个 8 条 FIFO，每 FIFO 的软件在途上限为 8，关闭内部绑核和自适应睡眠。
- 数据算子与 Normal 使用相同的 [GPU 入口](../../ep/include/uccl_ibgda.cuh) 和 [Proxy](../../ep/src/proxy.cpp)。单向、双向都有独立的单通道和 32 通道测试。32 通道每个发送端一批 32 条，并发组统计整批完成时间。双向时双方各提交一批，单向时仅选定方向的发送端计时。
- 普通数据命令在 Proxy 收集时就会弹出 FIFO。为等待按序回收，[测试 kernel](operators.cu) 在每个参与 FIFO 末尾追加 QUIET 并等它确认。数据项包含 GPU 发令、Proxy、后端和该确认开销。多个通道的确认会竞争同一个 Proxy，不能直接减去 marker 当作设备净时延，也不要用整批时间除以 32 当单条延迟。测试不在完整 Dispatch 内插这些确认。
- `--fence compare` 额外运行 URMA rank 1 tail-off。仅关闭 rank 1 的 Normal Tail FADD fence，rank 0、Head 和屏障保持默认。WRITE 仍为 RELAX、FADD 仍为 STRONG。每轮反转上一轮的后端顺序。此项用于验证历史候选优化在新服务器上的效果。
- [构建脚本](build.py) 在私有源码副本增加 GPU 测试入口和设备查询，按进程隔离本机屏障名，禁止旧脚本批量清理其他任务的共享内存。不会安装或覆盖原 EP 模块。

## 5. 看结果和回传

每次正式任务默认独立运行 3 轮。每点预热 5 次，计时 10 次，丢首样本，保留 9 次。每次采样前两端同步，计时区间内不插入进程组同步。配对统计先对同索引的两端本地耗时取最大值，再算均值、P50、P95、CV。单向只看发送端。短测仅用于验收，不做性能结论。

两端请各保留 **`test/server_retest/results/<任务名>/node0/` 或 `node1/` 整个目录**。结果目录可直接纳入 Git，构建树、动态库和本机 `local.sh` 无需上传。

| 文件 | 内容 |
| --- | --- |
| `status.json` | 两端均需 `passed`。失败时保留已完成子任务，不能把部分结果当完整对照 |
| `summary.csv` | 各配置跨轮均值、各轮均值的中位数和范围、最高轮内 CV、吞吐 |
| `comparison.csv` | 有配套对照时生成。差值 = target − baseline，百分比相对 baseline，正值表示 target 更慢 |
| `rounds.csv` | 每轮每点的双端时延、有效样本数、P50/P95、CV，以及各端有效带宽 |
| `case*/` | `case.json` 配置及构建指纹、`runtime.json` 实际设备和库、`console.log`、`samples.jsonl` 双端原始样本、`passed.json` 校验通过记录 |

Normal 使用原 benchmark 的逻辑字节公式，含本地路由，FP8 含 scale。GB/s 用每端逻辑字节数除以该端 API 平均用时。独立 WRITE 和 WRITE+FADD 只计每个发送端的 WRITE 有效字节。两类带宽都不能当作物理端口线速。`batch_items_per_second` 按每发送端每批请求或请求对数除以整批配对均值计算。计时方式和设备环境有变化时，优先在新任务内比较两个后端。

## 6. 失败处理

- 构建失败提供对应 `build.log` 和终端错误。若仅新增算子 kernel 编译失败，先在两端对 `build`、`check`、`smoke`、`run` 各步追加 `--suite normal --normal-only-build`，使用新的任务名，可单独编译和运行 Normal。
- 预检失败先核对 `runtime.json`、卡号及 PCI、HCA/GID、SDK 和实际加载库。脚本记录旧环境常见的 P2P bridge 与 runpm_link 状态，不硬编码旧内核版本或 PCI 端口。
- 建连或运行失败先看两端第一个失败的 `case*/console.log`。核对两端提交、任务参数、设备对、路由及 TCP 可达性。单个子任务默认超时 1200 秒，可用 `--timeout` 调整。另一后端可单独运行。
- 本地无 GPU 自检使用 `python3 -m unittest discover -s test/server_retest -v`。自检覆盖任务计划、私有源码生成、计时归并、方向及失败处理。设备编译和性能由双机结果验收。
