# 自主精修对照评测

[返回首页](../README.md) · [工况配置](physpcb.maze.json) · [实跑结果](ablation-maze.json)

## 开源工程结果

选用内置五案和原有三块社区板之外的 [NewbieXvwu/maze-car](https://github.com/NewbieXvwu/maze-car/tree/e48fac498b3060fb6763bacf0779306994e9035e/eda)。对照上游 Git 提交逐文件核对了工程清单、PCB、原理图、配置及拼板文件。评测只发布配置和汇总结果。

该板使用模块轮廓，本次按 VBAT 底层铜坐标注入电流。假设电源为 7.4 V，两个负载分别为 0.5 A 和 1.0 A，压降限值 60 mV，允许温升 25 °C。数据为设计假设和模型估算，未进行实物测量。三组使用相同锁区、热模型和全工况文件复验。工况包括标称、负载加大并减薄铜和缩窄线宽、线宽增大。

| 方法 | 最差压降 mV | 最大温升 °C | 改铜面积 mm² | 过孔变更数 | 离线达标 |
| --- | ---: | ---: | ---: | ---: | --- |
| 原板 | 113.21 | 9.04 | 0 | 0 | 否 |
| 规则修复 | 69.88 | 5.58 | 28.25 | 0 | 否 |
| 混合数学搜索 | 44.22 | 3.25 | 81.16 | 24 | 是 |
| 自主精修（本地规划） | 55.85 | 4.06 | 51.68 | 16 | 是 |

规则组的标称修复返回 `HEALED`，加入公差后压降仍超限。两个搜索组均选中异层并联分流。自主组保留了更小的电压裕量，同时减少约 36% 的改铜面积。改铜面积按网络、铜层分别统计新增与移除，过孔变更另计。此次没有请求官方 DRC，PDN 缺少必要端口依据，该项为 `null`。

本次只验证了这一块额外工程的离线表现。自主组使用本地规划，没有调用云端模型或导入历史经验。当前证据无法估算大模型的增益。各组最多三轮，两个搜索组最多各四个全工况候选。每轮算法不同，耗时和物理求解次数可能不同。

## 复现

在仓库根目录中使用新的输出路径。先从固定提交导出工程文件。下方命令需要 Git 和 tar。

```bash
git clone --no-checkout https://github.com/NewbieXvwu/maze-car.git tmp_out/maze-upstream
git -C tmp_out/maze-upstream archive --format=tar --output=../maze-input.tar e48fac498b3060fb6763bacf0779306994e9035e eda/maze-car.eprj3 eda/pcb eda/sch eda/panel
mkdir tmp_out/maze-input
tar -xf tmp_out/maze-input.tar -C tmp_out/maze-input
physpcb ablate tmp_out/maze-input/eda --config docs/physpcb.maze.json --out tmp_out/maze-comparison
```

每个试验组都从受保护的输入副本开始，在独立目录修改工程。最终从磁盘重新解析工程、核对 UUID、SHA-256、锁区、拓扑与所有工况，检查完成后再次验证输入文件未改变。查看 `ablation.json` 中的 `benchmark_sha256`、`config_sha256`、`project_sha256` 和 `original_sha256` 比较源码与输入。时长随环境变化。

## 模型和经验组

- 加上 `--providers openai,anthropic` 为每个指定厂商增加模型修复组和模型联合搜索组。需在环境中配置对应模型。命令只记录模型名和决策计数，不记录提示、模型原文或密钥。
- 加上 `--experience <已有的经验文件>` 单独增加含记忆的自主组。可重复指定。历史策略仅用于提出候选，新工程仍独立复算。
- 模型不可用、回退、缺少有效模型决策或未检索到经验时，分别标记 `UNAVAILABLE`、`FALLBACK`、`NO_MODEL_DECISION`、`NO_MEMORY_MATCH`。这些结果不纳入对应消融组的成功统计。
- 退出码 0 代表所有请求的组完成有效对照，某些组仍可能未达标。评测缺组、无法归因或执行失败返回 1。使用 `--strict` 时任一组未通过离线验收也返回 1。配置或目录错误返回 2。
