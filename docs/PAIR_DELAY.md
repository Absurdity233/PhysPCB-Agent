# USB-C 双向传播时延与连续参考地

[交互复查图](envmon-link-review.html) · [时延配置](physpcb.envmon-link-delay.json) · [全程逐段严检](physpcb.envmon-link-delay-strict.json) · [几何等长对照](PAIR_MATCH.md)

## envmon 保存后结果

时延方案通过本例的三工况检查、官方重铺铜、保存后复算和重开 DRC。**全程逐段严检未通过。** 两种估算方法均显示时差缩小，但只有快速公式满足配置的 0.05 ps 目标。两种方法对时差方向的判断也存在差异，不能从本例推断实物板已达到该精度。

| 保存后指标 | 上轮等孔数 | 本轮时延补偿 |
| --- | ---: | ---: |
| 三工况、双方向最大绝对时差，快速公式，ps | 1.0412 | 0.0091 |
| 同一几何的二维微带场解对照，ps | 1.3341 | 0.2450 |
| 最大平面长度差，mil | 0.000081 | 6.328373 |
| 两组 DM / DP 主路径孔数 | 6 / 6 | 6 / 6 |
| 主路径最长足宽参考地缺口，mil | 121.82 | 106.88 |
| 达标共用截面内连续足宽横向覆盖，mil | 8.26 | 20.76 |
| 电阻后底层可估平行段的横向足宽覆盖总长，mil | 86.54 | 99.14 |
| 上述平行段按长度加权的标称阻抗估值，Ω | 118.95 | 129.89 |
| 改铜面积，限 72 mm² | 71.4151 | 71.4443 |
| 过孔变更，限 16 处 | 15 | 15 |
| 重铺铜 / 重开 DRC 错误数 | 0 / 0 | 0 / 0 |

上一轮的时差是对已签核 PCB 补算的结果，当时未设置时差限值。本轮调整 DM 的折返长度，在两个方向分别多走 6.328373 和 6.328352 mil。标称条件下，A 组 DM / DP 估算时间分别为 287.6309 / 287.6294 ps，B 组为 271.3073 / 271.3057 ps。表中保留小数用于复算对照。

| 工况 | 快速公式 DM − DP，A / B，ps | 二维场对照 DM − DP，A / B，ps |
| --- | ---: | ---: |
| 标称 | +0.00157 / +0.00156 | −0.24503 / −0.24504 |
| 峰值薄铜 | −0.00903 / −0.00903 | −0.23218 / −0.23218 |
| 加宽 | +0.00907 / +0.00907 | −0.23100 / −0.23100 |

### 复查位置和代价

- **连接器与迁孔**。搜索比较了 7 组可行换层布置，共有 14 条补偿前后记录。USB_DM_C 原孔从 (387.8005, 353.7695) 移至 (360.5440, 381.0260) mil，移动 38.5465 mil。新增孔位于 (494.0773, 356.2695) 和 (522.0773, 356.2695) mil。
- **邻线与补地**。LED_STATUS 等长转角移位 4.275 mil，打开 USB_DM 对面地铜通路。电阻后通过 R7.2 边缘搭接延长连续地铜。局部补铜计费约 3.3380 mm²。22 个网络保持拓扑，锁区器件位移为 0 mm。
- **主干截面**。未收缩调宽范围的对照方案两次 DRC 均无错误，保存后改铜达到 72.3354 mm²，超出预算被拒签。精简方案保留换层出口调宽，撤去其他固定间距窗口调宽，因此底层平行段加权估值变差。两段换层出口标称估值为 109.06 和 113.95 Ω，仍超过 99 Ω。主干的连续横向覆盖也只占 69.33 mil 中的 20.76 mil。加权估值仅描述局部平行段。
- **严格对照**。严格运行对同一候选报告覆盖不足、最长缺口超限、横向缺地、截面偏差和未配对路径，三个工况均未通过。恢复再次拒签，两次均保留原板，未送往编辑器。

## 适用范围

这一选项用于双层板、两个插接方向、明确标注串联器件和独立支路的差分链路。保留原有共孔分叉、同一根线在两个方向上都较短、正交引出和可编辑普通通孔等限制。需要几何等长时继续使用 [balanced 配置](physpcb.envmon-link-balanced.json)。两种方案的长度验收条件不同。

### 计算与决策

1. 从每个方向的源端追踪实际走线树。在 envmon 上，分别追踪 U1 经 R1 / R2 至 J1 的 A7 / A6、B7 / B6。独立 U5 支路和器件内部均不计入路径。
2. [时延模型](../src/physpcb/physics/pair_delay.py)逐段复用[微带线模型](../src/physpcb/physics/impedance.py)的有限铜厚修正与 Hammerstad–Jensen 有效介电常数。在每个工况下，按实际线宽与铜厚分别计算每段的 `长度 × √ε_eff / c`。通孔按两层之间的介质厚度与体介电常数计穿板时间。对该板的 1.51 mm 介质、εr = 4.5，单孔约为 10.685 ps。
3. 如有已去除穿板传播项的等效寄生数据，可显式指定每孔附加串联电感和并联电容。单端匹配阻抗取差分目标的一半，记为 R。小信号一阶附加时间为 `(L/R + RC)/2`。不填时额外两项均取零。示例没有过孔提取数据，两极共用同一参数，等孔数时该项在时差中抵消。
4. [布线搜索](../src/physpcb/agent/pair_match.py)从几何等长解出发，对每组可行换层孔位计算两种插接方向的有符号时差。把最早和最晚工况的补偿长度取中点，限幅后重求连接器共孔和折返，再从四位小数的坐标重建路径。每组孔位最多计算四轮。先比较超过时差上限的量，再优先保留有换层出口调宽的方案，比较共用段的预计最长缺口、最低覆盖率和时差。预估覆盖剔除新孔和换层段的避让范围。
5. [邻线调整](../src/physpcb/agent/pair_relief.py)可以把低速邻网通孔前的一部分斜段提前，保持端点、总长和原接点。仅在最长足宽缺口缩短、各网覆盖率无回退、实读主地可达、拓扑和锁区检查均通过时保留。另可在指定的表贴地焊盘边缘搭接横向铜带，保留焊盘内部，复查接触面积和足宽通路。
6. 优化器独立重读候选和官方保存板，按各自工况重算时延、最长缺口及连续横向覆盖。查看 `pair_review.link.delay`、`official.verified_corners[].pair_checks` 和候选的 `pair_route.link.tuning.matching.delay_search`。正的 `signed_skew_ps` 表示配置中第一条线较慢。搜索预览不参与最终验收。

