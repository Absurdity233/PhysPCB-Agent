# 差分对、邻网与参考地联合重布线

本页保留电阻前的联合绕行基线。跨串联器件的链路、双面地孔和连续铜带见[全链路复核](PAIR_LINK.md)。

[放大复查三处改动](envmon-pair-review.html) · [8 次精算配置](physpcb.envmon-joint.json) · [4 次精算配置](physpcb.envmon-joint-coverage.json) · [严格配置](physpcb.envmon-joint-strict.json) · [上一轮回流基线](PAIR_RETURN.md)

**在 envmon 上，底层两条邻线配合绕行后，USB_DM 最长连续足宽参考平面从 55.26 延伸至 95.26 mil。** 顶层 I2C_SDA 等长移线给 USB_DP 留出调宽空间，65.866 mil 平行区的标称截面估值从 222.16 降至 203.63 Ω。两种联合方案均通过原全网要求和嘉立创两次 DRC。按 90 Ω ±10% 逐段检查仍有超限，连续参考地也有缺口。

## 保存后的实测对比

在同一个 [envmon 冻结工程](holdout/manifest.json)上比较相同的折角精算预算。上一轮允许 LED_PWR 和 LED_STATUS 避让。本轮示例只授权 GPIO1 和 I2C_SDA。两轮的焊盘、四个信号孔位置、叠层、工况、8 个锁定器件和全板改铜上限保持一致。两套联合配置只在 `max_bevel_trials` 上有差异。

| 官方保存后复算 | 上轮 4 次 | 联合 4 次 | 上轮 8 次 | 联合 8 次 |
| --- | ---: | ---: | ---: | ---: |
| USB_DM 足宽可达覆盖率 | 22.08% | **25.56%** | 21.55% | **25.04%** |
| USB_DP 足宽可达覆盖率 | 43.15% | 43.15% | 40.04% | 40.04% |
| USB_DM 最长足宽平面缺口 | 146.88 mil | 121.82 mil | 146.88 mil | 123.29 mil |
| USB_DP 最长足宽平面缺口 | 142.60 mil | 142.60 mil | 142.60 mil | 142.60 mil |
| 两根线最长参考平面中心线缺口 | 143.88 mil | 139.58 mil | 143.88 mil | 139.58 mil |
| 超限平行区 / 可估算平行区 | 7 / 9 | 7 / 9 | 6 / 9 | 6 / 9 |
| 超限平行区重叠长度之和 | 158.66 mil | 158.66 mil | 145.11 mil | 145.11 mil |
| 三工况最高截面估值 | 226.26 Ω | 217.67 Ω | 226.26 Ω | 217.67 Ω |
| 改铜面积，限 60 mm² | 59.4588 | 59.7324 | 59.5253 | 59.9694 |
| 过孔变更数，限 16 | 9 | 9 | 8 | 9 |

[复查图](envmon-pair-review.html)展示 8 次精算方案，它保留了较少的超限区，离 60 mm² 上限仅余 0.0306 mm²。4 次精算方案两根线的回流覆盖率更高，改铜余量约 0.2676 mm²。相对各自基线，两组方案都降低了局部偏差，超限区数量和重叠长度没有减少。

| 保存后工况 | 4 次全网估算 | 8 次全网估算 | 顶层 65.866 mil 平行区，调整前 → 调整后 |
| --- | ---: | ---: | ---: |
| 标称 | 97.35 Ω | 97.30 Ω | 222.16 → 203.63 Ω |
| 峰值薄铜 | 98.47 Ω | 98.42 Ω | 226.26 → 206.83 Ω |
| 加宽 | 96.24 Ω | 96.20 Ω | 219.12 → 201.23 Ω |

两组联合方案的锁区位移均为 0 mm，网络拓扑检查通过，最宽工况下的差分对最小净距均为 6.106 mil，走线长度差均小于 0.0001 mm。三工况 DFM 及必检回流违规均为零。足宽平面只看接入主地的覆铜与填充，足宽可达还允许经焊盘、地走线和双面接地的孔环抵达主地。两种统计都使用 6 mil 带宽。

## 如何复查这三处改动

打开复查图，点击「显示邻网改动」下方的按钮。深紫色表示所选邻网，虚线标出原走线，再点击一次返回全图。

1. **底层 I2C_SDA** 在原交叉点附近局部偏移 40 mil，走线增加 33.1371 mil。圆环标记原交叉点 (824.8075, 601.8005) mil。回读新增实心地铜后，该点至参考地平面边界的距离为 14.43 mil，足宽区域可达主地。8 次精算方案相对本候选移动邻线前，USB_DM 足宽可达覆盖率增加 6.07 个百分点。表中的跨版本增量还包含两轮授权邻网不同带来的影响。
2. **底层 GPIO1** 与上述 I2C_SDA 协同偏移 12 mil，走线增加 9.9411 mil。单独移动 I2C_SDA 40 mil 会侵入 GPIO1 的净距范围。固定 GPIO1 时，搜索还可以尝试较小的偏移。
3. **顶层 I2C_SDA** 在通向原过孔的四段折线中重新分配各段长度，整条邻线在这一层的总长度不变。最大几何偏移 3.94 mil，USB_DP 的相邻线段由 9.42 加宽至 16.77 mil。未移动地焊盘或邻网过孔。

