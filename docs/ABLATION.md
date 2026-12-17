# 最小扰动选优、陌生开源板与云端模型对照评测

[返回首页](../README.md) · [目标验收表](目标验收表.md) · [maze-car 配置](physpcb.maze.json) · [Volti DMX 配置](physpcb.volti_dmx.json) · [Volti Audio 配置](physpcb.volti_audio.json) · [Case 3 配置](physpcb.case3.json)

归档实跑数据：[maze-car](ablation-maze.json) · [maze-car 双模型](ablation-maze-llm.json) · [Volti DMX](ablation-volti_dmx.json) · [Volti DMX 双模型](ablation-volti_dmx-llm.json) · [Volti Audio (跨板经验)](ablation-volti_audio.json) · [Case 3](ablation-case3.json)

本页按**完全相同的离线核验口径**，把**选优准则的影响**、**不同供电拓扑陌生板上的方法差异**、**跨工程经验的命中/未命中影响**与**同版本云端模型决策/规则接管**拆开评测：

1. **冻结候选池选优对照**：把同一批经过磁盘重开、锁区核验和全工况复验的候选冻结去重后，分别按**物理裕量优先**（最小化最差工况利用率）与**扰动代价优先**（先要求全必检达标，再最小化改铜与过孔变动代价）选优。
2. **多拓扑陌生开源板对照**：固定上游仓库提交、PCB UUID、原板 `.epcb2` SHA-256、配置文件指纹与工况假设，在三块拓扑截然不同的真实开源板（无铺铜电池走线 `maze-car`、双隔离地平面含 8 处关键高速回流路径 `Volti Ext DMX`、双面完整 `AGND` 覆铜双运放板 `Volti Ext Audio`）以及内置 `case3` 上对照 `rules`、`hybrid`、`bayesian`、`nsga2` 与 `autonomous`。
3. **跨工程经验迁移审计**：记录真实跨板先验的相似度、门禁阈值（`0.50`）、实际命中、未命中原因、主要差异特征及相对无经验 `autonomous` 的实测变化。
4. **同版本云端模型实跑对照**：在 `v1.6.0` 下使用真实凭据运行 DeepSeek (`deepseek-chat`) 与 GLM (`glm-4.7`)，对照单模型闭环（`llm`）、模型引导多保真搜索（`llm_hybrid`）与无模型基线，记录真实调用数、有效决策数与规则接管次数（`fallback_count`）。

> 本页所有 `ablate` 对照均未请求官方 DRC（`official_drc="not_requested"`, `signed_off=false`），电流与限值为固定设计假设与模型计算，未做实板测温。唯一标注 `signed_off=true` 的先验 [experience-volti_dmx_d3v3.json](experience-volti_dmx_d3v3.json) 来自独立的本机官方重铺铜 + 官方 DRC 复验运行。

---

## 一、两类主陌生开源板与伴随对照板基线总览

| 工程与单板 | 上游仓库与固定提交 | PCB UUID | 原板 `.epcb2` SHA-256 (前 16 位) | 配置指纹 (前 16 位) | 供电拓扑与核心痛点 |
| --- | --- | --- | --- | --- | --- |
| `maze-car` (`VBAT`) | `NewbieXvwu/maze-car@e48fac498b3060fb6763bacf0779306994e9035e` (`eda/`) | `fda2ba1555e9ca0d` | `1e2e194a149968f1` | `f426acc187accddf` | 2 层无铺铜单轨双负载电池走线（7.4 V，0.5 A + 1.0 A），0 覆铜、0 回流违规，最差压降 `113.21 mV > 60 mV` |
| `Volti Ext DMX` (`5V_SYS`) | `julienchavas/Volti@973c81227f29a2aa5e19a59643c768ea160bad4f` (`hardware/Volti/`) | `778455304c5fd696` | `f11d4081a5d2bd3f` | `895a72f3594ff8b7` | 2 层**双隔离地平面**（`GND` L1/L2 + `GND_ISO` L1/L2，4 块覆铜），`5V_SYS` 1.0 A 最差压降 `26.87 mV > 25 mV`，且 `DMX_DP`/`DMX_DM` 含 **8 处关键高速回流路径违规**（6 跨槽 + 2 换层缺回流孔） |
| `Volti Ext Audio` (`A3V3`，跨板经验对照) | `julienchavas/Volti@973c81227f29a2aa5e19a59643c768ea160bad4f` (`hardware/Volti/`) | `f1937877bdb9a2d6` | `acbf48918b94f02f` | `2694b4700a03631b` | 2 层完整双面 `AGND` 覆铜，双运放 `A3V3`（3.3 V，0.3 A + 0.3 A），最差压降 `80.91 mV > 60 mV`，伴随 23 处丝印压焊盘 DFM 违规 |

