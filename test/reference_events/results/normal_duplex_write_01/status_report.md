# DUPLEX_WRITE 测试执行报告

## 测试信息

- **测试名称**: DUPLEX_WRITE（双向 GPU WRITE 与 FADD 隔离对照）
- **测试文档**: `test/reference_events/DUPLEX_WRITE.zh-CN.md`
- **代码提交**: `081388e8` test(normal): compare bidirectional GPU writes with and without notifications
- **执行日期**: 2026-12-01
- **执行节点**: 141.61.17.202 (RANK=0, master) + 141.61.17.204 (RANK=1, worker1)
- **内核**: `6.6.0-gdr_f00955680_diag`（两端一致）
- **任务名**: `normal_duplex_write_01`
- **端口**: 34500–34511

---

## 执行过程

### 阶段一：环境准备

1. 两端同步代码到 `081388e8`
2. 部署 GPU 空闲检测 watcher 脚本（`/tmp/duplex_write_watcher.sh`），等待 vLLM 进程退出后自动执行测试
3. 两端各有一个 `VLLM::Worker_DP` 进程占用 GPU 显存（202: PID 487021, 42592 MiB; 204: PID 208772, 42580 MiB），经确认不属于本次测试，保留未 kill

### 阶段二：自动触发

- vLLM 进程于 `00:04` 开始退出，`00:07` 两端连续 2 次确认 GPU idle
- Watcher 自动执行 check + run

### 阶段三：测试运行结果

| 轮次 | 后端 | 节点 | 结果 | 备注 |
|------|------|------|------|------|
| urma_r1 | URMA | 202+204 | ✅ PASSED | rc=0, 所有 checks=True |
| urma_r2 | URMA | 202+204 | ✅ PASSED | rc=0, 所有 checks=True |
| urma_r3 | URMA | 202+204 | ✅ PASSED | rc=0, 所有 checks=True |
| rdma_r1 | Verbs | 202+204 | ❌ FAILED | fingerprint mismatch |
| rdma_r2 | Verbs | — | ⛔ 未执行 | rdma_r1 失败后脚本退出 |
| rdma_r3 | Verbs | — | ⛔ 未执行 | 同上 |

**URMA 3 轮全部通过**，verbs 微测在第一轮即失败。

---

## 失败分析：rdma_r1 fingerprint mismatch

### 错误现象

两端 `notify_worker.py` 报相同错误：

```
RuntimeError: micro peer configuration/status mismatch: fingerprint
```

PAIR_STOP: `local={'stage': 'micro_done', 'job': 'rdma_r1', 'rc': 1} peer={'stage': 'micro_done', 'job': 'rdma_r1', 'rc': 1}`

### 根因：开发者代码 bug

文件 `test/verbs_baseline/micro_driver.py`，代码顺序错误：

```python
# 第 50 行：构建 request 字典（此时不含 peer_fingerprint）
request=dict(module=str(module), ..., fingerprint=meta, ...)

# 第 46 行：写入 request.json —— peer_fingerprint 尚未设置！
(case/'request.json').write_text(json.dumps(request,indent=2))

# 第 50 行：设置 peer_fingerprint —— 在写入之后，为时已晚
if isolation:
    request['peer_fingerprint']=shared
```

`shared_fingerprint(meta)` 函数会移除 `ifname` 和 `hca`（这两个是本地拓扑信息，两端不同），生成用于对端比较的共享指纹。但由于 `request.json` 在 `peer_fingerprint` 设置之前就已写入，`notify_worker.py` 读取时找不到 `peer_fingerprint` 字段，回退到 `r['fingerprint']`（即 `meta`，包含本地 `ifname`/`hca`），导致两端指纹不匹配。

### 两端指纹差异

| 字段 | 202 (node0) | 204 (node1) |
|------|-------------|-------------|
| ifname | enp40s0 | enp34s0f5u1u4 |
| hca | rocep161s0f0 | rocep40s0f0 |

其余所有字段（suite, threads, kernel, repeat, warmups, samples, gid_index, diagnostics SHA 等）完全一致。

### 验证

- 202 `request.json`: `has peer_fingerprint: False`
- 204 `request.json`: `has peer_fingerprint: False`
- 两端 `fingerprint.ifname` / `fingerprint.hca` 不同（本地拓扑），其余一致

### 修复方案

将 `micro_driver.py` 第 50 行 `request['peer_fingerprint']=shared` 移到第 46 行 `request.json` 写入之前。用户已批准此修复，但因服务器断联尚未执行。

### 影响

仅影响 verbs 后端的 `write-isolation` 微测（isolation=True 路径）。URMA 后端使用不同的代码路径（`urma_mode_parity`），不受此 bug 影响，3 轮全部通过。

---

## 服务器异常事件

### 时间线

