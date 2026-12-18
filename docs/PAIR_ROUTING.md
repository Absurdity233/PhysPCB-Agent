# 差分对参考地连续性与分段阻抗

[交互式走线复查图](envmon-pair-review.html) · [焊盘到焊盘配置](physpcb.envmon-chain.json) · [严格配置](physpcb.envmon-chain-strict.json) · [扇出基线](physpcb.envmon-fanout.json) · [原配置](holdout/envmon.json) · [发布审计](RELEASE_AUDIT.md)

**[跨串联器件的链路复核](PAIR_LINK.md)** 延伸至 USB-C 两组引脚，提供独立的链路复查图。下文保留[邻网与参考地联合重布线](PAIR_JOINT.md)及更早阶段的基线。[联合配置](physpcb.envmon-joint.json)的电阻前走线保存后 9 个平行区中有 6 个超出 90 Ω ±10%，最长参考平面中心线缺口 139.58 mil。地焊盘搭接和跨层回流结果见[回流分析](PAIR_RETURN.md)。尚无实板测量或 USB 合规结论。

## 焊盘到焊盘重布线和连续地铜带基线

本例从 U1.26 追踪 USB_DM 到 R1.1，从 U1.27 追踪 USB_DP 到 R2.1。两条链依次经过顶层引出、底层主干、顶层接收。长度统计只计平面走线，不含过孔桶和器件内部长度。

串联电阻后的 USB_DM_C 和 USB_DP_C 还连接保护器件和 USB-C，未纳入双线重布或分段估算。比对输入与保存文件，这两个下游网络的 36 段走线中心线和 6 个过孔均保留。另行执行的多工况 DFM 修复将 USB_DP_C 顶层一段 11.811 mil 长的走线从 5.0 加宽至 5.5 mil。

在 `optimization` 中显式启用以下选项。未配置时，原有扇出策略和交付规则保持不变。

```json
{
  "pair_routing": {
    "nets": ["USB_DM", "USB_DP"],
    "max_via_shift_mil": 0,
    "movable_nets": ["LED_PWR", "LED_STATUS"],
    "full_chain": true,
    "corridor": {"width_mil": 6, "max_area_mm2": 1.25, "stitch": false}
  }
}
```

1. [端点追踪](../src/physpcb/agent/pair_chain.py)按真实焊盘铜形、LINE 端点和普通过孔建图，要求双层、每网两个焊盘、两个换层孔和无分支的单一路径。主干须满足下文的平行折线条件。断链、自交、引出端归属不明及分组铜会排除该策略。搜索保留焊盘接点，为两端产生局部 45° 引出方案，并按两条完整链的长度差重算主干补偿。端点调整和移孔分开试算。回读核对拓扑、锁区、线宽、线距和长度，官方保存后重新追踪链路。
2. [生成地铜带](../src/physpcb/agent/pair_corridor.py)在局部补铜和允许的邻线避让后，合并同层走线并找出缺口，也检查两条中心线均有地铜、线间却开槽的平行区。扣除板边、焊盘、过孔和异网铜的间距后，将可用空间向内缩半个带宽并留出几何余量。优先直连接入有地焊盘的主地铜，必要时在有限范围内用八邻域搜索绕障，检查整条连接及圆角。多边形以实心 FILL 写入，保存后逐一验证形状与接地连通。
3. `width_mil` 取 6 到 100，`max_area_mm2` 是正数，只限本次铜带相对已有地铜增加的估算面积。局部方块、邻线改动、孔环和编辑器重铺产生的变化一并受全板 `design_limits` 约束。可选 `stitch=true` 允许再试一个接地孔，要求两层净空足够、另一层主地覆盖落点且尚有过孔预算。锁地网或禁止换层时跳过生成。
4. 查看 `pair_route.chain` 的焊盘和三段路径、`rerouted_terminals` 的变更端点、`ground_extensions` 的多边形及可选孔位。`pair_review.corridor` 在保存后的对面主地铜上向内缩半带宽，统计中心线穿过剩余区域的长度、占比、最长连续覆盖和最长缺口。折点连续计长，换层重新计长。此宽度统计只供诊断。严格配置另检查中心线覆盖、缺口、平行区横向完整性与截面估值。

### 同一原板的复算结果