---

## 二、陌生开源板 1：`maze-car`（无铺铜单轨双负载）

配置文件：[physpcb.maze.json](physpcb.maze.json) · 实跑数据：[ablation-maze.json](ablation-maze.json)

- 限值：压降上限 `60.0 mV`，温升上限 `25.0 °C`（7.4 V，0.5 A + 1.0 A，3 工况；每搜索组最多 3 轮、4 个独立全工况候选）。
- 原板最差工况：压降 `113.21 mV`（余量 `-53.21 mV / -88.7%`），温升 `9.04 °C`（余量 `+15.96 °C / +63.9%`）。

### 2.1 冻结同一批全工况复验候选（12 个唯一候选，12 个达标）

| 选优准则 | 选中候选 | 策略 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 总改铜 mm² | 过孔变化 | 扰动代价 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 物理裕量优先 | `p11` | `add_parallel_layer_shunt` | 39.78 | +20.22 (+33.7%) | 2.98 | +22.02 (+88.1%) | 94.66 | 0.00 | 94.66 | 24 | 118.66 |
| 扰动代价优先 | `p01` | `widen_trace_in_corridor` | 57.82 | +2.18 (+3.6%) | 4.67 | +20.33 (+81.3%) | 45.24 | 0.00 | 45.24 | 0 | 45.24 |
| **差值（扰动 − 裕量）** | — | — | **+18.04** | **-18.04 (-30.1%)** | **+1.69** | **-1.69 (-6.8%)** | **-49.43** | **+0.00** | **-49.43** | **-24** | **-73.43** |

单臂内部冻结池对照：

| 搜索臂 | 达标/总全工况 | 裕量优先 (压降 / 增铜 / 过孔) | 扰动优先 (压降 / 增铜 / 过孔) | Δ增铜 mm² | Δ过孔 | Δ压降余量 mV |
| --- | ---: | --- | --- | ---: | ---: | ---: |
| `hybrid` | 4/4 | 44.22 mV / 81.16 mm² / 24 孔 | 49.45 mV / 64.51 mm² / 0 孔 | -16.64 | -24 | -5.23 |
| `bayesian` | 4/4 | 39.78 mV / 94.66 mm² / 24 孔 | 47.75 mV / 71.06 mm² / 24 孔 | -23.61 | +0 | -7.96 |
| `nsga2` | 4/4 | 39.78 mV / 94.66 mm² / 24 孔 | 57.82 mV / 45.24 mm² / 0 孔 | -49.43 | -24 | -18.04 |
| `autonomous` | 4/4 | 47.82 mV / 70.20 mm² / 16 孔 | 55.85 mV / 51.68 mm² / 16 孔 | -18.52 | +0 | -8.03 |

### 2.2 端到端结果、搜索开销、缓存命中与耗时

| 方法 | 离线达标 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 过孔变化 | 扰动代价 | 选中策略 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 原板 | 否 | 113.21 | -53.21 (-88.7%) | 9.04 | +15.96 (+63.9%) | 0.00 | 0.00 | 0 | 0.00 | `original` |
| `rules` | 否 | 69.88 | -9.88 (-16.5%) | 5.58 | +19.43 (+77.7%) | 28.25 | 0.00 | 0 | 28.25 | `HEALED`（标称） |
| `hybrid` | 是 | 44.22 | +15.78 (+26.3%) | 3.25 | +21.75 (+87.0%) | 81.16 | 0.00 | 24 | 105.16 | `add_parallel_layer_shunt` |
| `bayesian` | 是 | 39.78 | +20.22 (+33.7%) | 2.98 | +22.02 (+88.1%) | 94.66 | 0.00 | 24 | 118.66 | `add_parallel_layer_shunt` |
| `nsga2` | 是 | 39.78 | +20.22 (+33.7%) | 2.98 | +22.02 (+88.1%) | 94.66 | 0.00 | 24 | 118.66 | `add_parallel_layer_shunt` |
| `autonomous` | 是 | 55.85 | +4.15 (+6.9%) | 4.06 | +20.94 (+83.8%) | 51.68 | 0.00 | 16 | 67.68 | `add_parallel_layer_shunt` |

