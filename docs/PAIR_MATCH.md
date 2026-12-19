# 全链路差分等长、过孔迁移和参考地

需要按各工况的估算时差调整布线时，请参见[时延与连续参考地](PAIR_DELAY.md)。下文记录原有平面等长配置。

[打开四套工程的交互复查图](envmon-link-review.html) · [68 mm² 平面等长](physpcb.envmon-link-planar.json) · [72 mm² 平面等长与等孔数](physpcb.envmon-link-balanced.json) · [固定孔基线](PAIR_LINK.md)

envmon 的两种 USB-C 插接方向都已达到 **0.001 mil 以内的布线中心线长度差**。两套新工程按各自配置通过了嘉立创重铺铜、保存后物理复算和重开 DRC，锁区器件位移均为 0 mm。两套都未达到全程连续参考地和逐段 90 Ω ±10% 的严格要求。数值反映 PCB 文件几何和理想参考面截面估值，无法证明传播时延一致、眼图合规或实物阻抗合格。

## 如何选方案

- 需要两条主路径都经过相同数量的通孔时，选 72 mm² 配置。它移动一颗信号孔，并在 DM 侧增加两颗换层孔，两个方向均为 6 对 6。代价包括额外换层、改铜面积增加，以及底层平行区域的横向地铜覆盖减少。
- 全板改铜限额为 68 mm² 时，可选平面等长配置。这套方案保留了较多的横向地铜和原来的信号孔数差。只调宽主动横移的共用窗口，其他窗口沿用原有线宽，底层平行段的阻抗估值偏差较大。
- 若要求全程逐段达标或要求确定的传播时延，两套均不可直接交付为该类结果。先在复查图中选择「连接器与迁孔」，再切换方案对照原孔位。点表格里的缺口长度，可定位每个网络的最长缺口。

## 保存后几何对照

三列均从同一份 envmon 原工程独立求解。路径按照 U1.26 / U1.27 到 R1 / R2，再从电阻另一端追踪至 J1。A 组为 A7 / A6，B 组为 B7 / B6。原板两组的长度差分别为 26.98 和 128.43 mil。固定孔方案曾把电阻前的两线拉齐，却放大了 A 组全链路长度差。

| 保存后指标 | 上轮固定孔 68 mm² | 平面等长 68 mm² | 等长与等孔数 72 mm² |
| --- | ---: | ---: | ---: |
| A 组长度差，mil | 175.644012 | 0.000081 | 0.000081 |
| B 组长度差，mil | 20.229960 | 0.000048 | 0.000048 |
| 每组 DM / DP 主路径信号孔 | 4 / 6 | 4 / 6 | 6 / 6 |
| USB_DM_C 最长足宽参考地缺口，mil | 130.76 | 106.29 | 106.29 |
| USB_DP_C 最长足宽参考地缺口，mil | 109.15 | 108.87 | 109.15 |
| USB_DM_C 足宽平面覆盖率 | 44.29% | 48.48% | 42.74% |
| USB_DP_C 足宽平面覆盖率 | 55.22% | 54.35% | 55.19% |
| 电阻后底层平行投影长度，mil | 430.91 | 430.91 | 393.76 |
| 上述投影中足宽横向覆盖长度，mil | 141.50 | 141.51 | 86.54 |
| 上述投影按长度加权的标称截面估值，Ω | 126.62 | 141.38 | 118.95 |
| 估值达标的共用截面连续横向覆盖，mil | 8.26 | 8.26 | 8.26 |
| 全板改铜面积，mm² | 64.2438 | 67.7270 | 71.4151 |
| 全板过孔变更数，限 16 | 10 | 13 | 15 |
| 重铺铜 / 重开 DRC 错误数 | 0 / 0 | 0 / 0 | 0 / 0 |

