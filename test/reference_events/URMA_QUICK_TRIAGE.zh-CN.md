# URMA 建连快速排查

**现在先执行第 1 步，两端各跑一次即可。** 本轮要确认 UB 服务实际加载的配置，以及两台机器选用的物理设备和 EID 是否符合拓扑。全部是查询命令，无需启动 GPU 测试。最近一次 `normal_duplex_write_04` 已通过 PCIe Atomic 和 GPU 权限预检，两端仍在 `urma_bind_jetty` 失败。此前主机内存 RC 也复现了同类错误，原样重跑的信息量有限。 [最新短测报告](results/normal_duplex_write_04/status_report.md) · [主机内存复现](results/normal_duplex_write_host_rc_02/status_report.md)

## 1. 两端采集拓扑和启动配置

进入仓库根目录，使用 Bash。两端设相同的 `CHECK`，用新任务名保存结果。202 设置 `RANK=0`，204 设置 `RANK=1`。设备和 GPU 地址取自最近一次运行。

| 节点 | `RANK` | UDMA | 控制网口 | GPU PCI / 上游桥 |
| --- | --- | --- | --- | --- |
| 202 | 0 | `udmac1d1e2` | `enp33s0` | `0000:26:00.0` / `0000:20:08.0` |
| 204 | 1 | `udmac0d1e2` | `enp34s0f5u1u4` | `0000:21:00.0` / `0000:20:00.0` |

```bash
RANK=0  # 204 改成 1
CHECK=urma_quick_check_01
case "$RANK" in
  0) DEV=udmac1d1e2 IFACE=enp33s0 GPU=0000:26:00.0 BRIDGE=0000:20:08.0 ;;
  1) DEV=udmac0d1e2 IFACE=enp34s0f5u1u4 GPU=0000:21:00.0 BRIDGE=0000:20:00.0 ;;
esac
OUT="$PWD/test/reference_events/results/$CHECK/node$RANK"

(
  mkdir -p -- "$(dirname -- "$OUT")" && mkdir -- "$OUT" || exit 1
  set +e
  {
    printf 'Node %s, UDMA %s, IFACE %s, GPU %s\n' "$RANK" "$DEV" "$IFACE" "$GPU"
    hostname
    date -Is
    uname -r
    cat /proc/sys/kernel/random/boot_id
    ip -br addr show dev "$IFACE"

    printf '\n=== UDMA module and EID ===\n'
    for mod in udma ubcore uburma; do
      printf '%s srcversion: ' "$mod"
      cat "/sys/module/$mod/srcversion"
    done
    modinfo -n udma
    for file in eids/eid0 dynamic_eid; do
      printf '%s: ' "$file"
      cat "/sys/class/ubcore/$DEV/$file"
    done
    timeout 30s urma_admin show --dev "$DEV"
    printf 'show_dev_rc=%s\n' "$?"
    timeout 30s urma_admin show topo
    printf 'show_topo_rc=%s\n' "$?"

    printf '\n=== UB configuration and startup logs ===\n'
    systemctl show ubm_config.service ubm.service ubse.service \
      -p Id -p ActiveState -p SubState -p FragmentPath -p DropInPaths -p ExecStart
    journalctl -b -u ubm_config.service -u ubm.service -u ubse.service \
      --no-pager -n 150

    printf '\n=== GPU PCI path, bridge Atomic and device nodes ===\n'
    if GPU_PATH=$(readlink -e "/sys/bus/pci/devices/$GPU"); then
      printf '%s\n' "$GPU_PATH"
      if [[ "$(basename -- "$(dirname -- "$GPU_PATH")")" == "$BRIDGE" ]]; then
        printf '%s DevCtl2: ' "$BRIDGE"
        setpci -s "$BRIDGE" CAP_EXP+28.w
      fi
    else
      printf 'GPU PCI path changed. Current GPU inventory:\n'
      mx-smi
    fi
    ls -l /dev/dri
  } > "$OUT/quick_check.log" 2>&1
  printf 'Quick check saved to %s\n' "$OUT/quick_check.log"
)
```

