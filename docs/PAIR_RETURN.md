# 差分对回流路径与折角优化

[交互式复查图](envmon-pair-review.html) · [默认回流配置](physpcb.envmon-return.json) · [扩大折角搜索](physpcb.envmon-bevel.json) · [严格配置](physpcb.envmon-return-strict.json) · [全链路基线](PAIR_ROUTING.md)

**envmon 的两块 U1.49 地焊盘都能通过一次换层接入主地。** 本文保留允许 LED 邻线绕行的回流基线。默认方案和扩大搜索方案均通过全网配置的离线检查、嘉立创重铺及重开 DRC。两者仍有连续参考地缺口和局部阻抗超限，均未达到全程 90 Ω ±10% 的严格要求。当前复查图与新一轮 GPIO1 和 I2C_SDA 实测见[联合重布线](PAIR_JOINT.md)。

## 保存后的板有什么变化

以[同一份冻结输入](holdout/manifest.json)的 U1.26 → R1.1 和 U1.27 → R2.1 为对象。每条链经过两次换层。表中的覆盖率按各自走线长度计算，三块板用同一回流算法回读。分段一行按平行重叠区计数，折角改变可能拆分或合并这些区域。

| 保存后复算 | 上轮全链路 | 默认回流 | 扩大折角搜索 |
| --- | ---: | ---: | ---: |
| USB_DM 参考平面中心线覆盖率 | 26.62% | 26.23% | 25.65% |
| USB_DP 参考平面中心线覆盖率 | 30.52% | 35.42% | 33.21% |
| USB_DM 的 6 mil 足宽可达覆盖率 | 22.18% | 22.08% | 21.55% |
| USB_DP 的 6 mil 足宽可达覆盖率 | 30.94% | 43.15% | 40.04% |
| 最长足宽可达缺口 | 146.88 mil | 146.88 mil | 146.88 mil |
| 超限平行区 / 已估算平行区 | 8 / 10 | 7 / 9 | 6 / 9 |
| 超限区重叠长度之和 | 163.18 mil | 158.66 mil | 145.11 mil |
| 估算达标且横向地铜完整的重叠长度 | 20.60 mil | 19.83 mil | 14.83 mil |
| 三工况最大截面相对偏差 | 148.15% | 151.40% | 151.40% |
| 全网阻抗，标称 / 峰值薄铜 / 加宽 | 97.30 / 98.43 / 96.19 Ω | 97.08 / 98.19 / 95.97 Ω | 97.10 / 98.22 / 96.00 Ω |
| 全板改铜面积 | 59.0252 mm² | 59.4588 mm² | 59.5253 mm² |
| 过孔变更数 | 9 | 9 | 8 |

**为什么保留默认方案。** 扩大搜索把底层一个过渡区的标称截面估值从 101.16 Ω 降到 96.47 Ω，该处仍缺少完整横向地铜。另一处有地铜支撑的达标平行区缩短了 5 mil，两根线的足宽可达比例也都下降。使用下方命令重新生成本阶段的复查图，分别点击「参考平面」「足宽可达」和两处 U1.49 可核对差别。

**剩余瓶颈。** 两个方案在顶层都有一段 65.866 mil 的平行区，线间距 72.512 mil，横向完整覆盖为零。标称二维场解估算 222.16 Ω，峰值薄铜时偏差更大。这里使用均匀无限长截面和连续参考面的假设。数值只用于定位风险。未跨串联电阻追踪至 USB-C，未模拟过孔和弯角的三维场，也没有实板阻抗或眼图测量。

### 为什么继续补地也无法实现零缺口

当前[中心线检查](../src/physpcb/physics/pair_sections.py)一直计到信号孔中心。每根线两次换层，保存文件中信号孔外径均为 19.685 mil。将各层走线中心线与本网络的孔外径圆盘求交，两次入孔和两次出孔合计 39.37 mil。这段投影不能被 GND 占用。即使暂时忽略净距和其他异网铜，默认方案两根线各长 660.093 mil，保留这些路径与孔位时，参考平面中心线覆盖率的几何上限也只有约 94.04%。

在复查图中定位 USB_DM 最长缺口，可看到对面 GPIO1 和 I2C_SDA 走线分别占去 10 和 8 mil。USB_DP 的最长缺口还经过 U1.19 的 I2C_SCL 焊盘，投影相交约 22.27 mil。以上均未计净距。当前配置不允许改动这些邻线或移动器件。接地孔能连接分散的地铜，无法消除信号孔本身的避让区。严格检查仍完整计入换层段。

## 如何配置与复查

在 [全链路配置](physpcb.envmon-chain.json) 的 `optimization.pair_routing` 内增加以下字段。需要启用 `full_chain` 和 `corridor`。省略 `return_path` 时保留原策略。

```json
{
  "return_path": {
    "pad_anchors": ["U1.49"],
    "max_detours": 2,
    "max_transfer_vias": 1,
    "max_bevel_trials": 4
  }
}
```