几何残差保留六位小数用于核对数值求解。它远小于制造精度。主路径计长排除 U5 支路、孔壁和电阻内部。网络级平面覆盖统计含 U5 支路，检查已接地铜面向内收缩 3 mil 后的投影。主路径缺口按两组插接方向分别去掉支路、跨转角合并、遇换层或串联器件分开计量。两套新方案的最差主路径缺口均为 **121.82 mil**，出现在电阻前 USB_DM 上。

平行投影长度和加权值只统计电阻后底层同层可估截面。在 72 mm² 方案中，DM 新增换层使部分原平行段离开该统计范围，A 组 DM / DP 仍有约 697 / 743 mil 没有可估平行投影。加权值不可当作全链路等效阻抗，也不能据此得出新增过孔改善信号完整性的结论。

### 重点复查的截面

| 72 mm² 方案 | 平行长度，mil | 足宽横向覆盖，mil | 标称，Ω | 峰值薄铜，Ω | 加宽，Ω |
| --- | ---: | ---: | ---: | ---: | ---: |
| 换层出口，宽 14.29 / 14.10 mil | 48.29 | 22.43 | 108.66 | 112.78 | 105.41 |
| 出口后的窄处，宽 8.29 / 20.10 mil | 25.60 | 25.60 | 112.67 | 117.32 | 109.04 |
| 共用主干，宽 21.90 / 20.10 mil | 69.33 | 8.26 | 95.17 | 98.50 | 92.39 |

换层出口的两段在调宽前按同一二维电容矩阵求解器估得 140.38 / 145.29 / 136.66 Ω，调宽后三工况均向 90 Ω 靠近，仍超出 99 Ω 上限。主干的 69.33 mil 平行区虽在三工况均满足估值范围，但其中仅 8.26 mil 同时具有连续足宽的横向地铜。模型未求解过孔、弯折、连接器、支路反射和缺地环境的三维电磁场。

## 求解和验收

1. [链路追踪](../src/physpcb/physics/pair_link.py)从每组指定引脚重建原生线段树。两个方向共用的路径只能增加相同长度，单靠主干调距不能同时纠正 A、B 两组不同的偏差。
2. [连接器等长](../src/physpcb/agent/pair_match.py)在焊盘行的局部坐标系中求共用过孔位置和长臂折返高度。按允许净距和实际缺地长度筛选折角与回折宽度，保持支路、焊盘端点和旧接点。信号孔从 (387.8005, 353.7695) 移至 (363.7082, 377.8618) mil，位移 34.0717 mil。原生孔 ID 保留，按一处移除和一处增加计算改版预算。
3. 等孔数方案在 (494.5269, 356.7695) 和 (522.5269, 356.7695) mil 加入换层孔。两条线采用等高的 45° 斜段，错开回到主干的位置。检查两层孔环净距，按三个工况的场解复核引出段调宽。
4. [连续地铜](../src/physpcb/agent/pair_corridor.py)从可布区域的侧面寻找足宽通路。局部补铜上限由上轮 2.5 调至 3.25 mm²，平面等长与等孔数两套方案分别使用约 2.776 与 2.899 mm²。换层区域另以固定地铜带连接 J1.A12 到 J1.2 的孔环，避免动态铜热焊盘连接在重铺后丢失。保存后复查新铜带、焊盘接触、原板与候选两套拓扑和文件哈希。
5. [逐工况检查](../src/physpcb/physics/pair_link.py)从实际几何独立计算长度差、过孔数、最长足宽缺口和估值达标截面内的连续地铜。不能把多个零散片段相加抵扣连续长度要求。查看 `pair_review.link.matching` 和 `official.verified_corners[].pair_checks`。

### 配置范围

`optimization.pair_routing.link.matching` 为可选配置。仅支持双层板、两个插接方向、同一根线在两个方向都较短、可明确追踪的共孔分叉以及正交引出。普通通孔、等宽末端引线、可编辑且未分组的线段是当前迁孔求解器的适用条件。没有合法方案时保留原工程。省略该配置可继续使用原来固定连接器孔位的流程。

