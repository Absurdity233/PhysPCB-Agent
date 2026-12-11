<h1 align="center">⚡ PhysPCB-Agent（铜场智修）<code>v0.7.0</code></h1>

<p align="center"><strong>面向嘉立创 EDA 专业版（<code>.eprj3</code> + <code>lceda-pro</code> CLI）的 2.5D 多物理场 PCB 原地自愈 Agent 与开源物理基准</strong></p>

<p align="center">
  <a href="https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml"><img src="https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://absurdity233.github.io/PhysPCB-Agent/"><img src="https://img.shields.io/badge/Live_Showcase-GitHub_Pages-0EA5E9.svg" alt="Live Showcase" /></a>
  <a href="docs/FACTS.md"><img src="https://img.shields.io/badge/SelfTest-18%2F18_Analytical_%2B_2D_EM_%2B_Mutation-10B981.svg" alt="Self-Proof" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/DeepSeek_Live-5%2F5_PASSED-6366F1.svg" alt="DeepSeek Live" /></a>
  <a href="src/physpcb/mcp_server.py"><img src="https://img.shields.io/badge/MCP-13_Tools-0F766E.svg" alt="MCP Server" /></a>
  <a href="src/physpcb/web_ui.py"><img src="https://img.shields.io/badge/Web_UI-physpcb_ui-2563EB.svg" alt="Local Workbench" /></a>
</p>

<p align="center"><code>#嘉立创EDA AI生态热身赛</code> · 五位一体交付：CLI · 13 工具 MCP · <code>SKILL.md</code> · 中文可视化工作台 (<code>physpcb ui</code>) · 五视图在线展台</p>

<p align="center">
  <a href="AGENTS.md">🗺️ Agent 总地图 (AGENTS.md)</a> ·
  <a href="https://absurdity233.github.io/PhysPCB-Agent/">🌐 在线五视图物理展台</a> ·
  <a href="community/README.md">社区 3 块真实开源板实测</a> ·
  <a href="docs/FACTS.md">自动化事实账本</a> ·
  <a href="docs/COMPETITOR_DIFFERENTIATION.md">生态互补与差异化</a> ·
  <a href="docs/COVERAGE.md">三档能力边界</a> ·
  <a href="evals/MODEL_MATRIX.md">多模型实测矩阵</a> ·
  <a href="docs/目标验收表.md">目标验收表</a>
</p>

---

### 视觉实证 1：第三方真实开源 SL2.1A 四口 USB 2.0 Hub · 本机 JLCEDA Pro `4.1.128` 实拍（全 8 类 DRC `0 ERROR`）