1. `00:07` — 两端 watcher 自动触发，check 通过，run 开始
2. `00:09` — rdma_r1 失败（fingerprint mismatch），两端 watcher 结束
3. `~00:30` — 两台服务器同时变得不可达（SSH 超时，TCP port 22 无响应）
4. `~01:40` — 202 重启（uptime 确认）
5. `~00:41` — 204 重启（uptime 确认，比 202 早约 1 小时）
6. `~02:57` — 两端恢复 SSH 可达

**注意**: 本次重启非测试方操作。推测原因可能是 vLLM 进程内存压力导致系统 OOM 重启，或运维侧操作。测试期间的 watcher 进程和 `/tmp/ssh_proxy_cmd.sh` 在重启后均丢失。

---

## 当前设备状态

### 202 (master, RANK=0) — ✅ 已恢复

| 检查项 | 状态 |
|--------|------|
| uptime | 1h19m（约 01:40 重启） |
| boot_id | 已变化（确认重启） |
| Kernel | `6.6.0-gdr_f00955680_diag` ✓ |
| /dev 权限 | 666 ✓（已修复） |
| setpci GPU `20:00.0` | 0060 ✓（已修复） |
| setpci NIC `a0:08.0` | 0060 ✓（已修复） |
| uburma 设备 | 全部存在 ✓ |
| mx-smi GPU | MetaX C500, 860/65536 MiB, Available, no process ✓ |
| /tmp/ssh_proxy_cmd.sh | **缺失**（重启丢失，待重新上传） |
| git HEAD | `081388e8` ✓ |

### 204 (worker1, RANK=1) — 🔴 GPU 不可用

| 检查项 | 状态 |
|--------|------|
| uptime | 2h18m（约 00:41 重启） |
| boot_id | 已变化（确认重启） |
| Kernel | `6.6.0-gdr_f00955680_diag` ✓ |
| /dev 权限 | card0 666 ✓；renderD128/card1 **不存在** |
| setpci GPU `20:00.0` | 0060 ✓（已设置） |
| setpci NIC `20:10.0` | 0060 ✓（已设置） |
| uburma 设备 | 全部存在 ✓ |
| **mx-smi GPU** | **"No available devices were discovered"** 🔴 |
| /tmp/ssh_proxy_cmd.sh | **缺失**（重启丢失） |
| git HEAD | `081388e8` ✓ |

### 204 GPU PCIe 链路诊断

- `lspci` 中 GPU 总线 `21:00.0` **完全不存在**
- 桥 `20:00.0` 链路状态: `Speed 2.5GT/s, Width x1, DLActive-`（链路训练未完成）
- 物理 Presence 检测: `PresDet+`（GPU 物理在位）
- 启动 dmesg: `METAX.PCI.INFO found 0 metax pcie devices`（boot 阶段就未枚举）
- metax 内核模块已加载，但找到 0 个 PCIe 设备

### 204 已尝试的软件恢复（均失败）

1. `setpci -s 20:00.0 CAP_EXP+28.w=0060` — MPS 修复，GPU 未出现
2. `echo 1 > /sys/bus/pci/rescan` — 总线 21:00.0 未出现
3. bridge `remove` + `rescan` — 桥恢复，GPU 仍未出现
4. `setpci CAP_EXP+10.w=0020` 强制 PCIe link retrain — 链路仍 `2.5GT/s x1, DLActive-`

**结论**: 204 GPU PCIe 链路训练在 boot 阶段即失败，属于固件/BIOS 级问题，软件无法修复，**需要重启 204 让 BIOS 重新训练 GPU PCIe 链路**。

---

## 已收集的测试数据

`test/reference_events/results/normal_duplex_write_01/` 目录下包含：
- check_verbs（预检 verbs）
- check_urma（预检 urma）
- urma_r1, urma_r2, urma_r3（3 轮 URMA 微测，全部通过）
- rdma_r1（verbs 微测，fingerprint mismatch 失败）

每轮包含两端的 `micro_samples.jsonl`、`micro_summary.jsonl`、`status.json`、`plan.json`、`bench.log`、`console` 等。URMA 3 轮数据完整可用，verbs 数据因 bug 不可用。

---

## 待办事项

1. **重启 204 恢复 GPU**（需用户确认）—— 当前等待用户指示
2. 重启后 204 恢复检查：setpci 0060、chmod 666、重新上传 `/tmp/ssh_proxy_cmd.sh`、验证 mx-smi 正常
3. 修复 `test/verbs_baseline/micro_driver.py` fingerprint bug（用户已批准）
4. 清理失败的 `normal_duplex_write_01` 结果
5. 重新执行 DUPLEX_WRITE 全部 6 轮测试
6. 收集结果，运行 `summarize_duplex_write.py`，提交推送

---

## 结论

- URMA 双向 GPU WRITE 微测功能正常，3 轮全部通过，数据已收集
- Verbs 微测因开发者代码 bug（`request.json` 写入顺序）无法运行，修复方案已确认
- 204 服务器因非测试原因重启，重启后 GPU PCIe 链路未正确初始化，需重启恢复
- 202 服务器已完全恢复正常
