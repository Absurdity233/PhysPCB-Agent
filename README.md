# PhysPCB-Agent（铜场智修）`v0.2.0`

[![CI](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg)](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/JLCEDA_Pro-.eprj3_V3_Verified-0066FF.svg)](docs/目标验收表.md)
[![MCP Server](https://img.shields.io/badge/MCP-6_Tools-0F766E.svg)](src/physpcb/mcp_server.py)

> **面向嘉立创 EDA 专业版（`.eprj3` + `lceda-pro` CLI）的多物理场感知 PCB 自动精修、事务级原地自愈 Agent 与开源硬件物理基准（`PhysPCB-Bench`）**

`#嘉立创EDA AI生态热身赛`

## 一句话定位

现有 AI 画板工具与社区开源初版工程往往能通过语法级 ERC/DRC，但板级物理隐患重重（大电流走线压降超标、不规则铜皮缩颈电流拥挤、局部温升过热、USB/差分受控阻抗偏差、去耦环路过大、高速线跨参考地分割、丝印压焊盘）；而现有审查与 Diff 工具大多只读不写。

**PhysPCB-Agent（铜场智修）** 构建了 **「纯 Python 5 引擎多物理场真源计算 → 多目标 Agent 决策 → `.epcb2` V3 Append-Only 事务原地写回 → `lceda-pro` CLI 重铺铜与官方 `checkDetailed` DRC 闭环 → 失败 $O(1)$ 自动回滚反思自愈」** 的完整闭环，同时提供独立 CLI、6 工具 MCP Server、标准 `SKILL.md` 及 GitHub Actions CI 门禁。

## 核心架构与技术亮点（v0.2）

1. **官方 V3 Append-Only 事务回滚引擎（`src/physpcb/tx_engine.py`）**：
   - 完整实现 EasyEDA Pro `.epcb2` 多 `DOCHEAD` 段解析与 `(type, id, ticket)` 最终一致性折叠、真实 `mil` 铜厚/板厚解析与封装焊盘全局坐标变换；
   - 严格按官方 `|\n` 记录分隔协议追加写入，支持字节游标 **$O(1)$ 毫秒级零损回滚**，机械约束锁位移严格 `= 0.00 mm`，每轮变更均过本机 `lceda-pro format validate`（`0 ERROR`）。
2. **五大纯 Python 确定性物理与工艺引擎（零商业软件依赖）**：
   - **Engine 1A（`ir_drop.py`）**：2D 节点导纳矩阵（$G\cdot V=I$）直流压降与 IPC-2152 电热耦合温升求解器 + 矢量热力 SVG；
   - **Engine 1B（`pour_fdm.py`）**：**不规则带挖空覆铜（`POUR`/`POURED`）连续 2D 有限差分电热 PDE 求解器**（分布焊盘边界消除点源奇异，精准捕捉铜皮缩颈电流拥挤并输出 2D 像素场云图）；
   - **Engine 2A（`loop_return.py`）**：去耦电容物理环路面积 $A_{\text{loop}}$ 与参考地跨分割回流分析器；
   - **Engine 2B（`impedance.py`）**：**嘉立创真实板厂叠层库**（`JLC04161H-7628/3313/2313` 等）Hammerstad-Jensen 单端与固定中心距自洽耦合差分阻抗求解器（50Ω / 90Ω / 100Ω / 120Ω）；
   - **Engine 3 & 4（`dfm_geom.py`、`astar_router.py`、`schematic.py`）**：Shapely `STRtree` 嘉立创 DFM 几何内核 + **45° 工程风局部网格 A* 障碍感知微布线器** + **`.esch2` 原理图器件与三源可审计负载电流推导**。
3. **本机 `lceda-pro` CLI 实机闭环（已实测 JLCEDA Pro `4.1.128`）**：
   - 驱动桌面端执行 `rebuildAllCopperRegions()` 全板重铺铜、`pcb_Document.save()` 保存、`pcb_Drc.checkDetailed({includeGroups:true})` 官方 DRC 门禁与 `getCurrentRenderedAreaImage()` 前后真实 2D 渲染图导出。
4. **三视图离线交互式 HTML 验收报告（`src/physpcb/report.py`）**：
   - 零外部 CDN，断网秒开；支持 **2D 支路热力场卷帘 / 2D 不规则覆铜 FDM 云图 / 嘉立创官方真实 2D 渲染图卷帘** 三视图切换 + 受控阻抗表 + 官方 DRC 8 分组对照表 + Agent 回滚时间轴 + SHA-256 证据指纹。
5. **14 家全球主流模型厂商统一评测引擎（`physpcb eval`）**：
   - 内置 OpenAI 兼容 / Anthropic / Gemini / Ollama 本地三协议适配层，一条命令在 `cases/` 全套基准工程上产出可复现 `evals/MODEL_MATRIX.md` 与脱敏 Trace（API Key 仅从环境变量读取）。

## 快速开始

### 1. 安装（Python 3.10+）

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. 环境自检与工程解析

```bash
physpcb doctor
physpcb inspect tests/fixtures/official_example
```

### 3. 运行全套回归测试与 `PhysPCB-Bench` 4 案评测

```bash
# 运行全部 11 项单元与端到端回归测试（本机开启 JLCEDA Pro 时自动运行实机 CLI 闭环测试）
pytest -v

# 运行 4 块独立 .eprj3 基准工程并生成 evals/MODEL_MATRIX.md
physpcb eval --cases cases --runs tmp_out/bench_runs --matrix-out evals/MODEL_MATRIX.md --include-baseline

# 指定任意已配置环境变量 Key 的模型厂商实测（如 DeepSeek / OpenAI / Gemini / Anthropic / Qwen / Ollama）
# export DEEPSEEK_API_KEY=<your_key>
# physpcb eval --cases cases --providers deepseek
```

### 4. 单板自愈闭环与 MCP / Agent Skill 集成

```bash
# 自愈并输出三视图卷帘 HTML 报告（加 --verify-cli 启用本机官方重铺铜、DRC 与 2D 渲染对比）
physpcb heal cases/case3_narrow_corridor_rollback/project --out tmp_out/demo --net VBUS_PWR --load-a 3.5 --probe-rollback --verify-cli

# 启动标准 6 工具 stdio MCP Server（可直接接在画板 Agent 下游）
physpcb mcp
```

## `PhysPCB-Bench` 独立基准测试工程集（`cases/`）

每块基准工程均包含完整 `.eprj3` 目录与机器验收契约 `case_spec.json`，并已通过本机 `lceda-pro format validate`（`0 ERROR`）：

| 基准案例 | 类型 | 核心验证能力 | 关键验收断言 |
| :--- | :---: | :--- | :--- |
| `cases/case1_power_pour_neck` | 正常 | 功率走线压降 + **2D 异形挖空覆铜缩颈 FDM 云图** + 丝印 DFM | 压降降幅 ≥ 60%、精准定位缩颈热点（`J > 45 A/mm²`）、DFM 归零、锁区位移 `0.00 mm` |
| `cases/case2_highspeed_impedance_astar` | 正常 | **嘉立创叠层 USB 90Ω 差分阻抗自洽调宽** + **45° A* 绕障重布线** | `SPI_CLK` 绕避 `GND` 过孔碰撞清零、USB 差分阻抗收敛进 `±10%` 且间距 ≥ 5 mil、DFM 归零 |
| `cases/case3_narrow_corridor_rollback` | 异常 A | **窄走廊强加宽触发碰撞 DRC → $O(1)$ 回滚 → Tier 2 异层并联分流自愈** | 必现 `ROLLED_BACK` 与 `add_parallel_layer_shunt COMMITTED`、压降降幅 ≥ 80%、0 碰撞 |
| `cases/case4_infeasible_lock` | 异常 B | **物理极限无解硬锁拒止**（20A 走 10mil 1oz 锁死加宽换层） | 返回 `REJECTED_INFEASIBLE`、原工程 SHA-256 0 字节改动、给出 IPC-2152 缺口与 3 套折中方案 |

## 文档与生态文件导航

- 立项申报材料：[docs/立项目标.md](docs/立项目标.md)
- 目标验收表：[docs/目标验收表.md](docs/目标验收表.md)
- 多模型兼容矩阵：[evals/MODEL_MATRIX.md](evals/MODEL_MATRIX.md)
- Agent Skill 描述文件：[SKILL.md](SKILL.md)
- GitHub Actions 物理门禁 CI：[.github/workflows/physpcb-ci.yml](.github/workflows/physpcb-ci.yml)

---

#嘉立创EDA AI生态热身赛