| 方法 | 试修数 | 失败试修 (编/重/粗/标/全) | 粗筛 | 标称精算 | 全工况精算 | RailCache 命中/总计 | 几何缓存复用率 | 分阶段耗时 (编/粗/标/全 s) | 总耗时 s |
| --- | ---: | --- | ---: | ---: | ---: | --- | ---: | --- | ---: |
| `rules` | 1 | 回滚 0 | — | — | — | — | — | — | 1.68 |
| `hybrid` | 16 | 1/0/0/1/0 | 15 | 8 | 4 | 0/11 (0%) | 29.9% | 2.39/0.89/1.79/4.02 | 13.27 |
| `bayesian` | 16 | 3/0/0/2/0 | 13 | 8 | 4 | 0/11 (0%) | 28.7% | 2.47/0.51/1.80/3.66 | 12.83 |
| `nsga2` | 16 | 0/0/0/0/0 | 16 | 8 | 4 | 0/11 (0%) | 29.1% | 2.82/0.49/2.04/3.64 | 13.29 |
| `autonomous` | 16 | 4/0/0/2/0 | 12 | 8 | 4 | 0/11 (0%) | 29.4% | 5.01/0.38/1.86/3.78 | 15.55 |

---

## 三、陌生开源板 2：`Volti Ext DMX`（双隔离地平面 + 8 处关键高速回流路径）

配置文件：[physpcb.volti_dmx.json](physpcb.volti_dmx.json) · 实跑数据：[ablation-volti_dmx.json](ablation-volti_dmx.json)

- 限值：压降上限 `25.0 mV`，温升上限 `25.0 °C`（`5V_SYS` 5.0 V，1.0 A，3 工况；每搜索组最多 3 轮、4 个独立全工况候选；必检残留回流违规 `SPLIT_PLANE_CROSSING` / `GND_FLOATING_ISLAND` / `LAYER_TRANSITION_NO_RETURN_VIA`）。
- 原板最差工况：压降 `26.87 mV`（余量 `-1.87 mV / -7.5%`，标称角 `21.83 mV` 未超限但薄铜高温最差角超限），温升 `2.73 °C`，同时 `DMX_DP`/`DMX_DM` 存在 **8 处 `GND_ISO` 侧关键回流违规**（0 原板 DFM、0 原板阻抗违规）。

### 3.1 冻结同一批全工况复验候选（4 个唯一候选，3 个达标，1 个压降 25.11 mV 被拦截）

| 选优准则 | 选中候选 | 策略 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 总改铜 mm² | 过孔变化 | 扰动代价 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 物理裕量优先 | `p03` | `widen_trace_in_corridor` | 18.03 | +6.97 (+27.9%) | 1.79 | +23.21 (+92.9%) | 6.85 | 0.00 | 6.85 | 15 | 21.85 |
| 扰动代价优先 | `p01` | `widen_trace_in_corridor` | 24.98 | +0.02 (+0.1%) | 2.62 | +22.38 (+89.5%) | 1.91 | 0.00 | 1.91 | 15 | 16.91 |
| **差值（扰动 − 裕量）** | — | — | **+6.95** | **-6.95 (-27.8%)** | **+0.84** | **-0.84 (-3.4%)** | **-4.94** | **+0.00** | **-4.94** | **+0** | **-4.94** |

> 3 个达标候选均在 `GND_ISO` 跨分割/换层位点放置 15 颗回流缝合过孔，将 8 处关键回流违规**全部清零（8 → 0）**且无新增 DFM/阻抗/拓扑违规；在此前提下，最小扰动选优将电源走线增铜从 `6.85 mm²` 压至 `1.91 mm²`（**-72.1%**）。

### 3.2 端到端结果、搜索开销、缓存命中与耗时

