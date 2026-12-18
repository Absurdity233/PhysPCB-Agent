# 跨串联器件的差分链路与连续参考地

本页保留固定信号孔的两组结果。连接器过孔迁移、两种插接方向分别等长及预算对照见[全链路等长与过孔迁移](PAIR_MATCH.md)。

[交互复查图](envmon-link-review.html) · [原预算配置](physpcb.envmon-link.json) · [扩大调宽范围](physpcb.envmon-link-wide.json) · [严格检查](physpcb.envmon-link-strict.json) · [上一轮基线](PAIR_JOINT.md)

本轮从同一份 envmon 原板独立生成两套方案。两者按各自配置通过嘉立创重铺铜、保存、物理复算和重开 DRC。**两套工程都未满足全程连续地铜与逐段 90 Ω ±10% 的严格要求。** 60 mm² 方案通过现有 `check_envmon` 发布审计。68 mm² 是单独的探索配置，超过原预算，不能作为原预算签核证据。

## 从器件到连接器

按 DM、DP 顺序显式声明两根信号的端点和电阻引脚。每个网络按原生线段端点与普通通孔建立树。每个指定端点都要落在真实焊盘内。串联器件只表示路径关系，铜连通性仍按不同网络独立检查。

| 路径 | DM | DP |
| --- | --- | --- |
| 电阻前 | U1.26 → R1.1 | U1.27 → R2.1 |
| 电阻后起点 | R1.2 | R2.2 |
| J1 的 A 组 | A7 | A6 |
| J1 的 B 组 | B7 | B6 |
| U5 独立支路 | U5.1，317.17 mil | U5.3，171.14 mil |
| 主路径信号过孔数 | 4 | 6 |

串联器件须为两个已装配的双引脚器件。两端、两组连接器焊盘和支路都由配置指定。缺失焊盘、重复引脚、极性与网络不符、悬空尾线、环路、未知支路或无法确认的换层会阻断链路检查。程序按当前板上的引脚和走线追踪，无法从 PCB 单独验证芯片逻辑极性或实物装配状态。

## 官方保存后的几何与场估值

上一轮使用 4 次折角精算的[联合绕行方案](physpcb.envmon-joint-coverage.json)。本轮两套方案也使用 4 次，保持原信号孔位置、器件位置、叠层和供电工况。原预算配置将铜带面积上限从 1.25 调至 1.30 mm²，附加回流孔预算从 1 调至 2，仍受全板 60 mm² 和 16 处过孔变更约束。探索配置将铜带上限调至 2.50 mm²、全板上限调至 68 mm²。

| 官方保存后独立复算 | 上轮联合 4 次 | 原预算 | 扩大调宽范围 |
| --- | ---: | ---: | ---: |
| 改铜面积，mm² | 59.7324 | 59.4048 | 64.2438 |
| 过孔变更 | 9 | 10 | 10 |
| USB_DP 最长足宽平面缺口，mil | 142.60 | 104.81 | 104.81 |
| USB_DP 足宽可达覆盖率 | 43.15% | 46.10% | 46.10% |
| USB_DM 最长足宽平面缺口，mil | 121.82 | 121.82 | 121.82 |
| USB_DP_C 最长连续足宽平面，mil | 125.19 | 125.19 | 220.00 |
| USB_DP_C 足宽平面覆盖率 | 39.94% | 39.94% | 55.22% |
| USB_DM_C 足宽平面覆盖率 | 32.60% | 32.60% | 44.29% |
| USB_DM_C 最长足宽平面缺口，mil | 144.07 | 144.07 | 130.76 |
| A 组主路径平面长度差，mil | 180.61 | 180.61 | 175.64 |
| B 组主路径平面长度差，mil | 25.20 | 25.20 | 20.23 |
| 电阻后底层平行投影长度，mil | 442.91 | 442.91 | 430.91 |
| 上述投影的标称截面估值按重叠长度加权，Ω | 152.60 | 149.38 | 126.62 |
| 上述投影的足宽横向覆盖，mil | 81.09 | 81.09 | 141.50 |
| 上述投影中标称估值达标且足宽横向覆盖，mil | 0 | 0 | 8.26 |

平面覆盖率使用接入主地的覆铜与填充。足宽可达覆盖率还允许地走线、焊盘和双面孔环参与。两者按网络汇总，连接器侧包括 U5 支路。主路径长度排除了 U5 支路、孔壁和电阻内部。板上所有原有过孔保持原位，两个方案的锁区位移均为 0 mm。

**从未经修改的原板看，A 组长度差有明显回退。** 原板 A 组与 B 组的平面长度差分别为 26.98 和 128.43 mil。此前的电阻前等长策略消除了 U1 到电阻之间的长度差，也失去了该段对 A 组下游不等长的抵消作用。本轮调距相对电阻前已等长的候选，令两个方向的差值各减少 4.97 mil，但 A 组仍显著高于原板。现有“长度差不增加”检查只约束连接器侧的调距步骤。选择方案前需结合两个方向分别核对时序。

**加权值只用于比较平行段的截面偏差。** 探索方案有两段 45° 斜线，减少了 12 mil 的平行投影。各组都使用同一二维电容矩阵求解器和理想参考面假设，按 `sum(estimated_ohm × overlap_mil) / sum(overlap_mil)` 计算底层可估平行区的加权值。该值不代表串联器件前后的等效阻抗。主链路中还有大量非平行段，远距离投影也未必能代表实际耦合。

### 可定位的三处改动