| 指标 | 输入原板 | 上一轮扇出签核板 | 本轮全链路签核板 |
| --- | ---: | ---: | ---: |
| USB_DM 中心线覆盖率 | 12.27% | 17.94% | 26.62% |
| USB_DP 中心线覆盖率 | 28.87% | 23.18% | 30.52% |
| 最长中心线缺口 | 262.31 mil | 168.91 mil | 145.42 mil |
| USB_DM 足宽覆盖率 | 9.61% | 13.90% | 22.18% |
| USB_DP 足宽覆盖率 | 26.52% | 18.08% | 23.99% |
| 两线中最长的足宽缺口 | 266.17 mil | 262.79 mil | 151.45 mil |
| 超限平行区 / 可估算平行区 | — | 7 / 9 | 8 / 10 |
| 改铜面积 | — | 58.8247 mm² | 59.0252 mm² |

本轮比较 8 种方案，试算 2,592 组路径。选中方案保留四个信号孔，重布 U1.27、R1.1 和 R2.1 的引出段，保留 U1.26 的原路径。两条线各长约 663.608 mil，长度差小于 0.0001 mm，最宽工况间距 6.106 mil。生成 8 条铜带和 6 块局部补铜，铜带新增面积估算 0.5309 mm²。全板过孔变更 9 次，锁区位移 0 mm。另一次开启跨层补地的试验在重铺后改铜 102.89 mm²，即使两次 DRC 均通过，也因超过 60 mm² 预算而被拒绝。

**复查重点。** 相比输入板，USB_DP 的足宽支撑长度从 129.72 增至 159.22 mil，走线也从 489.15 增至 663.61 mil，足宽比例下降。在这份全链路基线中，USB_DP 最长缺口有 110.04 mil 投影在 U1.49 的两个地焊盘上。主地统计只纳入接入主地的铺铜和实心填充。焊盘、走线、过孔另行显示。USB_DM 的 143.88 mil 缺口穿过 GPIO1 和 I2C_SDA。图中相交长度按实际铜形计算，不包含规则净距。

全网配置保存后标称、峰值薄铜、加宽三工况分别为 97.30、98.43、96.19 Ω。全网和严格运行的重布线候选在送审前 SHA-256 一致。严格运行保留原板，未送审。独立复算全网签核文件时，三个工况均有 8 个平行区超限、0 个未建模，并均未通过中心线覆盖、最长缺口和线间完整性检查。底层平行过渡有 20.60 mil 完整横向覆盖，斜向主干的 59.20 mil 平行区仍无完整覆盖。本次全网签核 PCB SHA-256 为 `4a3ca917826c6e4a3b4c65c7fc079679cc0d7b760063d046b5b9ee13d358fd6c`。

### 复现本轮运行