> 直接拉取第三方开源工程 [`xunjra/USB-Hub-2.0`](https://github.com/xunjra/USB-Hub-2.0)（4 口 2.0A `VBUS` 满载），经 `PhysPCB-Agent` 安全加宽 + 底层宽幅并联分流大铜带 + 对称过孔阵列 + 4 处丝印避让 → 驱动本机 JLCEDA Pro `4.1.128` 重铺铜（2 铜皮区域），官方 `PCB_Drc.checkDetailed` **全部 8 大类 DRC 保持 `0 ERROR (passed_all = true)`**，铜箔峰值温升 **`+86.8°C → +14.1°C（-83.8%）`**，压降 **`94.7 → 56.8 mV（-40.1%）`**，5 个物理 USB 接口锁区位移严格 **`0.0000 mm`**！

| 修复前：开源四口 USB Hub 原板（`4.1.128` 实拍，满载温升 `+86.8°C`） | 自愈重铺铜后：底层宽幅并联大铜带 + 对称过孔阵列（`4.1.128` 实拍，`+14.1°C`，8 类 DRC = 0） |
| :---: | :---: |
| ![开源四口 USB Hub 修复前官方实拍](docs/assets/hub_before_render.png) | ![开源四口 USB Hub 自愈重铺铜后官方实拍](docs/assets/hub_after_render.png) |

### 视觉实证 2：窄走廊碰撞回滚自愈 & 2.5D Hybrid Nodal-FDM 覆铜缩颈跨桥闭环

| 窄走廊回滚自愈后（`4.1.128` 实拍，官方 DRC `1 → 0`，压降 `-91.4%`） | 2.5D 覆铜缩颈跨桥自愈后（`bridge_pour_neck`，峰值 `200.5 → 84.2 A/mm² / -58.0%`） |
| :---: | :---: |
| ![窄走廊自愈重铺铜后官方实拍](docs/assets/jlc_after_render.png) | ![2D 不规则覆铜跨桥自愈后云图](docs/assets/pour_fdm_healed.svg) |

> 👆 打开 **[🌐 在线交互展台（GitHub Pages）](https://absurdity233.github.io/PhysPCB-Agent/)** 可直接拖动上述 **3 组高清前后卷帘对比**、体验 **在线 IPC-2152 / 嘉立创叠层速算器**，并逐步回放 **DeepSeek 真实 30 步中文推理链**！

---

## 闭环架构（神经符号物理精修 + $O(1)$ 事务回滚）

```mermaid
flowchart LR
    A[".eprj3 / .epcb2 / .esch2<br/>增量内存折叠 + 机械锁 0.00mm"] --> B["八大确定性物理 & 3D 引擎<br/>IR-Drop · 2.5D 稳/瞬态热 FDM · PEEC PDN<br/>奇偶模串扰 · 微带/带状线 · 3D 干涉 · HV DFM"]
    B --> C["LLM 三阶段规划<br/>根因诊断 → 权衡方案 → 选定算子<br/>(DeepSeek 5/5 实测全通)"]
    C --> D["分级物理修复算子<br/>走廊加宽 · PNS 45° 推挤 · 异层分流<br/>覆铜跨桥 · 45° A* · 阻抗调宽 · 丝印避让"]
    D --> E{"安全门禁<br/>格式校验 · 锁区 0 位移<br/>碰撞 DRC"}
    E -->|违例| F["O(1) 字节截断回滚<br/>返回诊断供 LLM 反思换策"]
    F --> C
    E -->|通过| G["本机 JLCEDA Pro CLI<br/>重铺铜 + checkDetailed DRC 归零<br/>签发防篡改 signoff-certificate.json"]
```

---

## 与生态内同类方案的互补与本质差异（详阅 [`docs/COMPETITOR_DIFFERENTIATION.md`](docs/COMPETITOR_DIFFERENTIATION.md)）

| 类别 | 现有生态常见做法 | PhysPCB-Agent（铜场智修）的突破 |
| :--- | :--- | :--- |
| 0→1 画板类 | 聚焦自然语言生成初版小板，但电热/缩颈/阻抗/回流隐患多 | **定位为所有画板 Agent 与开源初版板的下游“物理精修终审引擎”**（CLI + 13 工具 MCP + `SKILL.md` + `AGENTS.md` + `physpcb ui` 工作台） |
| 只读审查 / Diff 类 | 只读分析、DRC 噪声过滤或只出纸面 `--fix-plan` 清单 | **真正安全修改 `.epcb2` 落盘**（V3 增量折叠事务 + $O(1)$ 字节回滚 + `format validate 0 ERROR` + 本机重铺铜 `checkDetailed` 全 8 类 DRC = 0） |
| 物理验证与可信度 | 单点经验公式或依赖外部商业软件 | **九大纯 Python 确定性物理与电磁内核**（节点导纳 / 2.5D 跨桥与瞬态热 FDM / **第一性原理 2D 截面静电场拉普拉斯 FVM** / PEEC 频域 PDN 双曲线优化 / 奇偶模串扰与趋肤 / 16 套嘉立创叠层微带+带状线+CPWG+蚀刻公差 / KiCad PNS 45° 局部推挤 / 3D 干涉 / IPC-2221B 高压 DFM），内置 **`18/18` 自证**及**防篡改签核证书** |

---

## 核心技术体系（v0.7）

1. **官方 V3 Append-Only 增量内存折叠事务引擎（`src/physpcb/tx_engine.py`）**：多 `DOCHEAD` 段解析与 `(type, id, ticket)` 最终一致性折叠；**支持 V3 追加记录原地增量折叠与 $O(1)$ 内存+磁盘同步回滚**（5MB/295 器件 4 层实板免重复解析提速 4×+），旋转焊盘精确几何变换，机械锁位移严格 `= 0.00 mm`。
2. **九大纯 Python 确定性物理、电磁、热与工艺内核（借鉴 MIT FastHenry2 / openEMS / ElmerFEM / KiCad PNS，零商业软件依赖）**：
   - `ir_drop.py`：2D 节点导纳矩阵（$G\cdot V=I$）直流压降、**多层内电层 2D 扩散电阻桥接**、IPC-2152 温升，配合 `add_via_array` **顶/底层短线真电气并联分流**；
   - `pour_fdm.py`：**2.5D Hybrid Nodal-FDM 不规则挖空覆铜电热 PDE**（峰值电流密度 `200.5 → 84.2 A/mm²`）+ **Crank-Nicolson 隐式 2D 瞬态脉冲热 PDE**（模拟电机堵转/浪涌瞬态温升曲线与热时间常数 $\tau$，已直出离线报告 SVG）；
   - `field_2d_em.py` + `impedance.py`：**第一性原理 2D 截面变介电常数静电场拉普拉斯 FVM 求解器**（非均匀加密网格直解 $\nabla\cdot(\varepsilon\nabla\phi)=0$，无经验系数交叉验证微带 `+0.59%`、带状线 `+1.80%`、CPWG `-1.60%` 与奇偶模差分 `+1.95%`）+ **16 套嘉立创真实叠层库** + **精确椭圆积分 CPWG** + **板厂 `±0.02mm` 蚀刻公差灵敏度预算（`dZ/dW`）**；
   - `pdn_peec.py`：**FastHenry2 风格 PEEC 矩形导体部分自感（Grover 精确闭式）+ 过孔柱电感 + 10 kHz–500 MHz 多电容 RLC 频域 PDN 反谐振扫频** + **优化前后双曲线 Bode 对比图（量化压低峰值 dB）**；
   - `crosstalk_si.py`：**openEMS/Wadell 奇偶模耦合传输线串扰（NEXT/FEXT）+ 100 MHz 铜趋肤深度 + 1 GHz FR-4 导体/介质插损**；
   - `operators.py` (`op_push_shove_corridor`) + `astar_router.py`：**KiCad PNS 风格局部 45° 推挤避让算子**（严格保留起止端点不断网，既支持单层推开未锁定邻线加宽功率线，也支持串扰/高压分离至 ≥ 3H）+ **45° 局部 A* 微布线**；
   - `mech_3d.py` + `loop_return.py` + `dfm_geom.py` + `schematic.py`：**ECAD-MCAD 3D 机械限高干涉体积（`mm³`）**、**IPC-2221B 高压域安全间距（24V/48V/220V）**、4/6 层邻近参考地感知、4 角度去耦电容试摆与 `.esch2` 三源负载推导。
3. **可独立验真的可信工程体系 & 13 工具 MCP Server**：
   - `physpcb selftest`：**10 项解析解 + 第一性原理 2D 静电场交叉验证 + 8 类致命物理变异注入自证 = `18/18` 全通**；
   - `signoff-certificate.json` + `physpcb verify-cert`：防篡改 SHA-256 证据链 + 3 档工程降额 Profile + 显式人工签核保留项；
   - `physpcb mcp`：**13 个标准 JSON-RPC 2.0 工具**（含 `solve_2d_field_impedance`、`analyze_etch_tolerance`、`analyze_pdn_impedance`、`analyze_crosstalk_si`）；`physpcb ui` 与离线 `phys-report.html` 已全面透出 2D 场解、蚀刻公差、PDN 双曲线 Bode、串扰与瞬态热曲线。
4. **Multi-Agent 三阶段显式推理链 + 真实云端 DeepSeek 5/5 实测全通**：
   - 每轮修复记录结构化 `reasoning_trace`（根因诊断 → 备选策略权衡 → 选定算子与回滚反思）；
   - **真实云端 `DeepSeek (deepseek-chat)` 已实测 5 案基准 `5 / 5` 全通**（30 步真实中文三阶段推理链，在 `case1` 上自主将压降降至 `19.4 mV / -93.5%` 优于确定性基线，在 5MB 四层实板上 8 轮归零 USB 阻抗与丝印缺陷，脱敏证据见 [`evals/traces/deepseek_deepseek-chat_traces.json`](evals/traces/deepseek_deepseek-chat_traces.json) 与 [`evals/MODEL_MATRIX.md`](evals/MODEL_MATRIX.md)）；同时支持 OpenAI / Anthropic / Gemini / Qwen / Ollama 等 14 家厂商三协议适配（API Key 仅读环境变量，零落盘泄露）。

---

## 60 秒快速验真与上手

```bash
# 1. 安装（Python 3.10+）
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 解析解 + 2D 静电场交叉验证 + 8 类变异自证（18/18，无需外部工程或 API Key）
physpcb selftest

# 3. 零依赖本地中文可视化工作台（开箱即用，Windows 也可双击 根目录 启动_PhysPCB工作台.bat）
physpcb ui --port 8765

# 4. 探测本机嘉立创 EDA CLI 与 14 家厂商状态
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

## 社区 3 块真实第三方开源硬件板卡试修实测（[`community/README.md`](community/README.md)）

除内置 5 案基准外，我们直接从 GitHub 上游公开仓拉取了 **3 块完全陌生、涵盖 MCU 开发板 / 多口 USB Hub / 机器人双路大电流电源板的真实开源 `.eprj3` 工程**执行原地试修，全部通过本机 `lceda-pro format validate 0 ERROR` 与防篡改签核证书验真（支持 `python scripts/run_community_trials.py` 一键复现）：

| 真实开源社区板卡 | 上游出处 | 核心自愈实测改善 | 3D 机械限高扫描 & 证据包 |
| :--- | :--- | :--- | :--- |
| **立创·地奇星 RA6E2 MCU 开发板**（2.18 MB） | [easyeda/easyeda-viewer](https://github.com/easyeda/easyeda-viewer/tree/main/samples/RA6E2-eprj3) (`Apache-2.0`) | 丝印压焊盘 **`20 → 0`**、跨分割 **`1 → 0`**、`P814_USB_DP/P815_USB_DM` 精准配对 `92.3Ω` 零误改、高密挪件越界 $O(1)$ 回滚 | 5.0 mm 壳检出 `H2/H3` 干涉 `80.0 mm³` · [证书](community/board1_ra6e2_mcu_devboard/signoff-certificate.json) |
| **开源 SL2.1A 四口 USB 2.0 Hub 扩展坞**（1.01 MB） | [xunjra/USB-Hub-2.0](https://github.com/xunjra/USB-Hub-2.0) | 4 口 2A `VBUS` 温升 **`+86.8 → +14.1°C（-83.8%）`**、压降 **`94.7 → 58.7 mV（-38.0%）`**、丝印 **`4 → 0`**、捕获全 5 对 USB 差分线 | 7.0 mm 铝壳检出 4 口 USB-A 干涉 `789.3 mm³` · [证书](community/board2_usb_hub_4port/signoff-certificate.json) |
| **EdgeMind 机器人双路 MP2236 电源板**（1.01 MB） | [Tinsiag/EdgeMind-Robot](https://github.com/Tinsiag/EdgeMind-Robot/tree/main/pcb/power) | 双路 4A `VCCIN` 多段干路压降 **`235.0 → 88.2 mV（-62.5%）`**、温升 **`+50.4 → +25.0°C（-50.4%）`**、中文位号 `左电机/右电机` 锁区 `0.00 mm` | 5.5 mm 舱盖检出 `SW2` 等干涉 `179.6 mm³` · [证书](community/board3_edgemind_robot_power/signoff-certificate.json) |

---

#嘉立创EDA AI生态热身赛