| 方法 | 离线达标 | 最差压降 mV | 压降余量 mV (%) | 最大温升 °C | 温升余量 °C (%) | 增铜 mm² | 移铜 mm² | 过孔变化 | 扰动代价 | 选中策略 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 原板 | 否 | 26.87 | -1.87 (-7.5%) | 2.73 | +22.27 (+89.1%) | 0.00 | 0.00 | 0 | 0.00 | `original` |
| `rules` | 否 | 26.87 | -1.87 (-7.5%) | 2.73 | +22.27 (+89.1%) | 0.25 | 0.00 | 6 | 6.25 | `HEALED`（标称漏最差角与残留回流） |
| `hybrid` | 是 | 18.89 | +6.11 (+24.4%) | 1.88 | +23.12 (+92.5%) | 5.86 | 0.00 | 15 | 20.86 | `widen_trace_in_corridor` |
| `bayesian` | 是 | 18.89 | +6.11 (+24.4%) | 1.88 | +23.12 (+92.5%) | 5.86 | 0.00 | 15 | 20.86 | `widen_trace_in_corridor` |
| `nsga2` | 是 | 18.03 | +6.97 (+27.9%) | 1.79 | +23.21 (+92.9%) | 6.85 | 0.00 | 15 | 21.85 | `widen_trace_in_corridor` |
| `autonomous` | 是 | 18.89 | +6.11 (+24.4%) | 1.88 | +23.12 (+92.5%) | 5.86 | 0.00 | 15 | 20.86 | `widen_trace_in_corridor` |
| `autonomous_memory` | 否 (`NO_MEMORY_MATCH`) | 18.89 | +6.11 (+24.4%) | 1.88 | +23.12 (+92.5%) | 5.86 | 0.00 | 15 | 20.86 | `widen_trace_in_corridor`（经验未命中） |

| 方法 | 试修数 | 失败试修 (编/重/粗/标/全) | 粗筛 | 标称精算 | 全工况精算 | RailCache 命中/总计 | 几何缓存复用率 | 分阶段耗时 (编/粗/标/全 s) | 总耗时 s |
| --- | ---: | --- | ---: | ---: | ---: | --- | ---: | --- | ---: |
| `rules` | 3 | 回滚 0 | — | — | — | — | — | — | 2.79 |
| `hybrid` | 16 | 3/2/0/5/0 | 11 | 8 | 2 | 0/11 (0%) | 41.7% | 8.05/0.42/2.69/1.85 | 17.39 |
| `bayesian` | 16 | 2/2/0/5/0 | 12 | 8 | 2 | 0/11 (0%) | 41.7% | 8.56/0.35/2.03/3.35 | 18.70 |
| `nsga2` | 16 | 1/2/0/2/2 | 13 | 8 | 4 | 0/11 (0%) | 30.7% | 10.34/0.40/2.09/4.62 | 23.43 |
| `autonomous` | 16 | 2/0/0/3/3 | 14 | 8 | 4 | 0/11 (0%) | 31.1% | 10.77/0.40/2.07/4.15 | 21.80 |
| `autonomous_memory` | 16 | 2/0/0/3/3 | 14 | 8 | 4 | 0/11 (0%) | 31.1% | 11.21/0.39/2.06/5.71 | 23.94 |

---

## 四、跨工程经验迁移实测（实际命中、未命中与影响）

两份外部纯数值先验均由真实开源板导出（`schema=1`，不含路径或 UUID）：

- [experience-maze.json](experience-maze.json)：来自 `maze-car` (`fda2ba1555e9ca0d`，`VBAT`)，成功策略 `add_parallel_layer_shunt`；
- [experience-volti_dmx_d3v3.json](experience-volti_dmx_d3v3.json)：来自 `Volti Ext DMX` (`778455304c5fd696`，`D3V3` 轨，且已完成本机官方重铺铜与 DRC 签核 `signed_off=true`)，成功策略 `widen_trace_in_corridor`（宽度比 `1.5×`）。

### 4.1 跨板检索命中与未命中明细（门禁阈值 `0.50`）

| 目标板（独立物理 PCB） | 经验来源板 | 相似度 | 阈值 | 是否命中 | 未命中原因 | 主要差异特征 | 源成功策略 | 匹配本地算子 |
| --- | --- | ---: | ---: | --- | --- | --- | --- | --- |
| `Volti Ext DMX` (`5V_SYS`, `778455304c5fd696`) | `maze-car` (`fda2ba1555e9ca0d`) | `0.3589` | `0.50` | **否** | `similarity_below_threshold` | `tracks, loads, voltage_v` | `add_parallel_layer_shunt` | `—` |
| `Volti Ext Audio` (`A3V3`, `f1937877bdb9a2d6`) | `maze-car` (`fda2ba1555e9ca0d`) | `0.1498` | `0.50` | **否** | `similarity_below_threshold` | `vias, tracks, voltage_v` | `add_parallel_layer_shunt` | `—` |
| `Volti Ext Audio` (`A3V3`, `f1937877bdb9a2d6`) | `Volti Ext DMX` (`D3V3`, `778455304c5fd696`) | `0.6428` | `0.50` | **是** | `—` | `vias, width_mil, tracks` | `widen_trace_in_corridor` | `widen_trace_in_corridor` |