1. 在复查图选择「双面地孔」。USB_DP 下方的可布铜区域被固定走线包围。程序求两层扣除障碍后可以同时容纳孔环的区域，在 (737.3336, 681.0369) mil 新增一颗地孔，孔径 11.81 mil，外径 19.68 mil。重开后，43.29 mil 投影全段可容纳 6 mil 地铜并可达主地。整个网络的最长缺口以保存后的实际地铜重新量取。
2. 选择「扩大调宽范围」和「主干截面」。USB_DM_C 在两种插接方向都是较短的一根。它向外偏移 6 mil，用 45° 过渡接回原线，主路径增加 4.97 mil。两线局部宽度为 21.90 与 20.10 mil，标称净距 6.65 mil。69.33 mil 平行区的标称、峰值薄铜、加宽工况分别估得 **95.17、98.50、92.39 Ω**。横向连接受 CC1 与 R7 焊盘限制。黄色框是生成时保证的 8.07 mil 区间，保存后复算完整横向覆盖为 **8.26 mil**。该段其余位置的理想参考面假设缺少地铜支撑。
3. 切换底层。USB_DP_C 上方按可行区域连续扫出铜带，一次跨过多处窄缺口。程序在整条地铜内缩 3 mil 后量取连续投影，换层处分开计长。任何新平面边缘告警、短路、丢失地孔接触、超预算或锁区变化都会阻止候选交付。

## 实现与边界

- [链路追踪与逐段场解](../src/physpcb/physics/pair_link.py)按每组端点单独取主路径，排除支路与跨电阻的伪配对。两种插接方向共用的截面只计一次。`trace.paths[].unpaired_mil` 按每一条线合并可估投影区间后计算。两根线分开统计，避免重复覆盖。
- [分段调宽与调距](../src/physpcb/agent/pair_link.py)优先尝试两组方向共用的长平行区，在可用净距内调整线宽。只有两种方向的长度差均不增加时才允许偏移。每个方案最多处理一组连接器侧共用平行主干，保留接头、过孔和分支节点。电阻前重新分配补偿弯与缩颈的铜面积，复核改铜面积、净距和各工况全网阻抗。
- [双面地孔](../src/physpcb/agent/pair_bridge.py)由 `corridor.bridge_via` 显式开启，从共享回流修复后的剩余孔预算中取用。两层落点同时检查，保存后复查孔环、足宽路径和铜带。[连续与横向地铜](../src/physpcb/agent/pair_corridor.py)共用剩余面积预算。
- 配置 `link` 会要求实际链路可追踪。未启用 `pair_constraints` 时，截面数据供诊断。为上游网络指定严格约束后，额外检查两段链路的足宽投影、横向缺口、可建模性、非平行段和截面偏差。严格配置三工况均拒绝放行。保存后的两套工程也独立执行了同样的严格检查。
- 适用范围为双层板、每根信号一个明确声明的双引脚串联器件、普通通孔和端点可追踪的走线树。仍未求解焊盘、过孔、支路反射、器件寄生、转角和缺地环境中的三维场。暂无实物阻抗、眼图或 USB 合规测量。

## 复现

从 [holdout 清单](holdout/manifest.json)对应的 envmon 原工程启动，输出目录必须全新。普通配置的 `--strict` 要求已配置的交付条件通过。逐段严检另用 `link-strict` 配置。

```powershell
$src = "tmp_out/rc-sources/envmon"
physpcb optimize $src --config docs/physpcb.envmon-link.json --autonomous --strict --out tmp_out/link-main
physpcb optimize $src --config docs/physpcb.envmon-link-wide.json --autonomous --out tmp_out/link-wide
python scripts/build_link_review.py tmp_out/link-main tmp_out/link-wide
```

仅在 `delivery.signed_off=true` 时采用相应报告的 `best_project` 和 `best_sha256`。在 `pair_review.link` 中复查两组路径、支路和标称截面，在 `official.verified_corners[].pair_checks` 中核对各工况。在选中候选的 `pair_route.link.tuning` 下，`fixed_pitch_windows` 是横移之前的试算，`spread` 记录横移参数。

```powershell
$cfg = "docs/physpcb.envmon-link-strict.json"
physpcb optimize $src --config $cfg --autonomous --checkpoint-search --strict --no-verify-cli --out tmp_out/link-gate
$sha = (Get-Content tmp_out/link-gate/optimization.json -Raw -Encoding UTF8 | ConvertFrom-Json).delivery_checkpoint.sha256
physpcb optimize $src --config $cfg --resume-delivery tmp_out/link-gate --checkpoint-sha256 $sha --strict --out tmp_out/link-replay
```

严格运行和恢复任务预期均返回 1，保留原板，官方送审次数均为零。与扩大调宽范围方案的送审前候选哈希相同。恢复任务 `delivery_checkpoint.search_reused=true`，`search_s=0`。

| 本次归档的 PCB | SHA-256 |
| --- | --- |
| 原板 | `e826dc7a70a6ab357ec3f7df743e6bf3e89da3f33b1df60b8ce512b48570e1d7` |
| 60 mm² 配置官方保存 | `7639fb837e55272fce27bfbf35a8a248ffa2bb11f3c3b94aefd7e363c96b4b0d` |
| 68 mm² 配置官方保存 | `c0a9bece83bbc94034de1476b760d4b0ba85cd0a3c92283cd0aaaa953322780a` |
| 68 mm² 及严格配置送审前候选 | `95509963a08353ffdf5febef0bb963d93c57948304a83becffdf83b7314967fc` |