使用下文的冻结输入工程，给每条命令指定全新的输出目录。第一条期望签核，第二条期望退出码 1，第三条复用严格候选，仍应保留原板。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-chain.json --autonomous --checkpoint-search --strict --out tmp_out/chain-final
physpcb optimize $src --config docs/physpcb.envmon-chain-strict.json --autonomous --checkpoint-search --strict --out tmp_out/chain-strict
physpcb optimize $src --config docs/physpcb.envmon-chain-strict.json --resume-delivery tmp_out/chain-strict --strict --out tmp_out/chain-replay
```

读取本轮 `optimization.json` 的 `delivery.signed_off`、`best_project` 和 `best_sha256`，按下文方法核对保存的 PCB 文件。恢复任务还应有 `delivery_checkpoint.search_reused=true`、`telemetry.timings_s.search_s=0`。

## 开放有限的扇出和参考层修改

在 `optimization` 中设置以下选项。只有显式列出的差分对可尝试信号孔迁移，未设置时保留原信号孔位。启用此项后仍需另行配置下文的交付约束。

```json
{
  "pair_routing": {
    "nets": ["USB_DM", "USB_DP"],
    "max_via_shift_mil": 24,
    "movable_nets": ["LED_PWR", "LED_STATUS"]
  }
}
```

- [信号孔试移](../src/physpcb/agent/pair_fanout.py)在原位方案之外一次只试移一个入口孔。尝试将部分对角线转移到引出层、延长或缩短直引线、在末端增加 45° 折角。保留过孔类型、孔径、端点和两层原连接。位移上限为 0 到 100 mil，填 0 可固定信号孔。移孔按移除和新增两次消耗过孔预算。锁孔、锁网、禁止换层或过孔变更预算不足时跳过迁移。
- `movable_nets` 为空时不动邻线。只允许其中被识别为低速的可编辑直线段避让，保留原有端点和两端方向，跳过中途有接点的线段。每次最多改一条。只有新实心地铜与主地连通、两线覆盖率均不下降、至少一条提高且最长中心线缺口不增加时，才保留绕线。保存后再次比较相关网络几何。
- `candidates[].pair_route` 中的 `fanout_trials` 记录原位和移孔预选，`layouts` 包括试算后被淘汰的形状。`via_move` 仅在选中移孔时出现。`section_refinements` 记录局部调宽和各步最坏绝对偏差，`reference_detour` 记录低速绕线的路径和增益。以上都来自搜索沙盒，实际交付读 `pair_review` 和 `official.verified_corners`。

## 不等宽截面计算

[双导体二维求解](../src/physpcb/physics/pair_field.py)在导体边缘和介质交界布置网格。分别令两根线的电位为 (1, 0) 和 (0, 1)，累加边界通量得到介质与全空气电容矩阵 C 和 C₀。无损准 TEM 模型取 L = C₀⁻¹ / c²，求 Z C Z = L 的正定解。对反向单位电流 d = (1, −1)，差分端口阻抗为 dᵀ Z d。求解器同时返回两套电容矩阵及阻抗矩阵，便于检查互易性。

分段记录标记 `method=matrix_fvm`，`mesh_delta_pct` 为两级网格估值的相对差。超过 2%、矩阵异常或几何超出数值范围时，严格模式按未建模处理。两级网格差只能检查数值稳定性。场解假定连续理想地、均匀截面和足够长的平行线。缺铜、短重叠、过孔、阻焊和三维不连续处仍需独立验证。等宽段沿用原公式判断，图中另列对称截面场解供对照。

## 设置差分对约束

在 `physpcb.json` 的 `optimization` 中加入以下字段。阈值由工程指定。示例采用零缺口、全覆盖和 ±10% 截面估值偏差，供严格回归使用。原有配置省略此项时仍执行原交付判定。

```json
{
  "pair_constraints": [
    {
      "nets": ["USB_DM", "USB_DP"],
      "reference_net": "GND",
      "min_reference_pct": 100,
      "max_reference_gap_mil": 0,
      "max_section_error_pct": 10
    }
  ]
}
```

- 每对填两个不同的实际网名，网名须能由已有阻抗规则识别为同一差分对。目标阻抗沿用该规则。每个信号网只参加一组约束。当前支持双层板，缺少配对、未验证铜形状、地网无对应主铜或叠层不支持时检查失败。
- `min_reference_pct` 按两条网络各自全长的中心线覆盖率取较低值。两条线在所有层均使用指定地网，与地焊盘连通的主覆铜和实心填充才计入投影。不同地网和独立孤岛不能拼接成连续参考面。
- `max_reference_gap_mil` 同时约束中心线的最长连续缺口，以及每个平行区两线中心线之间横截面缺铜的最大连续长度。同层首尾相接的线先合并再量中心线缺口，跨弯角的缺口不会被记录边界截断。线间检查将缺铜多边形投影到平行方向后合并重叠区间，细缝也会计入。换层点由既有回流检查另行处理。
- `max_section_error_pct` 约束同层投影有重叠的平行区。工况复算包含蚀刻偏差和铜厚比例。保守地检查所有平行重叠，包括远距线段。完全缺少平行区、线距小于 2 mil、线宽小于 1 mil 或求解失败都会阻止严格交付。
- `verified_corners[].pair_checks` 列出各对的读数、线段 ID、`sections` 及 `failed`。每个候选、抽样、最终文件和编辑器保存后的复算使用同一检查。查看 `delivery.checks.pair_constraints` 和 `official.delivery`，以最终 `delivery.signed_off` 判断能否按当次配置交付。进入 `REFUSED` 时，顶层数据属于保留的原板，试修结果见 `candidates[].corners[].pair_checks`。

## 复现严格拒签

```powershell
$src = "tmp_out/rc-sources/envmon"
$out = "tmp_out/envmon-strict"
physpcb optimize $src --config docs/physpcb.envmon-strict.json --autonomous --strict --out $out
$code = $LASTEXITCODE
$r = Get-Content -LiteralPath "$out/optimization.json" -Raw -Encoding UTF8 | ConvertFrom-Json
if ($code -ne 1 -or $r.delivery.signed_off -ne $false -or $r.selected -ne "original" -or
    $r.best_sha256 -ne $r.original_sha256 -or $r.official.attempts.Count -ne 0) {
    throw "严格配置拒签回归与预期不符"
}
$r.candidates | Where-Object { $_.pair_route } | ForEach-Object { $_.corners.pair_checks }
```

这组回归中，重布线候选只有差分对约束未通过。没有合规候选时不提交官方复验。`--strict` 控制未通过时的退出码，检查内容由工程配置决定。

## 复现扇出优化与官方复验

使用[冻结清单](holdout/manifest.json)中的 `WXFffff666/envmon` 提交 `ccb7ccaa8c1e30a428f1ec6712163128324ae328`，目录 `eda/EnvMon-v3`。可通过[发布审计](RELEASE_AUDIT.md)的 `--fetch --verify-cli` 下载并检查锁定的工程。已有快照时运行下列命令，输出目录须全新。嘉立创专业版客户端需能加载目标 PCB。

```powershell
$src = "tmp_out/rc-sources/envmon"
$out = "tmp_out/envmon-signoff"
physpcb optimize $src --config docs/physpcb.envmon-fanout.json --autonomous --checkpoint-search --strict --out $out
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