### 4.2 对无经验 `autonomous` 的实测影响

| 实测场景 | 记忆臂状态 | 检索命中数 | 交付文件与 `autonomous` 相同 | 无经验 `autonomous` (压降 / 改铜 / 代价) | 带经验 `autonomous_memory` (压降 / 改铜 / 代价) | Δ压降 mV | Δ总改铜 mm² | Δ扰动代价 | Δ耗时 s | 实测结论 |
| --- | --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| `Volti Ext DMX` ← `maze-car` | `NO_MEMORY_MATCH` | `0` | 是 | `18.89 mV / 5.86 mm² / 20.86` | `18.89 mV / 5.86 mm² / 20.86` | `+0.00` | `+0.00` | `+0.00` | `+2.14` | 门禁正确拦截不相似板先验，零盲目迁移 |
| `Volti Ext Audio` ← `maze-car` + `Volti DMX D3V3` | `COMPLETED` | `1` | **否** | `49.68 mV / 9.58 mm² / 11.88`（1/3 达标） | `58.11 mV / 6.64 mm² / 8.94`（2/3 达标） | `+8.43` | **`-2.95` (-30.8%)** | **`-2.95`** | `+1.31` | 拦截 `maze-car` 同时命中 `Volti DMX D3V3`，在相同预算下发现无经验臂未触及的更小扰动达标解 `p01`（并清零 23 处丝印 DFM） |

完整 `Volti Ext Audio` 全 6 臂对照数据见 [ablation-volti_audio.json](ablation-volti_audio.json)（`rules` `80.91 mV` 与 `nsga2` `64.19 mV` 不达标；`hybrid`/`bayesian` 为 `36.07 mV / 20.16 mm²`，冻结池扰动优先比裕量优先减少改铜 `13.53 mm² / -67.1%`）。

---

## 五、同版本云端模型实跑对照（DeepSeek & GLM：真实决策 vs 规则接管）

`v1.6.0` 的云端对照在两块陌生板上分别实跑 DeepSeek（`deepseek-chat`）与 GLM（`glm-4.7`），归档数据见 [ablation-maze-llm.json](ablation-maze-llm.json) 与 [ablation-volti_dmx-llm.json](ablation-volti_dmx-llm.json)。凭据通过环境变量传入。下文 v1.7.0 的配对评测只运行本地方法。

### 5.1 `maze-car` (`VBAT`, 限值 `60.0 mV`) 同版本模型对照

| 试验臂 | 模型标识 | 状态 | 离线达标 | 模型调用 | 有效决策 | 规则接管 (fallback) | 最差压降 mV | 最大温升 °C | 总改铜 mm² | 过孔变化 | 扰动代价 | 耗时 s |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `rules`（基线） | — | `COMPLETED` | 否 | 0 | 0 | 0 | 69.88 | 5.58 | 28.25 | 0 | 28.25 | 1.65 |
| `autonomous`（基线） | — | `COMPLETED` | 是 | 0 | 0 | 0 | 55.85 | 4.06 | 51.68 | 16 | 67.68 | 13.97 |
| `llm_deepseek` | `deepseek-chat` | `COMPLETED` | 否 | 3 | 3 | 0 (否) | 74.62 | 7.36 | 26.15 | 0 | 26.15 | 9.13 |
| `llm_hybrid_deepseek` | `deepseek-chat` | `COMPLETED` | **是** | 3 | 3 | 0 (否) | **57.82** | 4.67 | **45.24** | **0** | **45.24** | 17.60 |
| `llm_glm` | `glm-4.7` | `COMPLETED` | 是 | 3 | 3 | 0 (否) | 45.32 | 5.65 | 94.37 | 12 | 106.37 | 17.16 |
| `llm_hybrid_glm` | `glm-4.7` | `COMPLETED` | **是** | 3 | 3 | 0 (否) | **57.82** | 4.67 | **45.24** | **0** | **45.24** | 22.93 |

### 5.2 `Volti Ext DMX` (`5V_SYS`, 限值 `25.0 mV` + 8 处回流清零) 同版本模型对照