## 配置与搜索边界

在启用 `full_chain`、`corridor` 及 `return_path` 的双层板配置中设置 `optimization.pair_routing`。示例使用以下字段。

```json
{
  "nets": ["USB_DM", "USB_DP"],
  "max_via_shift_mil": 0,
  "movable_nets": ["GPIO1", "I2C_SDA"],
  "full_chain": true,
  "corridor": {"width_mil": 6, "max_area_mm2": 1.25, "stitch": false},
  "return_path": {"pad_anchors": ["U1.49"], "max_detours": 2, "max_transfer_vias": 1, "max_bevel_trials": 8},
  "joint": {"max_offset_mil": 40, "max_added_length_mil": 34, "max_plans": 4}
}
```

- `joint` 为显式开关。省略该对象时保留原搜索策略。两个距离上限均须大于 0 且不超过 100 mil，分别限制单处移线幅度及单条邻线的绕行增量。`max_plans` 取 1 至 8，分别限制每个入围方案实际回读的绕行组合数和同层移线方案数。
- `return_path.max_detours` 按不同低速网络计数。在两层分别调整 I2C_SDA 仍只占一个网络名额。只纳入白名单内、分类为低速、允许修改的网络。禁改的走线、分组铜、供电网和内部引出分支不会被当作可自由移动的线段。
- [差分对搜索](../src/physpcb/agent/paired_route.py)每轮比较 8 组引出方案、2,592 种路径，两个配置分别精算 32 和 48 组折角。此处只压缩新生成且没有平行耦合的补偿弯宽度，以控制改铜面积。实际选中两段均从试算的 88 mil 收至 73.3 mil。排序时还要检查各工况的全网阻抗。
- [局部联合绕行](../src/physpcb/agent/pair_joint.py)对入围的 3 组引出方案各复算 4 个组合。它保留原端点和出线方向，在正交投影交叉处插入 45° 斜段，可同时推动第二条平行邻网。只有在净距足够、铜带覆盖旧交叉点并接入主地、至少一根线的足宽可达比例提高且另一根不降低、最长缺口不增加时才保留。候选失败后成组回滚。
- [同层等长移线](../src/physpcb/agent/pair_relief.py)处理接入普通过孔的等宽、交替斜向与轴向四段折线。所有相关平行区在每个工况下都须能估算且绝对偏差下降。回读时复核拓扑、锁区、参考铜和两条邻网的几何。最终仍执行全板 DFM、改铜预算和交付判定。

## 复现

按[工程准备说明](PAIR_ROUTING.md)取得冻结的 `eda/EnvMon-v3`，使用全新输出目录。复查图脚本把经过签核、文件核验与复算的结果写入 `docs/envmon-pair-review.html`。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-joint-coverage.json --autonomous --checkpoint-search --strict --out tmp_out/joint-coverage
physpcb optimize $src --config docs/physpcb.envmon-joint.json --autonomous --checkpoint-search --strict --out tmp_out/joint-main
python scripts/build_pair_review.py tmp_out/joint-main
```

从 `optimization.json` 中取 `selected` 指向的候选。查看 `pair_route.fanout_trials[].joint`、`joint_trials`、`reference_detour`、`additional_detours`、`compact_bends` 和 `ground_extensions` 中的 `crossing_mil`。最终几何指标取自 `pair_review`。仅当 `delivery.signed_off=true` 时采用本次报告里的 `best_project` 和 `best_sha256`。以下哈希标识本轮归档文件。

| PCB | SHA-256 |
| --- | --- |
| 输入 | `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7` |
| 联合 4 次 | `808ab59dc1a9a9aaef3529eae0de2efa9ea57f5dd78f16d5c91f1c1373955bf0` |
| 联合 8 次 | `7ad1833f3e3c427e83cdc25a3051667d9f1bbd1bd6251d1a18c27e92a9f20423` |

### 严格检查与断点恢复

```powershell
$cfg = "docs/physpcb.envmon-joint-strict.json"
physpcb optimize $src --config $cfg --autonomous --checkpoint-search --no-verify-cli --strict --out tmp_out/joint-gate
$r = Get-Content tmp_out/joint-gate/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json
physpcb optimize $src --config $cfg --resume-delivery tmp_out/joint-gate --checkpoint-sha256 $r.delivery_checkpoint.sha256 --strict --out tmp_out/joint-replay
```

两条优化命令均预期退出码 1。严格运行与联合 8 次方案在送审前的差分对候选 PCB 哈希一致。严格运行与恢复任务均保留原板，官方送审次数为零，恢复搜索耗时为零。保存后独立复算两套签核板，三个工况均未达到参考面覆盖 100%、中心线与横向缺口为零、分段偏差不超过 10% 的要求。

**仍须人工复查的范围**包括 USB_DP 剩余的 142.60 mil 足宽平面缺口，以及目前标称估值最高的顶层 8.3516 mil 平行投影。该投影两线相距 374.18 mil，按理想截面估算为 215.21 Ω，且无完整横向地铜。短投影的实际场分布需要进一步验证。链路止于 R1.1 和 R2.1，尚未跨串联器件追踪到 USB-C，也没有实物阻抗、眼图或 I²C 时序测量。