## 求解和复查边界

1. [固定线距调宽与联合选路](../src/physpcb/agent/paired_route.py)在配置分段约束后也会处理全网均值达标的局部失配。原地调宽按实际中心距反算两条线的共同宽度，校验障碍、板边和最宽蚀刻间距。同一条 LINE 面对多个不兼容的线距时，拒绝互相冲突的调宽。
2. 联合选路限于两条无分支链，每条恰有两个普通信号过孔。目标层由一条 45° 线及一条水平或垂直引出线构成，两侧平行同向，短线位于弯道外侧。默认保留四个信号过孔和原折点，改变补偿折返、平行过渡的中心距和宽度、引出收窄位置。优先选择线间有完整地铜且局部估算在容差内的平行区，同时比较超限幅度、未建模长度和参考地缺口。预选分数见 `pair_route.reference_preview`。
3. [局部补铜](../src/physpcb/agent/pair_ground.py)在缺口处试放 24 × 24 mil 的实心地铜，每次在一个参考层最多放两块。候选必须与已有主地铜有实际面积接触，通过板边、异网铜、焊盘、过孔及线宽偏差检查。仅在允许编辑的区域试放，禁止换层或锁定地网时跳过。两线、覆铜修剪和补铜共同回读并校验。失败时回滚。补铜位置记录在 `ground_extensions`，官方保存后复查静态铜形状与接地状态。
4. [物理复算](../src/physpcb/physics/pair_sections.py)从每个工况的铜几何独立计算。[交付复查](../src/physpcb/agent/pair_review.py)基于最终文件，`parallel_sections` 仅列出可估算截面，`unmodelled_sections` 保留其余平行投影。红色虚线表示中心线下缺铜，深绿色轮廓表示新增实心地铜。图中位置按顶面观察，显示简化不参与计算。

## 历史对照 · 原配置和扇出配置

比较同一份输入工程用原配置和扇出配置运行的结果。原配置使用 `docs/holdout/envmon.json` 并另选输出目录。五个负载、八个锁定器件和 `JLC02161H-2L` 叠层保持不变。两份保存文件均通过嘉立创重铺和重开 DRC。以下数据为软件估算，未在实物板上测量。

| 指标 | 原配置 | 扇出优化 |
| --- | ---: | ---: |
| 最长连续中心线缺口 | 185.88 mil | 168.91 mil |
| USB_DP 全长覆盖率 | 21.64% | 23.18% |
| USB_DM 全长覆盖率 | 13.11% | 17.94% |
| 两条斜向主干各自覆盖率（DP / DM） | 19.15% / 10.88% | 19.15% / 22.95% |
| 超限平行区 / 可估算平行区 | 7 / 9 | 7 / 9 |
| 实心地铜补片 | 2 | 7 |
| 保存后改铜面积 | 56.4983 mm² | 58.8247 mm² |