| 试验臂 | 模型标识 | 状态 | 离线达标 | 模型调用 | 有效决策 | 规则接管 (fallback) | 最差压降 mV | 最大温升 °C | 总改铜 mm² | 过孔变化 | 扰动代价 | 耗时 s |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `rules`（基线） | — | `COMPLETED` | 否 | 0 | 0 | 0 | 26.87 | 2.73 | 0.25 | 6 | 6.25 | 2.79 |
| `autonomous`（基线） | — | `COMPLETED` | 是 | 0 | 0 | 0 | 18.89 | 1.88 | 5.86 | 15 | 20.86 | 24.46 |
| `llm_deepseek` | `deepseek-chat` | `COMPLETED` | 否 | 3 | 3 | 0 (否) | 26.87 | 2.73 | 4.42 | 0 | 8.85 | 14.49 |
| `llm_hybrid_deepseek` | `deepseek-chat` | `COMPLETED` | **是** | 3 | 3 | 0 (否) | **20.46** | 2.05 | **4.33** | 15 | **19.33** | 25.81 |
| `llm_glm` | `glm-4.7` | `COMPLETED` | 否 | 3 | 3 | 0 (否) | 26.87 | 2.73 | 0.00 | 0 | 0.00 | 30.86 |
| `llm_hybrid_glm` | `glm-4.7` | `COMPLETED` | **是** | 3 | 3 | 0 (否) | **18.89** | 1.88 | **5.86** | 15 | **20.86** | 29.22 |

> **模型对照观察**：
> 1. 两板共 8 个云端模型臂累计 **24 次真实云端调用、24 次有效结构化决策、0 次规则接管回退**；当网络超时、API 异常或模型输出非法 JSON 触发规则接管时，框架自动记录 `fallback_count > 0`、`state="FALLBACK"` 与 `comparable=false`（见 [test_ablation.py](../tests/test_ablation.py)），禁止将规则接管伪装为模型成绩。
> 2. **单模型闭环（`llm`）在陌生板上并不稳定**：`maze-car` 上 DeepSeek 未达标、GLM 虽达标但改铜 `94.37 mm²` + `12` 孔（扰动 `106.37`）；`Volti Ext DMX` 上两家单模型闭环均未通过最差角压降与 8 处回流门禁（DeepSeek 3 步 2 回滚，GLM 3 步 3 回滚）。
> 3. **模型嵌入多保真物理搜索与最小扰动门禁（`llm_hybrid`）后全面稳定**：两板 4 个 `llm_hybrid` 臂 **4/4 全工况离线达标**；其中 `maze-car` 上两家均收敛到 `0` 过孔优解（扰动 `45.24`，比无模型 `autonomous` 降 **`-33.2%`**），`Volti Ext DMX` 上 `llm_hybrid_deepseek` 进一步将改铜由 `5.86 mm²` 压至 `4.33 mm²`（`-26.1%`，8 处回流同步清零）。

---

## 六、仓库内置工程 `case3` 对照（零外部下载，一键复算）

选用仓库自带 [case3_narrow_corridor_rollback](../cases/case3_narrow_corridor_rollback/project)（`pcb_uuid=31fcc6617aca97ff`，原板 `.epcb2` SHA-256 `bc92d8d4b6c4d8438a4d3906587e760cbceb7e42d6647c541fd66861e7a48369`，配置指纹 `081a2fbe97c2f6019a418ccac2ccd1616f3d6746b3e173c4f01c4160e9ffe466`），实跑数据见 [ablation-case3.json](ablation-case3.json)。

- 冻结同一批 12 个唯一全工况候选（11 达标，1 个温升 `31.06 °C` 超限被拦截）：物理裕量优先 `p11`（`21.94 mV / 14.96 °C / 65.44 mm² / 8 孔`）vs 扰动代价优先 `p01`（`37.86 mV / 26.89 °C / 37.90 mm² / 8 孔`），改铜减少 **`-27.54 mm²`（-42.1%）**，仍严格满足全部必检限值。
- 端到端：`rules`（`28.25 mV / 49.86 mm²`）、`hybrid`（`29.29 mV / 48.17 mm²`）、`bayesian`（`25.14 mV / 56.41 mm²`）、`nsga2`（`21.94 mV / 65.44 mm²`）、`autonomous`（`37.86 mV / 37.90 mm²`）全部离线达标；几何增量缓存复用率 `20.0%–31.4%`。

---

## 七、归因结论（原样保留可分辨与不可分辨事实）

