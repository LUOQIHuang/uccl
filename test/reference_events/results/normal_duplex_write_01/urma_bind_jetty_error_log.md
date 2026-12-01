# DUPLEX_WRITE URMA bind_jetty 错误日志

## 日期: 2026-12-02

## 问题

DUPLEX_WRITE 测试 (`--study write`) 在 urma_r1 轮次两端同时失败：
```
RuntimeError: urma_bind_jetty failed: rc=4096 (Unknown error 4096)
```

## 现象

- 两端 URMA 微测在 `session.connect()` 阶段失败
- dmesg: `ubcore_session_timeout: Session 1 timeout` → `ubcore_exchange_tp_info: Failed to send create req message` → `uburma_cmd_bind_jetty_ex: bind jetty failed, ret: -1`
- `urma_admin show dev udmac*d1e2 jetty`: `Failed to recv netlink msg, ret:-28`
- **重启后仍然失败** — 与之前 MATCHED_RELIEF 时重启能修复的情况不同

## 环境变化

服务器多次重启后，PCI 拓扑和 HCA 名发生变化：

| 参数 | 202 旧值 | 202 新值 | 204 旧值 | 204 新值 |
|------|----------|----------|----------|----------|
| GPU PCI | 0000:21:00.0 | 0000:26:00.0 | 0000:21:00.0 | 0000:21:00.0 |
| GPU 桥 | 20:00.0 | 20:08.0 | 20:00.0 | 20:00.0 |
| HCA 名 | rocep161s0f0 | rocep161s0f0 | **rocep40s0f0** | **rocep161s0f0** |
| OOB 接口 | enp40s0 | enp33s0 | enp34s0f5u1u4 | enp34s0f5u1u4 |

**关键变化**: 204 的 HCA 名从 `rocep40s0f0` 变为 `rocep161s0f0`，与 202 相同。

之前 URMA 能工作时（第一次 DUPLEX_WRITE 的 urma_r1-3 全部通过），两端 HCA 名不同。
现在两端 HCA 名相同，URMA TP 建立失败。

## 已验证正常的组件

- GPU 两端 MetaX C500, idle, Available ✓
- RoCE 端口两端 PORT_ACTIVE, LinkUp, 100 Gb/sec ✓
- 跨节点 RoCE ping (192.168.17.x) 0% 丢包 ✓
- RoCE GID index 3 两端都有值 ✓
- /dev 权限 666 ✓
- setpci GPU + NIC 桥 0060 ✓
- URMA 设备 udmac1d1e2 (202) + udmac0d1e2 (204) 存在 ✓
- URMA EID 全部 ACTIVE (8 个 EID 每端) ✓
- bonding_dev_0 包含 udmac0d1e2,udmac1d1e2 ✓
- git HEAD 两端 32ab734f ✓
- check 阶段两端 SAME_KERNEL_WRITE_CHECK_PASSED ✓

## 已尝试的恢复（均失败）

1. 重启两台机器 — 重启后 urma_r1 仍然 bind_jetty rc=4096
2. modprobe -r ubcore — 模块 in use 无法卸载
3. 清理旧结果重新运行 — 同样失败

## 分析

URMA `bind_jetty` 调用 `ubcore_exchange_tp_info` 与对端交换 TP 信息。dmesg 显示 `Tx status error` 在 `ubmad_send_work_handler` 中，说明 URMA 底层传输（通过 ipourma 接口）发送失败。

可能原因：
1. HCA 名变化导致 URMA 设备到网络端口的映射不正确
2. URMA TP 建立依赖的 RoCE GID 或网络路径在重启后配置不匹配
3. URMA 驱动需要额外的配置步骤来适配新的 HCA 名

## 建议

需要开发者或 URMA 驱动专家确认：
1. HCA 名变化后 URMA 设备是否需要重新配置
2. URMA TP 建立是否依赖特定的 RoCE GID 或接口名
3. 是否需要在重启后运行 URMA 初始化脚本

verbs 后端不受此问题影响（fingerprint bug 已在 32ab734f 修复），但 URMA 后端无法运行。
