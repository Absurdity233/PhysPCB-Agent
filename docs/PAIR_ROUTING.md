# 差分对协同重布线与 envmon 签核

[打开交互式走线复查图](envmon-pair-review.html) · [工程配置](holdout/envmon.json) · [发布审计](RELEASE_AUDIT.md)

`envmon` 的双层板回归已通过工程交付检查。嘉立创重铺、保存和重开 DRC 均为零，交付文件的三工况独立复算通过。**全程 USB 信号完整性仍未验证。** 两处局部平行区的公式估算超限，主干在对面主地铜的中心线投影覆盖率为零。参考面不连续会影响局部模型的适用性。

## 复现正式交付

使用[冻结清单](holdout/manifest.json)中的 `WXFffff666/envmon` 提交 `ccb7ccaa8c1e30a428f1ec6712163128324ae328`，目录 `eda/EnvMon-v3`。可通过[发布审计](RELEASE_AUDIT.md)的 `--fetch --verify-cli` 下载并检查锁定的工程。已有快照时运行下列命令，输出目录须全新。嘉立创专业版客户端需能加载目标 PCB。

```powershell
$src = "tmp_out/rc-sources/envmon"
$out = "tmp_out/envmon-signoff"
physpcb optimize $src --config docs/holdout/envmon.json --autonomous --checkpoint-search --strict --out $out
if ($LASTEXITCODE -ne 0) { throw "检查本轮优化报告，禁止交付未签核工程" }
$r = Get-Content -LiteralPath "$out/optimization.json" -Raw -Encoding UTF8 | ConvertFrom-Json
if ($r.delivery.signed_off -ne $true) { throw "没有官方签核" }
$r.official.verified_corners | Select-Object name, drop_mv, temp_c, dfm, return_path_violations, impedance_checks
$r.official.design_limits.checks
$r.pair_review.parallel_sections
$r.pair_review.trunk_reference_pct
$pcb = Join-Path $r.best_project "pcb/PCB-EnvMon.epcb2"
if ((Get-FileHash -LiteralPath $pcb -Algorithm SHA256).Hash -ne $r.best_sha256) { throw "交付文件已变化" }
$r.best_project
$r.best_sha256
```

上面的文件相对路径仅适用于这份快照。原 PCB UUID 为 `4c58b10297fd4f24`，原 PCB SHA-256 为 `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7`。每次以当次报告的哈希核对当次保存的文件。若只需离线回归，添加 `--no-verify-cli` 并检查 `delivery.offline_passed`，此时不会获得官方签核。

## 算子边界

[选路算子](../src/physpcb/agent/paired_route.py)只处理已知双层叠层、阻抗偏高、两个网络各有两个普通信号过孔的差分对。在目标层每侧须为一条 45° 线连接一条水平或垂直引出线，两侧平行同向，短线在弯道外侧。按端点图识别无分支链，拒绝缺孔、锁网、锁线、禁止加宽或不允许修剪的覆铜。其他拓扑可以继续尝试原有的调宽和修复策略。

1. 以引出方向建立局部坐标系，保留四个信号过孔和原折点。按网络汇总各层走线长度。宽度、过孔、介质和封装引起的延迟差未包含在几何长度差里。
2. 在有限集合内联合改变两线中心线、外侧长度补偿和内侧引出收窄位置。用原走廊中心距反算相邻等宽平行段宽度。按工程默认铜间距、差分间距及蚀刻上界检查新铜、障碍与板边。主干局部估算和全网估算均需通过线宽偏差筛查。可行解优先保留较长的相邻平行区。
3. 两线及覆铜预览在同一沙盒事务内写入。读回核对锁区、拓扑、长度差和阻抗，失败则整体回滚。再分配共享回流孔。独立复算仍检查全部工况、回流、制造和预算。编辑器保存后复核两线几何与信号过孔，重开后校验文件稳定性。
4. `candidates[].pair_route` 记录搜索与主干估算。`pair_review` 来自最终文件，列出长度差、同层最小线间距、等宽平行区及逐段对面主地铜投影。几何覆盖率可用于定位缺口，不能替代高频回流或眼图分析。

## 实测回归

使用[原配置](holdout/envmon.json)的五负载、八个锁定器件与 `JLC02161H-2L` 叠层。原板最差工况有 6 项 DFM 和 23 项必检回流问题。[仅调宽的历史对照](SHARED_RETURN.md)最差为 123.29 Ω。协同重布线对 `USB_DM/USB_DP` 枚举 72 组几何参数，将该网络对的走线长度差从约 3.902 mm 降至 0.0001 mm 以内。最宽工况线间距为 6.106 mil，差分最小间距为 6 mil。

| 工况 | 原板全网估算 | 保存后全网估算 | 压降 | 温升 | DFM | 必检回流 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| nominal | 177.84 Ω | 97.02 Ω | 12.718 mV | 0.105 °C | 0 | 0 |
| peak_thin | 181.01 Ω | 98.14 Ω | 15.931 mV | 0.153 °C | 0 | 0 |
| wide | 174.79 Ω | 95.92 Ω | 12.340 mV | 0.101 °C | 0 | 0 |

上述数值来自保存后的工程复算。增加 9 个地孔，预算 16 个。保存后改铜 55.5280 mm²，预算 60 mm²。锁区位移为 0 mm。该回归板已参与开发，保留[历史留出结果](HOLDOUT.md)，不计入新的盲测通过率。

用相同文件在内存中收紧预算进行负对照。改铜上限降至 55 mm² 后，保存前的 50.7208 mm² 可以通过，保存后的 55.5280 mm² 被拒绝。过孔上限降至 8 个时，保存前后都被拒绝。这也是交付必须重读编辑器保存结果的原因。

## 局部截面与参考地

项目既有阻抗门禁使用全网长度加权平均宽度和线段中点估计间距。下表另取最终文件中同层、等宽、平行且投影相交的线段，按实际宽度和边缘间距估算，并用仓库的二维静电场求解器做独立对照。两列模型均按无限延伸、参考地连续的理想微带截面计算。

| 位置 | 线宽 mil | 间距 mil | 平行长度 mil | 公式估算 | 二维场解 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 顶层引出 | 24.89 | 6.6060 | 23.6220 | 110.68 Ω | 89.49 Ω |
| 底层远距平行区 | 69.00 | 92.7642 | 44.4337 | 114.44 Ω | 116.92 Ω |
| 底层相邻主干 | 58.59 | 19.3586 | 47.9496 | 90.00 Ω | 93.22 Ω |

可用下列 Python 片段从当次报告复算二维对照值。

```python
import json
from pathlib import Path
from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
from physpcb.physics.impedance import JLCPCB_STACKUPS

report = json.loads(Path("tmp_out/envmon-signoff/optimization.json").read_text("utf-8"))
stack = JLCPCB_STACKUPS["JLC02161H-2L"]
for section in report["pair_review"]["parallel_sections"]:
    check = solve_2d_cross_section_impedance(
        structure="MICROSTRIP_DIFF", w_mil=section["width_mil"],
        spacing_or_gap_mil=section["gap_mil"], h_mil=stack.h_mil,
        er=stack.er, t_mil=stack.t_mil, render_svg=False,
    )
    print(section["lines"], check.formula_ref_ohm, check.z0_or_zdiff_ohm)
```

主干两段对面主地铜投影均为 0%。缝合孔可满足本配置的必检回流规则，仍无法提供连续的参考面。串联器件另一侧的 `USB_DP_C` 和 `USB_DM_C` 不在本次差分长度与阻抗统计内。短段、弯角、过孔、非等宽耦合及器件两侧的端到端通道仍需独立复核。
