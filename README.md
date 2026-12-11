# PhysPCB-Agent（铜场智修）`v0.3.0`

[![CI](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg)](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml)
[![Live Showcase](https://img.shields.io/badge/Live_Showcase-GitHub_Pages-0EA5E9.svg)](https://absurdity233.github.io/PhysPCB-Agent/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](pyproject.toml)
[![EasyEDA eprj3](https://img.shields.io/badge/JLCEDA_Pro-.eprj3_V3_Verified-0066FF.svg)](docs/目标验收表.md)
[![Self-Proof](https://img.shields.io/badge/SelfTest-10%2F10_Analytical_%2B_Mutation-10B981.svg)](docs/FACTS.md)
[![MCP Server](https://img.shields.io/badge/MCP-9_Tools-0F766E.svg)](src/physpcb/mcp_server.py)

> **面向嘉立创 EDA 专业版（`.eprj3` + `lceda-pro` CLI）的多物理场感知 PCB 自动精修、事务级原地自愈 Agent 与开源硬件物理基准（`PhysPCB-Bench`）**

`#嘉立创EDA AI生态热身赛`

**评委 60 秒验真入口**：
[🌐 在线交互展台（GitHub Pages 实拍卷帘）](https://absurdity233.github.io/PhysPCB-Agent/) · [自动化事实账本 (`docs/FACTS.md`)](docs/FACTS.md) · [三档能力边界 (`docs/COVERAGE.md`)](docs/COVERAGE.md) · [目标验收表](docs/目标验收表.md) · [多模型实测矩阵](evals/MODEL_MATRIX.md) · [Agent 协作地图 (`AGENTS.md`)](AGENTS.md)

---

### 视觉实证：本机 JLCEDA Pro `4.1.128` 实机自愈前后对比

> 窄走廊功率板（3.5A 细线被锁死高速线夹紧）：Agent 首轮强加宽触发碰撞 DRC → **$O(1)$ 毫秒级事务回滚** → 自主反思切换 **Tier 2 底层宽幅并联分流铜带 + 对称 4 孔阵列 + 回流过孔 + 丝印避让** → 驱动本机客户端执行 `rebuildAllCopperRegions()` 重铺铜，官方 `PCB_Drc.checkDetailed` 物理/间距违例 **`1 → 0`**，最大直流压降 **`296.8 mV → 25.45 mV（-91.4%）`**！

| 修复前（JLCEDA Pro `4.1.128` 官方实拍） | 自愈重铺铜后（JLCEDA Pro `4.1.128` 官方实拍） |
| :---: | :---: |
| ![修复前官方实拍：旧覆铜短路黄叉与丝印压焊盘](docs/assets/jlc_before_render.png) | ![自愈后官方实拍：覆铜隔离槽、底层分流铜带、对称4孔阵列与丝印避让](docs/assets/jlc_after_render.png) |

**2D 不规则挖空覆铜连续有限差分（FDM）缩颈电流拥挤云图（纯 Python `scipy.sparse` PDE 求解）**：

![2D 不规则覆铜连续 FDM 电流拥挤云图](docs/assets/pour_fdm_neck.svg)

---

## 与现有同类方案的本质差异

| 类别 | 现有生态常见做法 | PhysPCB-Agent（铜场智修）的突破 |
| :--- | :--- | :--- |
| 从零画板类 | 聚焦 0→1 生成简单小板，但布局与电热/回流隐患多 | **定位为所有画板 Agent 与开源初版板的下游“物理精修终审引擎”**（CLI + MCP + `SKILL.md`） |
| 审查 / Diff 类 | 只读分析、文本比对或只出纸面 `--fix-plan` 清单 | **真正安全修改 `.epcb2` 落盘**（V3 `|\n` 追加事务 + $O(1)$ 字节回滚 + `format validate` 0 ERROR + 本机重铺铜 `checkDetailed` DRC = 0） |
| 物理验证深度 | 依赖单点理想规则或外部昂贵软件 | **5 大纯 Python 确定性引擎**（节点导纳 IR-Drop / 2D 不规则覆铜 FDM / 嘉立创叠层固定中心距差分阻抗 / 45° A* 绕障微布线 / Shapely DFM），并内置 **10/10 解析解与变异自证 (`physpcb selftest`)** 及 **防篡改签核证书 (`signoff-certificate.json`)** |

---

## 核心技术体系（v0.3）

1. **官方 V3 Append-Only 事务回滚引擎（`src/physpcb/tx_engine.py`）**：多 `DOCHEAD` 段解析与 `(type, id, ticket)` 最终一致性折叠；支持**旋转焊盘精确几何变换**与 **5MB/295 器件级复杂 4 层实板**毫秒级增补、$O(1)$ 字节截断回滚与机械约束锁（位移严格 `= 0.00 mm`）。
2. **六大纯 Python 确定性物理、机电与工艺引擎（零商业软件依赖）**：
   - `ir_drop.py`：2D 节点导纳矩阵（$G\cdot V=I$）直流压降、**多层内电层 2D 扩散电阻桥接**与 IPC-2152 温升；
   - `pour_fdm.py`：不规则带挖空覆铜连续 2D 有限差分电热 PDE（分布焊盘边界 + Shapely 2.0 向量化网格加速，精准捕捉缩颈电流拥挤）；
   - `impedance.py`：嘉立创真实板厂叠层库（`JLC04161H-7628/3313/2313`、`JLC06161H-3313` 等）Hammerstad-Jensen 单端 50Ω 与分段局部间距限幅的耦合差分 90/100/120Ω；
   - `mech_3d.py`：**ECAD-MCAD 3D 机械限高包络与外壳 Keepout 干涉体积求解器**（解析 `3D Model Title` 与封装高度库，输出精确干涉体积 `mm³` 与越限器件坐标）；
   - `loop_return.py` + `dfm_geom.py` + `astar_router.py` + `schematic.py`：去耦环路面积、跨分割回流、`STRtree` 空间索引 DFM、**45° 工程风局部 A* 避障微布线**与 `.esch2` 原理图三源负载推导。
3. **可独立验真的可信工程体系 & 9 工具 MCP Server**：
   - `physpcb selftest`：5 项解析解数值精度自校 + 5 类致命物理变异注入自证（10/10 通过，杜绝假绿）；
   - `signoff-certificate.json` + `physpcb verify-cert`：防篡改 SHA-256 证据链 + 3 档工程降额 Profile（`prototype` / `jlcpcb_standard` / `power_strict`）+ 显式人工签核保留项；
   - `physpcb mcp`：**9 个标准 JSON-RPC 2.0 工具**（覆盖项目解析、物理场全检、3D 机械限高干涉、闭环自愈+签核、格式校验、解析解自检、证书验真、模型状态与 CLI 体检）。
4. **Multi-Agent 三阶段显式推理链 + 14 家模型厂商三协议严格联调**：
   - 每轮修复记录结构化 `reasoning_trace`（根因诊断 → 备选策略权衡 → 选定算子与回滚反思）；
   - 覆盖 OpenAI 兼容 / Anthropic / Gemini / Ollama 共 14 家厂商，经三协议 HTTP 报文 + 畸形 JSON 自愈重试 + 零 Key 泄露自动化验证（API Key 仅读环境变量）。

---

## 60 秒快速验真与上手

```bash
# 1. 安装（Python 3.10+）
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 解析解精度 + 5 类致命变异自证（无需任何外部工程或 API Key）
physpcb selftest

# 3. 探测本机嘉立创 EDA CLI 与 14 家厂商状态
physpcb doctor

# 4. 运行全部自动化回归测试（含实机 JLCEDA Pro 重铺铜与 checkDetailed DRC 闭环）
pytest -v

# 5. 运行 5 块独立 .eprj3 基准工程（含嘉立创官方 5MB 4层 295 器件实板）并生成 evals/MODEL_MATRIX.md
physpcb eval --cases cases --runs tmp_out/bench_runs --matrix-out evals/MODEL_MATRIX.md --include-baseline

# 6. 单板自愈（带严格功率档位、实机 CLI 验证与签核证书验真）
physpcb heal cases/case3_narrow_corridor_rollback/project --out tmp_out/demo --net VBUS_PWR --load-a 3.5 --profile power_strict --probe-rollback --verify-cli
physpcb verify-cert tmp_out/demo/signoff-certificate.json --epcb2 tmp_out/demo/healed_project/pcb/PCB1.epcb2
```

## `PhysPCB-Bench` 独立基准测试工程集（`cases/`）

每块基准工程均包含完整 `.eprj3` 目录与 `case_spec.json`，已全部通过官方 `lceda-pro format validate`（`0 ERROR`）：

| 基准案例 | 类型 | 核心验证能力 | 关键验收断言 |
| :--- | :---: | :--- | :--- |
| `cases/case1_power_pour_neck` | 正常 | 功率走线压降 + **2D 异形挖空覆铜缩颈 FDM 云图** + 丝印 DFM | 压降降幅 ≥ 60%、定位缩颈热点（`J > 45 A/mm²`）、DFM 归零、锁区位移 `0.00 mm` |
| `cases/case2_highspeed_impedance_astar` | 正常 | **嘉立创叠层 USB 90Ω 差分阻抗自洽调宽** + **45° A* 绕障重布线** | `SPI_CLK` 绕避 `GND` 过孔碰撞清零、USB 差分阻抗收敛进 `±10%` 且间距 ≥ 5 mil |
| `cases/case3_narrow_corridor_rollback` | 异常 A | **窄走廊碰撞 DRC → $O(1)$ 回滚 → Tier 2 异层并联分流自愈** | 必现 `ROLLED_BACK` 与 `add_parallel_layer_shunt COMMITTED`、压降降幅 ≥ 80% |
| `cases/case4_infeasible_lock` | 异常 B | **物理极限无解硬锁拒止**（20A 走 10mil 1oz 锁死加宽换层） | 返回 `REJECTED_INFEASIBLE`、原工程 SHA-256 0 字节改动、输出 3 套折中方案 |
| `cases/case5_official_4layer_ai_board` | 官方真实 4 层板 | **嘉立创官方 5MB / 295 器件 4 层 AI 实板**（CH32V203 + 2×HT16K33A + Type-C） | 4 层 5V 温升 `+33.8→+19.0°C`、USB 差分 `100.9→92.4Ω`、丝印压焊盘 `13→0`、高密挪件越界 $O(1)$ 回滚、自愈落盘 `format validate 0 ERROR` |

---

#嘉立创EDA AI生态热身赛