### 示例限值

下列限值是本例的探索设置，未引用 USB 合规规范。省略 `matching.delay` 即沿用几何匹配。

| 相对 `optimization.pair_routing` 的路径 | 示例 | 含义 |
| --- | ---: | --- |
| `link.matching.delay.max_skew_ps` | 0.05 | 每一工况、每个方向均须满足的估算时差绝对值上限 |
| `link.matching.delay.max_trials` | 8 | 最多比较的换层方案数，可填 1 至 32 的整数 |
| `link.matching.delay.via_excess_l_nh`、`via_excess_c_pf` | 省略 | 可选、每颗通孔相同的额外寄生参数，分别为 nH 和 pF |
| `link.matching.max_skew_mil` | 8 | 独立的平面长度差上限，原等长配置为 0.001 |
| `link.matching.max_via_shift_mil`、`equal_via_count` | 40、true | 迁孔上限与两方向过孔数约束 |
| `link.matching.spread_only` | true | 省去固定间距窗口的普遍调宽，保留共用横移区与换层出口的局部调宽 |
| `link.matching.max_reference_gap_mil` | 112 | 主路径最长足宽平面缺口上限 |
| `link.matching.min_supported_in_band_mil` | 18 | 电阻后共用、估值达标的单段连续足宽横向覆盖下限 |
| `joint.parallel_relief` | true | 仅对 `movable_nets` 中的可编辑低速网试移转角，本例增加 LED_STATUS |
| `return_path.pad_anchors` | U1.49、R7.2 | 允许边缘搭接的地焊盘 |
| `return_path.max_detours`、`corridor.max_area_mm2` | 3、3.6 | 联合搜索的邻网数量与局部补铜预算，原配置为 2 和 3.25 |

## 复现

使用 [holdout 清单](holdout/manifest.json)中的原始 envmon 工程，每次使用全新输出目录。配置中的各负载电流和工况是示例假设。普通配置的 `--strict` 要求所有已配置条件都满足。第二条优化额外要求全程覆盖、零缺口和逐段 90 Ω ±10%，预期返回 1。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-link-delay.json --autonomous --strict --checkpoint-search --out tmp_out/delay-final
physpcb optimize $src --config docs/physpcb.envmon-link-delay-strict.json --autonomous --strict --no-verify-cli --checkpoint-search --out tmp_out/delay-strict
```

本次首次送审时调用超时。以下是从原始工程和完整冻结候选恢复的命令，窗口设置仅对当次命令有效。恢复记录中 `search_reused=true`，搜索耗时为零。如果首次运行已签核，可跳过恢复，并将下方复查图命令中的 `delay-signed` 改为 `delay-final`。

```powershell
$sha = (Get-Content tmp_out/delay-final/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json).delivery_checkpoint.sha256
$previous = $env:PHYSPCB_CLI_WINDOW
try {
    $env:PHYSPCB_CLI_WINDOW = "visible"
    physpcb optimize $src --config docs/physpcb.envmon-link-delay.json --strict --resume-delivery tmp_out/delay-final --checkpoint-sha256 $sha --out tmp_out/delay-signed
} finally {
    $env:PHYSPCB_CLI_WINDOW = $previous
}
```

依次按[固定孔](PAIR_LINK.md#复现)和[几何等长](PAIR_MATCH.md#复现)说明生成四套对照工程。以下命令核对配置、工程哈希、保存后拓扑、改铜预算、各工况和正式签核记录，再生成可离线打开的复查图。

```powershell
python scripts/build_link_review.py tmp_out/link-main tmp_out/link-wide --planar tmp_out/match-compact --balanced tmp_out/match-final --delay tmp_out/delay-signed --field-delay
```

`--field-delay` 用单根微带线的二维静电场有限体积解替换快速公式的有效介电常数，其他路径与通孔假设保持相同。该对照用于评估模型敏感性，不改变配置的签核条件。两种模型都未求解缺地、斜段耦合、过孔附近电磁场、焊盘、器件和支路反射，无法证明电气等时、眼图或 USB 合规性。

| 本次本地归档 | PCB SHA-256 |
| --- | --- |
| 原板 | `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7` |
| 时延方案与严格对照的共同送审前候选 | `13295a4ac2f6b4aa96890668bbf2f33751d13c6140c002f41d516751efe4f121` |
| 时延方案官方保存板 | `4e9fd5e382b05d12671ef1a7fb29f0b95dd4e0bc771ea8d18fb57748f22eb0f1` |
