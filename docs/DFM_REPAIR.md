# 多工况 DFM 联合修复

`optimize` 会检查配置中的工况与已抽取的制造公差样本。发现线宽不足、锐角折返或可处理的异网间距违规时，可提出 `dfm_repair` 候选。原工程保持不变，交付仍取决于最终文件复算和官方 DRC。

## 从报告检查一次修复

下面的例子使用[冻结清单](holdout/manifest.json)里的 USB-C 板和原有 [30 mA 负载配置](holdout/aht20.json)。已有[发布审计](RELEASE_AUDIT.md)下载目录时，把 `$src` 指向其中的 `aht20`。选用全新的输出目录。

```powershell
$src = "tmp_out/rc-sources/aht20"
$cfg = "docs/holdout/aht20.json"
$out = "tmp_out/dfm-example"
physpcb optimize $src --config $cfg --autonomous --checkpoint-search --strict --out $out
$r = Get-Content -LiteralPath "$out/optimization.json" -Raw -Encoding UTF8 | ConvertFrom-Json
$selected = $r.candidates | Where-Object { $_.id -eq $r.selected }
$selected.dfm_repair
$selected.disturbance
$r.verified_corners | Select-Object name, verified, dfm, impedance, return_path_violations, drop_mv
$r.delivery
if ($r.delivery.signed_off -eq $true) {
    $r.best_project
    $r.best_sha256
}
```

加上 `--no-verify-cli` 可在无桌面客户端的机器上检查离线门禁。恢复长任务的参数见[搜索中断恢复](SEARCH_RECOVERY.md)。MCP `heal_pcb` 可传 `optimize=true` 和 `autonomous=true`，沿用相同的配置与判定。

## USB-C 板上的结果

原板有 13 处丝印压焊盘和 1 处 SCL 锐角。在 `peak_thin` 工况中，SDA、NRST、TXD、SWDIO 共有 8 段标称 5 mil 的信号线缩至 4.5 mil，低于离线 DFM 模型的 5 mil 下限。

| 工况 | 原板 DFM | 联合修复后 DFM | 修复后模型压降 |
| --- | ---: | ---: | ---: |
| `nominal` | 14 | 0 | 0.495 mV |
| `peak_thin` | 22 | 0 | 0.609 mV |
| `wide` | 14 | 0 | 0.483 mV |

本次沙盒候选加宽 8 段至 5.5 mil，删除 1 段在最宽工况仍被 R3 同网焊盘完全覆盖的 SCL 折返线，调整 15 个丝印对象。丝印布局会一并考虑文字碰撞和板边，因此调整数可以超过原有的压焊盘数量。按各层同网铜面并集计算，改铜约 0.002815 mm²，器件位移与过孔变化均为零。

这里的工况和负载来自固定配置，压降为求解器结果。该板用于开发和回归，数据不能代表未见板的普遍成功率。官方通过状态应查看相应运行的 `delivery.signed_off`，独立复验步骤见[发布审计](RELEASE_AUDIT.md)。

## 算子可以处理的范围

| 操作 | 约束与证据 |
| --- | --- |
| 补偿蚀刻 | 从最不利负偏差反推标称线宽，向上取到 0.0001 mil。保留更宽的原线，跳过锁线、锁网和禁止加宽的工程。结果记录在 `widened`。 |
| 去除冗余折返 | 仅处理短于自身标称线宽一半的锐角短段。最宽工况的铜形须由同层同网焊盘完全覆盖。若端部被焊盘包住，也可由焊盘和保留的相邻进线共同覆盖，此时逐一检查全部工况与抽样线宽。结果记录在 `removed_stubs`。 |
| 丝印排布 | 存在压焊盘问题时，在板内寻找同时避开焊盘、同层文字与板边的位置。保留锁定文字。对支持的旋转属性文字可尝试水平放置。结果记录在 `moved_labels`。 |
| 局部重布 | 在最宽工况下识别异网间距问题，单个候选最多尝试 4 段可编辑走线。保留接点，用 A* 重布后检查拓扑与新违规。结果记录在 `rerouted`。 |

几何筛查覆盖标称及线宽偏差的两端，结果位于 `screens`。只有减少违规、没有新增违规且不破坏原有连接的方案才能保留。后续还会对每个配置工况和公差样本独立复算，并检查过载、阻抗、必要回流、PDN、锁区和改版预算。丝印碰撞使用文字包围盒近似，不能替代板厂的实际字形和工艺复核。此算子不会任意删除裸露的锐角线路，也不会为了通过检查降低电流、放宽间距或解除锁定。

## 多目标搜索如何利用上轮结果

同时存在受控阻抗和必检回流问题时，参阅[共享回流缝合与阻抗复核](SHARED_RETURN.md)。其中的 `envmon` 用例展示了焊盘和进线共同覆盖冗余折返的情况。

搜索先检查标称电气指标，再结合薄线风险、剩余 DFM、阻抗和关键回流违规数量做候选排序。只有通过独立全工况求解的候选才进入最终比较。若一个候选解决了电气问题，仍有可处理的铜几何违规，下一轮可在新的原板沙盒里复现原操作并追加 DFM 修复。报告的 `parameters.parent` 指向上一轮候选，`parameters.operation` 和 `parameters.arguments` 记录复现的操作。

[组合故障回归](../tests/test_dfm_repair.py)在 Case 3 的独立副本上把一段未锁定的地线设为 5 mil。三个搜索方法在首轮解决电源过载后都需要继续处理薄线工况。第二轮保留电源修复并清除线宽违规。该实验使用派生测试板，Case 3 原始基准仍需验证官方 DRC 错误会阻止签核。
