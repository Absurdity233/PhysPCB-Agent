# 共享回流过孔与差分阻抗复核

`optimize` 检测到需要接地缝合的跨分割或换层问题时，可以在一块沙盒副本上先处理可安全修复的 DFM 违规，再调节受限线宽，最后根据变更后的地平面安排共享过孔。多层平面与桥接电容已有独立的 `plane_repair` 路径。

## 复现 envmon 的离线搜索

使用[冻结清单](holdout/manifest.json)中指定的工程和[原配置](holdout/envmon.json)。下面假设工程已下载到 `tmp_out/rc-sources/envmon`。每次运行选用全新输出目录。

```powershell
$src = "tmp_out/rc-sources/envmon"
$out = "tmp_out/envmon-review"
physpcb optimize $src --config docs/holdout/envmon.json --autonomous --checkpoint-search --no-verify-cli --strict --out $out
$exitCode = $LASTEXITCODE
$r = Get-Content -LiteralPath "$out/optimization.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$r.delivery
$r.decision.signal_review
$c = $r.candidates | Where-Object { $_.id -eq $r.selected }
$c.return_stitching
$c.pair_route
$r.pair_review
$c.corners | Select-Object name, verified, dfm, return_path_violations, impedance_checks
```

当前版本还会尝试[协同重布线](PAIR_ROUTING.md)。严格离线模式以 `delivery.offline_passed` 判定成功，官方签核必须另行启用复验。若搜索拒修，`decision.signal_review.candidate` 可以定位仅因阻抗未通过的原地调宽候选。该诊断只收录完成独立文件复算且其他交付检查均通过的方案，不改变选优、签核或经验库准入条件。

## 历史对照与边界（仅原地调宽）

固定 5 个负载、16 个过孔变动和 60 mm² 改铜预算。原板 13 处跨分割和 10 处换层缺少近端回流。旧算法按前 10 个点逐个放孔，曾产生 19 个过孔变动并超预算。联合修复的诊断候选新增 7 个共享地孔，调整 4 段薄线，移除 2 段被覆盖的短折返，另对 USB_DM/USB_DP 按逐段间距调宽。锁区位移为 0 mm。

| 工况 | 原板 DFM → 候选 | 必检回流 → 候选 | 差分阻抗模型估算，原板 → 候选 |
| --- | ---: | ---: | ---: |
| nominal | 2 → 0 | 23 → 0 | 177.84 → 121.56 Ω |
| peak_thin | 6 → 0 | 23 → 0 | 181.01 → 123.29 Ω |
| wide | 2 → 0 | 23 → 0 | 174.79 → 119.86 Ω |

在原板和候选的各自独立沙盒进行嘉立创检查。开发初期仅按配置 5 mil 约束调宽，产生了 10 项走线对焊盘或过孔的间距违规。读取工程默认间距矩阵的铜对象范围后，该板按 5.9843 mil 限制新增铜。最终候选在嘉立创重铺、保存并重新打开后两次 DRC 错误数均为 0。保存后复算的改铜面积约 13.8444 mm²，拓扑保持，三工况结果如表。

**上述仅原地调宽的候选未签核。** 配置叠层为 JLC02161H-2L，USB 差分目标 90 Ω，容差 ±10%。最差工况 123.29 Ω 超出 99 Ω 的上限。额外的编辑器诊断不改变离线拒绝结论。既有路径的最小中心距约 27.56 mil，扣除间距和正蚀刻偏差后，该处两线等宽时标称宽度上限约 21.07 mil。新版本联合调整差分对路径与间距，另见[签核与逐段复查](PAIR_ROUTING.md)。该板已用于开发回归，不计入新的盲测成功率。

## 如何检查选址

- `return_stitching.targets` 统计本轮可用地孔处理的风险。跨分割使用求解器选中的参考地网、层和距离上限。换层必须同时接触两侧指定参考层，跨不同电位的换层仍需桥接电容。
- 先扣除其他操作已消耗的过孔预算，按地网在真实铜区内找点。孔环接触面积扣除钻孔，至少两层各有一半以上的孔环落在相应参考铜面上。校验板边、现有孔、焊盘、异网铜和最宽蚀刻工况。4 mil 采样漏掉的目标按 2 mil、1 mil 和局部 0.25 mil 继续检查。
- 每次优先覆盖更多尚未解决的问题，覆盖数相同时优先缩短最远回流距离。排除互斥孔位并删除重复孔。有限采样和贪心选择不能保证所有板的全局最优解。
- `placements[].covers` 列出可覆盖的目标，不同过孔可以覆盖同一目标。写入后重新分析，查看 `uncovered` 和每个工况的 `return_path_violations`。必检项为零仍可能有未列入必检的回流提示。
- `signal_tuning` 记录逐段新线宽、间距依据和可选的覆铜减铜预览。对改动后的工程执行独立复算，检查 DFM、拓扑、电气限值、锁区、改版预算和适用的 PDN 要求。

[自动化测试](../tests/test_shared_return.py)还用一块派生双层板覆盖正例。只允许一个过孔时，两条 USB 线共用一个回流孔，三工况 DFM、回流和阻抗均通过。改成零过孔预算时保留原板。