| 字段 | 本次配置与作用 |
| --- | --- |
| `max_via_shift_mil` | 40，限制连接器侧的迁孔距离。上游 `pair_routing.max_via_shift_mil` 仍为 0 |
| `max_skew_mil` | 0.001，每个方向均须满足 |
| `equal_via_count` | 72 mm² 方案开启，允许在较短且恰好少两次换层的路径上增加一对通孔 |
| `ground_tie` | 可选，等孔数方案显式指定表贴地焊盘和接地通孔焊盘 |
| `spread_only` | 可选，平面等长配置只在连接器侧调宽横移窗口。额外启用 `delay` 时可同时强制等孔数，并独立调宽换层出口 |
| `max_reference_gap_mil` | 125，限制两种方向的主路径足宽缺口 |
| `min_supported_in_band_mil` | 8，每个工况至少一处电阻后共用截面在估值范围内，且其连续足宽横向覆盖达到下限 |

### 拒签对照

- [68 mm² 等孔数对照](physpcb.envmon-link-matched.json)与 72 mm² 等孔数方案生成了相同的送审候选。重铺前改铜 65.1536 mm²，官方保存后实测 71.4151 mm²。即使两次 DRC 均为 0，仍因超过 68 mm² 被拒签。
- [严格配置](physpcb.envmon-link-balanced-strict.json)要求全部区段均有参考地、无缺口、估值均在 90 Ω ±10% 内。三工况均报告覆盖不足、主路径或网络缺口、横向断面缺地、截面偏差和未配对路径。断点恢复复用了同一候选，搜索用时 0，两次均未送审。另对签核工程按严格条件复算也未通过。

## 复现

使用 [holdout 清单](holdout/manifest.json)所列的原始 envmon 工程，每条命令使用独立的新目录。CLI 的 `--strict` 要求满足当前配置，逐段严检需加载对应的严格配置。最后三条优化命令预期返回 1。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-link-planar.json --autonomous --strict --out tmp_out/match-compact
physpcb optimize $src --config docs/physpcb.envmon-link-balanced.json --autonomous --strict --checkpoint-search --out tmp_out/match-final
physpcb optimize $src --config docs/physpcb.envmon-link-matched.json --autonomous --strict --out tmp_out/match-limit
$cfg = "docs/physpcb.envmon-link-balanced-strict.json"
physpcb optimize $src --config $cfg --autonomous --strict --no-verify-cli --checkpoint-search --out tmp_out/match-strict
$sha = (Get-Content tmp_out/match-strict/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json).delivery_checkpoint.sha256
physpcb optimize $src --config $cfg --strict --resume-delivery tmp_out/match-strict --checkpoint-sha256 $sha --out tmp_out/match-strict-replay
```

先按[上一轮复现说明](PAIR_LINK.md#复现)生成两套固定孔基线，再运行下列命令。生成器会重读原板、候选和官方保存板，核对签核记录、配置、几何、逐工况截面和缺口位置。

```powershell
python scripts/build_link_review.py tmp_out/link-main tmp_out/link-wide --planar tmp_out/match-compact --balanced tmp_out/match-final
```

交付时仅采用本轮 `delivery.signed_off=true` 的 `best_project` 与 `best_sha256`。以下是本次本地归档的 PCB 哈希。

| 工程 | SHA-256 |
| --- | --- |
| 原板 | `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7` |
| 68 mm² 平面等长，官方保存 | `ef01546b514ac2e182ca86c63b7a96cfd56f77dd70e60752de7e9d34a4d789f4` |
| 72 mm² 等孔数，官方保存 | `cc56781d99387a4a776cb812bfbce89f93d89afa4437d25296e7d2ef61072f16` |
| 等孔数、预算对照及严格检查共用的送审前候选 | `2fa3d5794241124821d0cc151b3e2ddb4bd2c1495a28ae4e76582e9416183a89` |