1. **最小扰动选优的作用跨板稳定且可复算**：在四块板同一批冻结达标池上，仅切换选优准则即将改铜面积分别减少 **`-52.2%`（`maze-car`）**、**`-72.1%`（`Volti Ext DMX`）**、**`-67.1%`（`Volti Ext Audio`）** 与 **`-42.1%`（`case3`）**，并在 `maze-car` 上将 24 颗过孔变更归零，同时保持全部电热、DFM、阻抗与回流约束达标。
2. **搜索方法本身的稳定优势仍不能从当前小预算样本中分辨**：在四块板上，`hybrid` 均未在双目标上同时超过单独的 `bayesian` / `nsga2`（`hybrid_outperforms_single_methods=false`）；`case3` 与 `Volti Ext Audio` 呈现明确的前沿区段互补（`search_method_gain_distinguishable=false`）；`maze-car` 与 `Volti Ext DMX` 虽出现单种子一端占优，但单种子小预算样本不能外推为搜索算法的普遍收益，结论按实保留。
3. **跨工程经验迁移具备可控门禁与真实跨板收益**：不相似板（`0.3589`、`0.1498`）均被 `0.50` 相似度门禁安全拦截；跨物理板相似拓扑（`Volti DMX D3V3` → `Volti Audio A3V3`，`0.6428`）成功命中并将改铜再降 `30.8%`。
4. **缓存与耗时真相**：探索模式下的独立全工况复验 (`full`) 为保证无状态独立核查而禁用 `RailCache`，因此 `RailCache` 命中为 `0%`；真实产生复用的是 `CopperModel.updated` 增量几何缓存，四块板复用率为 **`20.0%–44.8%`**。

---

## 八、v1.7.0 配对多种子搜索评测与断点恢复

对 Case 3 和此前用于陌生板对照的 maze-car，分别以三个相同固定种子（17、29、41）运行规则基线、hybrid、Bayesian、NSGA-II 和 autonomous。每个种子均有独立候选目录和离线磁盘复验。两块板的四个搜索方法均 **3/3 达标**，规则规划均 0/3。摘要中的 `all_search_methods_passed=true` 表示四种搜索方法均达标，`all_offline_passed=false` 表示包含规则基线的整批方法仍有未达标项。`--strict` 检查全部请求方法。统计只描述这两个工程和既定预算。

| 工程 | 搜索方法 | 最差压降中位数 | 温升中位数 | 扰动代价中位数 | 改铜面积中位数 | 过孔变化中位数 |
|---|---|---:|---:|---:|---:|---:|
| Case 3 | autonomous | 37.86 mV | 26.89 °C | 46.90 | 37.90 mm² | 8 |
| Case 3 | hybrid / Bayesian | 29.29 mV | 20.56 °C | 57.17 | 48.17 mm² | 8 |
| Case 3 | NSGA-II | 28.55 mV | 20.04 °C | 58.57 | 49.57 mm² | 8 |
| maze-car | autonomous | 57.49 mV | 4.28 °C | 53.92 | 45.92 mm² | 8 |
| maze-car | hybrid / Bayesian | 44.49 mV | 3.02 °C | 121.22 | 89.22 mm² | 32 |
| maze-car | NSGA-II | 40.50 mV | 2.93 °C | 118.66 | 94.62 mm² | 24 |

上表的改铜和过孔变化上限分别为 100 mm²、32 个。两块板上的自主精修各有三次配对运行的扰动代价低于 hybrid，代价差中位数分别为 −10.27、−67.29。同时，自主精修留下的压降和温升裕量更小。各指标独立取中位数，可能来自不同候选。Case 3 的规则基线仍有 10 处 DFM 违规，maze-car 的规则基线最差压降为 69.88 mV。

### 收紧改版预算后，哪些方法仍能找到解

第一次在 maze-car 设定 **60 mm² 和 16 个过孔变化**，hybrid 和 Bayesian 各 0/3，autonomous 和 NSGA-II 各 3/3。随后增加了上表的宽预算对照，并调整搜索流程，在生成沙盒候选后提前回滚超预算几何，把全工况名额留给其余候选。两档都要求预留 2% 压降和 5% 温升裕量。每次搜索至多完整复算 4 个候选，Case 3 最多 2 轮，maze-car 最多 3 轮。

以相同工程、配置和种子重跑 60 mm² 档，四种搜索方法均 3/3 通过，规则基线 0/3。autonomous、hybrid 和 Bayesian 的压降中位数均为 55.05 mV，改铜 53.06 mm²，过孔变化 16 个。NSGA-II 的对应值为 52.72 mV、55.94 mm²、0 个，扰动代价中位数更低。两次运行的代码指纹不同，结果只描述本组试验。

[调整前的完整记录](ablation-paired-maze-tight-before.json) · [调整后的完整记录](ablation-paired-maze-tight.json) · [相同的收紧预算配置](physpcb.seed_maze_tight.json)