**先提供双方的 `quick_check.log`。** 如果 `show topo` 提示子命令不支持，保留报错和前面的设备输出。若服务日志因权限不可见，请能读系统日志的人补一次同样范围的查询。 [openEuler 拓扑查询说明](https://docs.openeuler.org/zh/docs/24.03_LTS_SP3/unifiedbus/unifiedbus/urma/URMA%20User%20Guide.ch.html)

### 怎么判读

| 看到的情况 | 下一步 |
| --- | --- |
| `eid0` 与此前不同，或启动日志指出配置加载失败 | 核对 `ubm_config` 的实际配置及 UE／portEID 映射。最新两端的 `eid0` 尾段是 `df04:4200` 和 `df00:4200`，更早的失败则用过 `…:0200`。把差异交给初始化配置维护人确认，避免只按尾段改写动态 EID。 |
| 拓扑中有已确认合法的备用 EID，或 sysfs 和管理工具显示不一致 | 先用[同版本 SDK 的 EID 查询工具](eid_inventory.py)核对实际枚举顺序。UCCL 当前使用 SDK 返回的第一项。现有主机 RC 包装脚本固定 index 0，备用端点需要另用已确认的 index 做单次对照。 [UCCL context 选择](../../ep/src/urma_transport.cpp#L244-L275) |
| 驱动、拓扑和加载配置无可验证的新变化 | 复用已上传的故障证据。下一步需要实机 UDMA `A3473D20CABD75A33EAD171` 的匹配构建，或硬件告警 `TP_RCP_INNER_ALM=0x00002006` 的位定义。 [驱动证据](URMA_ENV_RECOVERY.zh-CN.md#最新驱动诊断结果) |

需要核对 SDK 首项 EID 时，在第 1 步的同一终端执行以下命令。用实际运行的构建清单和配套私有 SDK。该工具只编译查询程序，不建 jetty，也不分配 GPU。

```bash
DIAG_HOME=${URMA_DIAG_HOME:-/home/h00918771}
URMA_BUILD=${URMA_BUILD:-"$DIAG_HOME/metax_dev/writes_first_batch_build/urma_v1"}
"${URMA_DIAG_PYTHON:-python3}" test/reference_events/eid_inventory.py \
  --device "$DEV" --output "$OUT/sdk_eid" \
  --include-dir "${URMA_DIAG_INCLUDE_DIR:-$DIAG_HOME/metax_dev/urma_sdk_private_include}" \
  --lib-dir "${URMA_DIAG_LIBRARY_DIR:-$DIAG_HOME/metax_dev/urma_after_kernel_20261029/diag/umdk_private_618957c3/lib}" \
  --build-manifest "$URMA_BUILD/manifest.json"
```

提供 `sdk_eid/eid_inventory.json`。其中 `selected_first_eid` 是独立 SDK 查询得到的首项，`eids` 保存其余候选及索引。

## 2. 有明确环境变更后验证主机内存 RC

恢复已知可用配置或修正路由后，在两端仓库根目录复用已验证的私有库配套 `urma_perftest`。下面按历史二进制 `/tmp/urma_perftest_custom` 写；若路径变化，替换为兼容私有库的实际二进制。两端用同一个新的 `RC_JOB`，202 先启动。

```bash
RC_JOB=urma_quick_rc_01
export URMA_PERFTEST_BIN=/tmp/urma_perftest_custom
bash test/reference_events/urma_host_rc.sh "$RANK" "$RC_JOB"
```

202 打印 `URMA_HOST_RC_START` 后，在 202 另一终端执行 `ss -H -ltn 'sport = :34540'`，确认监听后立即在 204 启动同一命令。若两端都出现 WRITE 结果且 `perftest_rc=0`，进入第 3 步。若仍是 `Failed to bind jetty`，提供双方结果中的 `bench.log`、`status.txt`、`run_window.txt` 和 `connection/kernel_delta.txt`。若只出现 TCP 连接失败，先核对双方启动时间和控制网口。 [脚本与输出](urma_host_rc.sh) · [历史二进制兼容记录](results/normal_duplex_write_host_rc_01/status_report.md#perftest-binary-compatibility-note)

## 3. 主机 RC 通过后验证 GPU 路径

两端仍在同一恢复后的环境中，沿用第 1 步的 `RANK`、`IFACE` 和 `GPU`。用双方一致的新任务名启动 128-token 短测。

```bash
export URMA_DIAG_GPU_PCI="$GPU"
bash test/reference_events/run_same_kernel_gap.sh --study write --action run \
  --part smoke --job urma_quick_gpu_01 --node-rank "$RANK" --ifname "$IFACE"
```

两端均打印 `SAME_KERNEL_WRITE_SMOKE_PASSED` 后，再做[正式 WRITE／FADD 对照](DUPLEX_WRITE.zh-CN.md#两端执行正式微测)。若短测失败，提供双方 `urma_quick_gpu_01/urma_smoke/` 中的应用日志和内核增量。