本轮在 11 个原位或移孔方案中试算 3,123 组路径。选中方案保留原信号孔位，新增 9 个地孔，`LED_PWR` 绕行增加 9.94 mil。预算为 60 mm² 和 16 次过孔变更。最宽工况差分线间距 6.106 mil，工程下限 6 mil。网络长度差由约 3.902 mm 降至 0.0001 mm 以内。锁区位移 0 mm。样板已用于开发，不能计入新的盲测通过率。

| 工况 | 输入板全网估算 | 原配置保存后 | 扇出优化保存后 | 优化后压降 | 优化后温升 | DFM | 必检回流 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| nominal | 177.84 Ω | 97.68 Ω | 97.19 Ω | 12.718 mV | 0.105 °C | 0 | 0 |
| peak_thin | 181.01 Ω | 98.80 Ω | 98.31 Ω | 15.931 mV | 0.153 °C | 0 | 0 |
| wide | 174.79 Ω | 96.56 Ω | 96.09 Ω | 12.340 mV | 0.101 °C | 0 | 0 |

严格运行和扇出运行的重布线候选在交付前具有相同的 PCB SHA-256。严格运行未提交官方复验。对扇出运行的官方保存文件另作严格复算，三个工况均有 7 处超限、0 处未建模，且全长覆盖率、中心线缺口和两线之间的地铜缺口均未达标。该次扇出配置保存文件的 SHA-256 为 `ca5cbe212e939e8a8ee26a40d6d43e32c10a6a7a0954f7e3f704f1797c258b7a`。

### 不等宽平行区

| 层 | 优化后两侧宽度 mil | 优化后间距 mil | 平行长度 mil | 原配置场解 | 扇出优化场解 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 底层 | 10.92 / 20.90 | 33.3025 | 17.7165 | 167.25 Ω | 167.25 Ω |
| 顶层 | 10.91 / 9.42 | 72.5120 | 70.8660 | 222.16 Ω | 222.16 Ω |
| 顶层 | 9.77 / 24.89 | 379.3728 | 8.3516 | 224.45 Ω | 224.45 Ω |
| 底层 | 20.90 / 23.57 | 26.9775 | 11.5000 | 140.50 Ω | 140.50 Ω |
| 底层 | 95.61 / 46.16 | 84.6598 | 15.5563 | 130.69 Ω | 118.50 Ω |
| 底层 | 58.59 / 40.37 | 20.3369 | 16.0435 | 122.21 Ω | 101.16 Ω |

六处均无完整地铜横截面。最远一处间距约 379 mil、重叠仅 8.35 mil，属于保守的几何筛查。场解假设此截面沿纵向延伸，不能据此断言该处真实阻抗为 224.45 Ω。

### 等宽平行区

| 位置 | 宽度 mil | 间距 mil | 平行长度 mil | 线间完整覆盖 mil | 标称公式 | 二维静电场 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 顶层引出 | 24.89 | 6.6060 | 23.6220 | 0 | 110.68 Ω | 89.49 Ω |
| 底层平行过渡 | 75.85 | 37.1500 | 19.8345 | 19.8345 | 90.02 Ω | 96.47 Ω |
| 底层斜向主干 | 58.59 | 19.3586 | 56.3677 | 0 | 90.00 Ω | 93.22 Ω |

**局部风险仍存在。** 斜向主干每侧都有部分地铜投影，两侧之间没有完整覆盖的横截面。顶层引出中心距 31.496 mil，扣除 6 mil 最小间距和 0.5 mil 的正蚀刻偏差，标称等宽上限 24.996 mil。即使取到上限，当前公式标称估算仍有 110.39 Ω，超出 99 Ω。本轮有限移孔搜索仍未解决该处的间距限制。公式和二维场解均假设无限长截面与连续参考面，差异不能用来认定真实通道阻抗。统计未跨越串联器件到 `USB_DP_C` 和 `USB_DM_C`。弯角、过孔、变宽段及实物眼图仍需另行验证。

要更新仓库中的复查图，传入使用全链路配置完成签核的目录。脚本检查输入与交付文件哈希，复验已有签核记录，重读铜几何并重新运行二维场解。

```powershell
python scripts/build_pair_review.py tmp_out/joint-main
```