结果绑定输入 PCB 哈希、PCB UUID、工程和代码基准指纹及配置摘要。[Case 3 完整结果](ablation-paired-case3.json) · [maze-car 完整结果](ablation-paired-maze.json) · [Case 3 配置](physpcb.seed_case3.json) · [maze-car 配置](physpcb.seed_maze.json)

```bash
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.seed_case3.json --seeds 17,29,41 --seed-workers 3 --out tmp_out/paired-seeds
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.seed_case3.json --seeds 17,29,41 --resume --out tmp_out/paired-seeds
```

若运行中断，`--resume` 只复用报告和文件树哈希均与回执一致的完整种子。中断的结果保留在磁盘，程序会新建重试目录从该种子开头重跑。清单绑定版本、代码基准、配置、PCB UUID 和源目录哈希，任一变化时停止恢复。maze-car 的源工程见第一节的固定提交，使用其 `eda/` 目录及上面的对应配置复现。

`--seed-workers` 取 1 到 8，默认 1。父进程校验回执、写入新回执，并按输入顺序汇总。只有两个或更多未完成的种子且进程上限大于 1 时才启动子进程。各子进程仍按 `optimization.workers` 运行候选线程。多进程会增加峰值内存占用，机器资源有限时可降低进程数。恢复时允许更改进程上限。规则基线新增元素的 ID 由输入板摘要和评测方法确定，便于核对串并行输出 PCB 的字节。

在单次 `optimize` 中恢复未完成的候选队列，请参阅[搜索中断恢复](SEARCH_RECOVERY.md)。

---

## 九、一键复现命令

### 1. 复现内置 `case3`（无需联网）

```bash
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --out tmp_out/compare-case3 --include-search-methods
```

### 2. 复现陌生开源板 1：`maze-car`（及同版本云端模型对照）

```bash
git clone --no-checkout https://github.com/NewbieXvwu/maze-car.git tmp_out/maze-upstream
git -C tmp_out/maze-upstream archive --format=tar --output=../maze-input.tar e48fac498b3060fb6763bacf0779306994e9035e eda/maze-car.eprj3 eda/pcb eda/sch eda/panel
mkdir tmp_out/maze-input
tar -xf tmp_out/maze-input.tar -C tmp_out/maze-input
physpcb ablate tmp_out/maze-input/eda --config docs/physpcb.maze.json --out tmp_out/compare-maze --include-search-methods
# 附加双云端模型对照（需先在环境变量配置 DEEPSEEK_API_KEY 与 ZHIPU_API_KEY）
physpcb ablate tmp_out/maze-input/eda --config docs/physpcb.maze.json --out tmp_out/compare-maze-llm --providers deepseek,glm
```

### 3. 复现陌生开源板 2 & 3：`Volti Ext DMX` 与 `Volti Ext Audio`（含跨工程经验命中/未命中与云端模型）

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/julienchavas/Volti.git tmp_out/volti-upstream
git -C tmp_out/volti-upstream checkout 973c81227f29a2aa5e19a59643c768ea160bad4f
git -C tmp_out/volti-upstream sparse-checkout set hardware/Volti
# Volti Ext DMX：全方法对照 + 来自 maze-car 的未命中经验实测
physpcb ablate tmp_out/volti-upstream/hardware/Volti --config docs/physpcb.volti_dmx.json --out tmp_out/compare-volti-dmx --include-search-methods --experience docs/experience-maze.json
# Volti Ext DMX：同版本云端模型对照
physpcb ablate tmp_out/volti-upstream/hardware/Volti --config docs/physpcb.volti_dmx.json --out tmp_out/compare-volti-dmx-llm --providers deepseek,glm
# Volti Ext Audio：全方法对照 + 并发跨板未命中 (maze-car) 与命中 (Volti DMX D3V3) 实测
physpcb ablate tmp_out/volti-upstream/hardware/Volti --config docs/physpcb.volti_audio.json --out tmp_out/compare-volti-audio --include-search-methods --experience docs/experience-maze.json --experience docs/experience-volti_dmx_d3v3.json
```

每个试验组都从受保护的输入副本开始，在独立目录修改工程，最终从磁盘重新解析、核对 UUID、SHA-256、锁区、拓扑与全工况，检查完成后再次验证输入文件未改变。生成目录下同时输出 `ablation.json`（完整结构化数据）与 `ablation.md`（中文对照报告）。