- `pad_anchors` 按位号与引脚号精确匹配，禁止通配。相同编号的多个实体焊盘按 ID 分开核对。只允许在已连通主地的贴片地焊盘边缘搭接。空列表禁用搭接。
- `max_detours` 取 0 至 3，限制可从 `movable_nets` 中绕行的不同低速网络数。本例只改动 LED_PWR 的路径，增加 9.94 mil。
- `max_transfer_vias` 取 0 至 3，默认 0。在共享回流缝合后，从全板剩余过孔预算中选择双面已有地铜的孔位。该选项与为新铜带单独补孔的 `corridor.stitch` 分开控制。本例锁定四个信号孔，`stitch=false`，允许一个额外接地孔。
- `max_bevel_trials` 取 1 至 8，默认 4，限制每组引出方案进入不等宽截面精算的折角数。两次运行各试算 8 组引出方案、2,592 种布局，实际分别精算 32 和 48 组。查看候选 `pair_route.fanout_trials` 中的 `bevel_trials` 和 `section_corners`。

[回流模型](../src/physpcb/physics/pair_return.py)只合并同一主地连通分量的覆铜、实心填充、焊盘、走线与孔环，扣除钻孔。各层铜形向内缩半个带宽，以每层最大的足宽主地平面为起点，通过两侧都有实际接触的普通地孔追踪可达区。对面走线中心线投影在这些区域上的长度占比记为足宽可达覆盖率。它描述几何可达性，无法证明高频回流会沿指定路径流动。

| `optimization.json` 字段 | 解释 |
| --- | --- |
| `pair_review.reference` 和 `pair_review.corridor` | 只统计参考平面，分别检查中心线和指定宽度。默认方案的平面足宽覆盖率为 22.08% 和 28.80%。 |
| `pair_review.return_path.connected` 和 `reachable` | 合并主地铜后的连通投影和足宽可达投影。先检查 `verified`。 |
| `pair_review.return_path.pads` 和 `transitions` | 逐焊盘的缺口投影长度、到主地最少换层次数以及每个信号孔到最近可用地孔的直线距离。空值代表找不到合格路径或孔位。 |
| 选中候选的 `pair_route.ground_extensions` 和 `return_transfers` | 铜带、获准搭接的焊盘与附加孔的坐标、尺寸及放置前后覆盖率差值。 |

[搭接搜索](../src/physpcb/agent/pair_corridor.py)先试完整组合，失败时回滚并尝试子集，最多试 16 组。默认方案保留两条搭接铜带，排除了会新增参考平面边缘告警的一条。[补孔搜索](../src/physpcb/agent/pair_transfer.py)在 (618, 710) mil 增加接地孔。相对同一候选补孔前，USB_DM 与 USB_DP 足宽可达覆盖率分别提高 7.14 和 9.14 个百分点。该增量与表中跨版本对比的起点不同。两步都核对锁区零位移、拓扑和新增回流告警，并限制每一步两根线的足宽覆盖率不能下降、最长缺口不能增加。

## 复现及验收

按[冻结工程说明](PAIR_ROUTING.md)准备 `WXFffff666/envmon` 的 `eda/EnvMon-v3`。工程 UUID 为 `4c58b10297fd4f24`。以下命令均使用新输出目录，重试时更换目录名。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-return.json --autonomous --checkpoint-search --strict --out tmp_out/return-main
physpcb optimize $src --config docs/physpcb.envmon-bevel.json --autonomous --checkpoint-search --strict --out tmp_out/return-bevel
python scripts/build_pair_review.py tmp_out/return-main
```

两次运行的 `delivery.offline_passed`、`delivery.signed_off` 均为真，重铺和重开 DRC 均为零错误，8 个锁定器件位移为 0 mm，拓扑检查通过。按当次 `optimization.json` 的 `best_project` 和 `best_sha256` 核对交付文件。以下 SHA-256 仅标识本次归档的 PCB 文件。

| 文件 | SHA-256 |
| --- | --- |
| 输入原板 | `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7` |
| 默认回流 | `9de01c61d76d6dfc29ef2702f4aa474c9788b09b8d818f5384cdfd582fa7dc5d` |
| 扩大折角搜索 | `ea3754d3fba1e54cd7f122953d18da0509d889a3935cf1eed54084e132a0084d` |

**严格检查仍拒绝交付。** `pair_constraints` 单独要求参考平面覆盖 100%、中心线与横向缺口为零、截面相对误差不超过 10%。足宽可达投影不会替代上述条件。独立回读两份签核文件后，标称、峰值薄铜、加宽三个工况均未通过这四项检查。

```powershell
$cfg = "docs/physpcb.envmon-return-strict.json"
physpcb optimize $src --config $cfg --autonomous --checkpoint-search --no-verify-cli --strict --out tmp_out/return-gate
$r = Get-Content tmp_out/return-gate/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json
physpcb optimize $src --config $cfg --resume-delivery tmp_out/return-gate --checkpoint-sha256 $r.delivery_checkpoint.sha256 --strict --out tmp_out/return-replay
```

后两条优化命令预期退出码为 1。默认回流、严格检查、恢复运行中的差分对候选在送审前 PCB 哈希一致。严格检查与恢复均保留原板，未提交官方复验。恢复结果中 `delivery_checkpoint.search_reused=true` 且 `telemetry.timings_s.search_s=0`。
