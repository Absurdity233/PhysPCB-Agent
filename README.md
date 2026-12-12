<h1 align="center">⚡ PhysPCB-Agent（铜场智修）<code>v1.2.0</code></h1>

<p align="center"><strong>AI 时代 PCB 物理场微创手术台：面向嘉立创 EDA 专业版（<code>.eprj3</code> + <code>lceda-pro</code> CLI）的多物理场原地自愈与官方 DRC 复验 Agent</strong></p>

<p align="center">
  <a href="https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml"><img src="https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://absurdity233.github.io/PhysPCB-Agent/"><img src="https://img.shields.io/badge/Live_Showcase-GitHub_Pages-0EA5E9.svg" alt="Live Showcase" /></a>
  <a href="docs/FACTS.md"><img src="https://img.shields.io/badge/SelfTest-20%2F20_Analytical_%2B_2D_EM_%2B_Mutation-10B981.svg" alt="Self-Proof" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/OpenAI_GPT6_Live-5%2F5_PASSED-10A37F.svg" alt="OpenAI GPT-6 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Claude_Live-5%2F5_PASSED-D97706.svg" alt="Claude Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Gemini_3.8_Live-5%2F5_PASSED-4285F4.svg" alt="Gemini 3.8 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Grok_4.7_Live-5%2F5_PASSED-111827.svg" alt="Grok 4.7 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/DeepSeek_Live-5%2F5_PASSED-6366F1.svg" alt="DeepSeek Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Qwen_Live-5%2F5_PASSED-F59E0B.svg" alt="Qwen Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/GLM--4.7_Live-5%2F5_PASSED-10B981.svg" alt="GLM-4.7 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Kimi_K3_Live-5%2F5_PASSED-0EA5E9.svg" alt="Kimi K3 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/MiniMax_M4_Live-5%2F5_PASSED-EC4899.svg" alt="MiniMax M4 Live" /></a>
  <a href="evals/MODEL_MATRIX.md"><img src="https://img.shields.io/badge/Doubao_2.1_Live-5%2F5_PASSED-8B5CF6.svg" alt="Doubao 2.1 Live" /></a>
  <a href="src/physpcb/mcp_server.py"><img src="https://img.shields.io/badge/MCP-13_Tools-0F766E.svg" alt="MCP Server" /></a>
  <a href="src/physpcb/web_ui.py"><img src="https://img.shields.io/badge/Web_UI-physpcb_ui-2563EB.svg" alt="Local Workbench" /></a>
</p>

<p align="center"><code>#嘉立创EDA AI生态热身赛</code> · 五位一体交付：CLI (含 <code>install-skill</code>) · 13 工具 MCP · <code>SKILL.md</code> · 中文工作台 (一键下载 ZIP / 唤起 EDA) · 六视图在线展台</p>

<p align="center">
  <a href="AGENTS.md">🗺️ Agent 总地图 (AGENTS.md)</a> ·
  <a href="https://absurdity233.github.io/PhysPCB-Agent/">🌐 在线六视图物理展台</a> ·
  <a href="community/README.md">社区 3 块真实开源板实测</a> ·
  <a href="docs/FACTS.md">自动化事实账本</a> ·
  <a href="docs/COMPETITOR_DIFFERENTIATION.md">生态互补与差异化</a> ·
  <a href="docs/COVERAGE.md">三档能力边界</a> ·
  <a href="evals/MODEL_MATRIX.md">多模型实测矩阵</a> ·
  <a href="docs/目标验收表.md">目标验收表</a>
</p>

---

### 两块社区开源板的改版渲染

以下是 USB Hub 与 EdgeMind 电源板的归档渲染。历史压降及温升为模型结果，完整的官方 DRC 状态须由本次交付 PCB 的复验记录确认。详见[事实账本](docs/FACTS.md)和[社区工程记录](community/README.md)。

| USB Hub 改版渲染 | EdgeMind 电源板改版渲染 |
| :---: | :---: |
| ![USB Hub](docs/assets/hub_after_render.png) | ![EdgeMind 电源板](docs/assets/robot_after_render.png) |

### 视觉实证 2：洋葱皮微创差异最小扰动证明 & 2.5D Hybrid Nodal-FDM 覆铜缩颈跨桥闭环

| 洋葱皮微创差异图（开源机器人电源板 `93.6%` 原铜未动 · 精准定位加宽与过孔手术区） | 2.5D 覆铜缩颈跨桥后的电流密度（见[本次模型结果](docs/FACTS.md)，仍超限） |
| :---: | :---: |
| ![洋葱皮微创差异图](docs/assets/onion_diff_robot.svg) | ![2D 不规则覆铜跨桥自愈后云图](docs/assets/pour_fdm_healed.svg) |

> [在线六视图物理展台](https://absurdity233.github.io/PhysPCB-Agent/)展示真实开源板改版、覆铜跨桥、差异放大与假设追加电容的 PDN 预测。实际 PCB 改版后的阻抗频扫和未通过项见[四层板复验报告](docs/optimization-case5.html)。

---

## 闭环架构（神经符号物理精修 + $O(1)$ 事务回滚）

```mermaid
flowchart LR
    A[".eprj3 / .epcb2 / .esch2<br/>增量内存折叠 + 机械锁 0.00mm"] --> B["九大确定性物理 & 3D 引擎<br/>IR-Drop · 2.5D 稳/瞬态热 FDM · 2D 静电场<br/>PEEC PDN · 奇偶模串扰 · 3D 回流孤岛 · 干涉 · HV DFM"]
    B --> C["LLM 三阶段规划<br/>根因诊断 → 权衡方案 → 选定算子<br/>(海内外十大云端模型 50/50 全通)"]
    C --> D["分级物理修复算子<br/>走廊加宽 · PNS 45° 推挤 · 异层分流<br/>覆铜跨桥 · 45° A* · 阻抗调宽 · 丝印避让"]
    D --> E{"安全门禁<br/>格式校验 · 锁区 0 位移<br/>碰撞 DRC"}
    E -->|违例| F["O(1) 字节截断回滚<br/>返回诊断供 LLM 反思换策"]
    F --> C
    E -->|通过| G["本机 JLCEDA Pro CLI<br/>重铺铜并保存<br/>重开核对 PCB UUID、DRC 与文件哈希"]
```

---

## 与生态内同类方案的互补与本质差异（详阅 [`docs/COMPETITOR_DIFFERENTIATION.md`](docs/COMPETITOR_DIFFERENTIATION.md)）

| 类别 | 现有生态常见做法 | PhysPCB-Agent（铜场智修）的突破 |
| :--- | :--- | :--- |
| 0→1 画板类 | 聚焦自然语言生成初版小板，但电热/缩颈/阻抗/回流隐患多 | **定位为所有画板 Agent 与开源初版板的下游“物理精修终审引擎”**（CLI + 13 工具 MCP + `SKILL.md` + `AGENTS.md` + `physpcb ui` 工作台） |
| 只读审查 / Diff 类 | 只读分析、DRC 噪声过滤或只出纸面 `--fix-plan` 清单 | **真正安全修改 `.epcb2` 落盘**（V3 增量折叠事务 + $O(1)$ 字节回滚 + `format validate 0 ERROR` + 本机重铺铜并重开复验 `checkDetailed`） |
| 物理验证与可信度 | 单点经验公式或依赖外部商业软件 | **九大纯 Python 确定性物理与电磁内核**（节点导纳 / 2.5D 跨桥与瞬态热 FDM / **第一性原理 2D 截面静电场拉普拉斯 FVM** / PEEC 频域 PDN 双曲线优化 / 奇偶模串扰与趋肤 / 16 套嘉立创叠层微带+带状线+CPWG+蚀刻公差 / 3D 过孔缝合地孤岛与测地回流 / KiCad PNS 45° 局部推挤 / 3D 干涉与 IPC-2221B 高压 DFM），内置 **`20/20` 自证**及**防篡改签核证书** |

---

## v1.2.0 可信求解与鲁棒优化

- 采用同网同层铜宽包络消除共线走线的重复电导。重复、反向、部分重合以及完全被宽线包住的窄线按实际覆盖处理。部分相交的非共线走线仍采用接触图近似。
- 每条走线和各段孔壁独立检查稳态温升及 IPC 载流风险。可在 `power_spec.element_limits` 下按 `TRACK`、`VIA` 或 ID 指定上限，例如 `{"VIA":{"max_current_a":1.2,"max_current_density_a_mm2":80},"TRACK":{"max_temp_rise_c":25}}`。这些示例值需要按实际制造条件选择。同名上限按具体 ID 优先，工程温升总限值始终生效。
- `power_spec.source_return` 和 `loads[].return_pad` 明确回流焊盘。缺省只接受可唯一确定且连通的同器件回流，地脚断开时拒绝替代。自适应扫频同时检查峰值、峰频、峰值附近网格间距（均为相对变化或间距 ≤ 0.01%）、全带最大相对间距（≤ 0.6%）和中点误差（≤ 0.1%）。
- `optimization.max_rounds` 默认 3 轮。优先利用上一轮实测过载位置、压降和温升细化参数。等价几何跳过重复求解，标称可解的蚀刻断路可进入试修。每个获选候选都须通过独立重算。
- `physpcb optimize ... --strict` 在离线交付检查未通过时退出 1。查看 `delivery.checks` 与 `delivery.failed` 可区分电热、元件、DFM、阻抗、拓扑和必需的 PDN 证据。未要求且缺少基线的 PDN 检查为 `null`，官方 DRC 独立标记为未请求。
- 基准对已知残留违规设置上限，允许修复到零。旧的模型记录保留在注册表，只有源码、案例、规则及官方复验模式指纹匹配的记录进入同一结果矩阵。

## 自主物理优化

直接查看[窄走廊候选对比](docs/optimization-case3.html)和[真实四层板复验报告](docs/optimization-case5.html)。在已安装本项目的环境内运行以下命令，每次使用新的输出目录。

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --out tmp_out/search_case3
physpcb optimize cases/case5_official_4layer_ai_board/project --config docs/physpcb.case5.json --out tmp_out/search_case5
```

工作台可直接启动离线优化，MCP 使用 `heal_pcb` 的 `optimize=true`、`project_path`、`output_dir`、`config_path`。优化器创建 `original/`、`candidates/`、`best/` 三组独立沙盒，保留原工程和选中工程的文件哈希。打开 `optimization.html` 对比方案，`optimization.json` 提供原始数据。已有输出目录会受到保护。

1. 对最大负载压降求解伴随方程，按线宽对压降的导数排序。导数固定温度、网格和拓扑。已并入二维覆铜的走线不单独计算线宽梯度。候选必须独立求解电热反馈。
2. 并行试算单段或多段加宽、过孔阵列、异层分流、局部推挤、去耦移位等可执行方案。增量模型复用未变铜几何及接触关系，按电源网缓存求解结果。原板和最终快照均保留，选中工程重新解析并独立完整求解。
3. 拦截锁区变动、拓扑损坏、新增违规和不可验证解。按最差工况压降、温升、DFM 数量、改动记录数和有证据的 PDN 峰值形成 Pareto 前沿。优先选择全部工况电热达标、DFM 更少、归一化电热峰值更低的方案。搜索只覆盖预算内生成的候选。
4. 重新解析原板与保存后的 PCB，在 0.1 至 100 MHz 从 301 点开始自适应扫频。估算走线与孔壁 RL、去耦 ESR/ESL 和相邻平面电容，连通铜面按等势处理，未包含互感和频变损耗。四层板示例显式指定 F1.2 的参考地 J1.B1A12。目标阻抗按 5% 电压纹波、半负载电流阶跃计算。

在工程 JSON 中可选配 `optimization`。默认最多 8 个候选、3 个工作线程。默认工况覆盖标称、负载电流和外加热功率增加 10% 且铜厚减小 10% 和线宽减小 0.5 mil、线宽增加 0.5 mil。这些是假设值，具体工程应采用实际制造公差和负载。指定 `corners` 会替换默认附加工况，标称工况总是保留。详见[四层板配置](docs/physpcb.case5.json)。

| 结果 | 含义 |
| --- | --- |
| `IMPROVED` | 选中了优于原板的方案，仍需检查剩余 DFM、阻抗和 PDN 目标 |
| `UNCHANGED` | 保留原板，未找到更优且符合约束的候选 |
| `UNVERIFIED` | 必需的工况或 PDN 证据不足，CLI 退出码为 1 |

优化流程未请求官方 DRC。原板具有可验证的 PDN 时，峰值变差或丢失依据会淘汰候选。`require_pdn=true` 还要求原板具备 PDN 证据。查看 `pdn.meets_target` 确认是否达到阻抗目标，`all_corners_within_limits` 仅描述电源压降、温升和已配置的覆铜检查。

## v1.0.0 可信多物理场求解

含覆铜、静态铜区或指定热源的电源网络自动进入电热耦合求解。走线按一维支路建模，覆铜按层划分二维有限体积。与覆铜重叠的同层直线段并入铜面，避免同一块铜重复导电。孔壁按相邻铜层中心距逐段加入同一矩阵。孔环和焊盘按实际相交面积分配电流，铜颈、挖空边界和小焊盘局部加密。原生覆铜支持带符号圆弧、热焊盘连接和多重挖空。

| 检查 | 默认验收条件 |
| --- | --- |
| 网格 | 至少两级不同数量的网格，步长逐次减半。最大压降变化 ≤ 2%，峰值温升变化 ≤ 3%，默认最多 3 级、每级合计 60,000 个铜面单元 |
| 电热反馈 | 按温度更新铜电阻，再由焦耳热和负载耗散更新温度。最大温度变化 < 0.1 °C，最多 40 次 |
| 守恒 | 最大节点电流残差与总供电电流之比 ≤ 10⁻⁶，输入电功与焦耳热相对偏差 ≤ 0.5%，热平衡相对偏差 ≤ 1% |

端点缺铜、铜岛断开、超出预算或守恒失败时，结果标为未验证并阻止放行。CLI、MCP、工作台、评测 Trace 和证书使用 `solver_diagnostics`。纯走线与覆铜共用同一电热迭代，走线按 45° 扩散、孔壁按柱面扩散近似。外加热为零时同样求解稳态温升。IPC 等效温升独立用于载流筛查。

**模型范围**　默认环境 25 °C，铜热导率 385 W/(m·K)，基材按 0.30 W/(m·K) 接入集总板温节点，双面各按 14 W/(m²·K) 对流。缺少有效板框时固定供电端温度。稳态温升是给定边界下的估计，未包含完整三维封装、机箱气流或实测校准。独立 2.5D FDM 继续用于覆铜电流拥挤和瞬态分析。

**复现验证**　安装 `pip install -e ".[dev]"` 后运行 `python scripts/validate_multiphysics.py`。在 20 °C、3 A 等温条件下，用独立 scikit-fem 三角网格复算矩形和缩颈铜片，用方阻公式和环形截面积分别校核矩形铜片与四层孔壁。详见[逐级网格和误差数据](docs/multiphysics-validation.json)及[事实账本](docs/FACTS.md)。该对照覆盖直流压降，未验证实板绝对温度。

## 铜几何与拓扑保护

每轮修复前后，系统按层建立实际铜箔接触图。走线、焊盘、孔环、静态铜区和已铺铜区共用同一套几何。A* 经过原有分支接点，在两个采样点之间检查整段路径。事务会拦截原有连接丢失、新增异网接触和新增的未验证铜几何。请求官方保存复验时，系统还会用保存后的文件重新建图，比对修复候选与原板。

HTML 报告的「原板与交付板的拓扑差异」展示接点数、连通分量、已消除的异网接触、回滚原因与验证范围。证书和 JSON 结果使用 `topology` 字段。保留原有拓扑表示已建模的原始连接仍可达，原板已有断路可能继续存在。未铺铜轮廓、无法准确解码的弧形铜区和跨层范围不明的过孔列为未验证。

过孔电阻按铜层中心距分段累计。缺少物理层距时使用插值或按板厚均分，并标记 `layer_depths_estimated`。覆铜电热模型在选定层上划分网格，通过走线与孔壁的电热支路连接其他层。无法解析的网格接触保留为未验证。

运行 `pytest -q tests/test_topology_protection.py tests/test_copper_dfm_return.py tests/test_multilayer_conduction.py tests/test_tx_model_parity.py` 可复现拓扑、物理层与事务一致性回归。

## 核心技术体系（v1.2）

1. **官方 V3 Append-Only 增量内存折叠事务引擎（`src/physpcb/tx_engine.py`）**：多 `DOCHEAD` 段解析与 `(type, id, ticket)` 最终一致性折叠，支持静态铜填充区 `FILL` 解析避障、全钻孔 `Hole vs Hole` 与铺铜 SMD 焊盘呼吸走廊防封堵门禁；支持原地增量折叠与 $O(1)$ 内存+磁盘同步回滚，机械锁位移严格 `= 0.0000 mm`。
2. **九大纯 Python 确定性物理、电磁、热与微创工艺内核（零商业软件依赖）**：
   - `ir_drop.py`、`multiphysics.py` 和 `fvm_mesh.py` 共同求解走线、分段孔壁和多层铜面的电流分布与稳态温升。
   - `pour_fdm.py` 提供 2.5D Hybrid Nodal-FDM 覆铜跨桥及 Crank-Nicolson 2D 瞬态热求解。只有确认端点联通后才报告数值，任一覆铜电热指标超限都会阻止放行。
   - `field_2d_em.py` + `impedance.py`：第一性原理 2D 截面变介电常数拉普拉斯静电场 FVM 求解器（交叉验证微带 `+0.59%`、带状线 `+1.80%`、CPWG `-1.60%`、奇偶模差分 `+1.95%`）+ 16 套嘉立创标准叠层 + 椭圆积分 CPWG + `±0.02mm` 蚀刻公差灵敏度；
   - `pdn_peec.py` 和 `crosstalk_si.py` 提供频域 PDN 预测、奇偶模平行串扰及趋肤损耗估算，`pdn_revision.py` 用于保存后的 PCB 复验。
   - `loop_return.py` + `diff_visual.py`：**3D 过孔缝合地平面悬空孤岛识别（`GND_FLOATING_ISLAND`）+ 8 邻域 C 形割槽测地回流绕行路径与电感估算** + **改版前后洋葱皮微创差异图 & 热点高倍局部显微放大（定量证明原铜未动占比）**；
   - `operators.py` (`op_push_shove_corridor`) + `astar_router.py` + `mech_3d.py` + `dfm_geom.py`：KiCad PNS 风格 45° 局部推挤避让、45° A* 微布线、3D 机械限高干涉体积（`mm³`）与 IPC-2221B 高压域间距。
3. **可独立验真的可信工程体系、13 工具 MCP 与一键宿主接入**：
   - `physpcb selftest`：**11 项解析/2D场解/3D回流校验 + 9 类致命变异与洋葱皮最小扰动自证 = `20/20` 全通**；
   - `physpcb install-skill --target claude|codex|antigravity|cursor`：一键挂载为任何画板 Agent 下游的物理精修终审技能；
   - `physpcb mcp`（13 工具）+ `physpcb ui`（中文工作台支持 2D 场解、PDN/串扰体检、**一键下载完整交付 ZIP** 与**一键在嘉立创 EDA 中打开**）。
4. **Multi-Agent 三阶段显式推理链及十家云模型的历史评测（50/50，按当时的判据）**
   - 每轮修复记录结构化 `reasoning_trace`（根因诊断 → 备选策略权衡 → 选定算子与回滚反思），内置 `HTTP 429/5xx` 退避重试、推理模型非思考/`reasoning_effort`/温度自适应与长十六进制走线 ID 唯一模糊纠偏；
   - **海外四大旗舰实测全通（覆盖 OpenAI / Anthropic 原生 / Gemini 原生三大底层协议）**：
     - **`OpenAI (gpt-6.2-sol)` `5 / 5` 全通**：**18 / 18 步零降级（创全榜最少总步数纪录）**，`case1` 仅 5 轮 0 回滚 `HEALED`（覆铜 `75.3 A/mm²`），`case2`/`case5` 均 3 轮 0 回滚，`case3` `HEALED`；
     - **`Anthropic (claude-sonnet-5-5)`（原生 `/v1/messages` 协议）`5 / 5` 全通**：**20 / 20 步零降级**，`case1` 0 回滚压降 `43.1 mV` + 覆铜 `75.3 A/mm²`，`case3` `HEALED`（`35.5 mV`），5MB 四层板仅 3 轮 0 回滚；
     - **`Google Gemini (gemini-3.8-flash)`（原生 `:generateContent` 协议）`5 / 5` 全通**：19 步真实推理链（`case1`–`case4` 零降级全 `HEALED`/拒止，5MB 四层板压降 **`19.0 → 6.7 mV (-64.7%)`** 创云端模型四层板压降最优）；
     - **`xAI Grok (grok-4.7)` `5 / 5` 全通**：**22 / 22 步零降级**，`case1` 压降 `37.7 mV` + 覆铜 `65.9 A/mm²`，`case2`/`case5` 均 3 轮 0 回滚，`case3` `HEALED`；
   - **国产六大头部实测全通**：
     - **`DeepSeek (deepseek-chat)` `5 / 5`**（30 步，`case1` 压降 **`19.4 mV / -93.5%`** 创全场压降最优）；
     - **`Alibaba Qwen (qwen-plus)` `5 / 5`**（**32 步 0 降级**，`case1` 压降 `20.1 mV` + 覆铜 `62.2 A/mm²` 双优，`case3` **`33.5 mV`** 创全场最优）；
     - **`Zhipu GLM (glm-4.7)` `5 / 5`**（**23 步 0 降级**，`case1` 2D 覆铜拥挤 **`50.7 A/mm² / -74.7%`** 创全场最优）；
     - **`Moonshot Kimi (kimi-k3)` `5 / 5`**（**21 步 0 降级**，`case1` 覆铜 `57.5 A/mm²`，5MB 四层板 3 轮 0 回滚）；
     - **`MiniMax (MiniMax-M4-Highspeed)` `5 / 5`**（**23 步 0 降级**，`case1`/`case2`/`case5` 全 0 回滚）；
     - **`Volcengine Doubao (doubao-seed-2-1-pro-260628)` `5 / 5`**（**24 步 0 降级**，`case1` 覆铜 `61.9 A/mm²`，`case2` 3 轮 0 回滚）；
   - 十家完整 **232 步**脱敏轨迹均存档于 [`evals/traces/`](evals/traces/) 与 [`evals/MODEL_MATRIX.md`](evals/MODEL_MATRIX.md)，同时支持 Baidu ERNIE / Mistral / Spark / Ollama 等 14 家厂商及任意自定义中转站（`PHYSPCB_LLM_BASE`），API Key 仅读环境变量、零落盘泄露。

---

## 60 秒快速验真与上手

```bash
# 1. 安装（Python 3.10+）
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# 2. 解析解 + 2D 静电场 + 3D 回流 + 9 类变异自证（20/20，无需外部工程或 API Key）
physpcb selftest

# 3. 一键挂载到 Claude Code / Codex / Antigravity / Cursor，或启动中文可视化工作台（支持下载完整 ZIP）
physpcb install-skill --target claude
physpcb ui --port 8765

# 4. 探测本机嘉立创 EDA CLI 与 14 家厂商状态
physpcb doctor

# 5. 运行全部自动化回归测试（含实机 JLCEDA Pro 重铺铜与 checkDetailed DRC 闭环）
pytest -v

# 5. 运行 5 块独立 .eprj3 离线基准工程
physpcb eval --cases cases --runs tmp_out/bench_runs --matrix-out tmp_out/bench_matrix.md --baseline-only --strict

# 6. 使用工程配置自愈并核验交付文件
physpcb heal cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --out tmp_out/demo --probe-rollback
physpcb verify-cert tmp_out/demo/signoff-certificate.json --epcb2 tmp_out/demo/healed_project/pcb/PCB1.epcb2
```

### 共享工程配置

CLI、MCP 和工作台默认读取工程目录内的 `physpcb.json`。也可通过 CLI 的 `--config`、MCP 的 `config_path` 或工作台的「工程配置文件」指定同一份 JSON。指定配置后，板号、端点、电流、锁区和阈值以文件为准。

[窄走廊配置示例](docs/physpcb.case3.json)使用顶层铜坐标，坐标单位为 mil。实际工程可用 `physpcb inspect <工程路径> --net <电源网名>` 查找 PCB UUID 和焊盘。供电端可填 `source_pad_id` 或 `source_designator` 与 `source_pin`，各负载可填 `pad_id` 或 `designator` 与 `pin`，并分别提供 `current_a`。端点缺失或存在多个候选时，分析会提示确认。HTML 报告在板图上标出已解析的端点。需要本机嘉立创 EDA 复验时，在 `heal` 命令上加 `--verify-cli`。

## `PhysPCB-Bench` 独立基准测试工程集（`cases/`）

CI 使用 `physpcb eval --baseline-only --strict --matrix-out tmp_out/ci_matrix.md --runs tmp_out/ci_runs`。空案例目录或任一案例未达到验收约定时退出码为 1。指定 `--verify-cli` 时，最终 PCB 的官方 DRC 复验也必须通过。评测矩阵和 JSON 记录分别列出修复达标、官方 DRC 与磁盘文件哈希核验结果。

每块基准工程均包含完整 `.eprj3` 目录与 `case_spec.json`，已全部通过官方 `lceda-pro format validate`（`0 ERROR`）：

| 基准案例 | 类型 | 核心验证能力 | 关键验收断言 |
| :--- | :---: | :--- | :--- |
| `cases/case1_power_pour_neck` | 部分修复 | 功率走线压降 + **2D 异形挖空覆铜缩颈 FDM 云图** + 丝印 DFM | 压降降幅 ≥ 60%、覆铜峰值电流密度降幅 ≥ 40%、DFM 归零、锁区位移 `0.00 mm`。覆铜电流密度与温升仍超限，板级状态为 `PARTIAL` |
| `cases/case2_highspeed_impedance_astar` | 正常 | **嘉立创叠层 USB 90Ω 差分阻抗自洽调宽** + **45° A* 绕障重布线** | `SPI_CLK` 绕避 `GND` 过孔碰撞清零、USB 差分阻抗收敛进 `±10%` 且间距 ≥ 5 mil |
| `cases/case3_narrow_corridor_rollback` | 异常 A | **窄走廊碰撞 DRC → $O(1)$ 回滚 → Tier 2 异层并联分流自愈** | 必现 `ROLLED_BACK` 与 `add_parallel_layer_shunt COMMITTED`、压降降幅 ≥ 80% |
| `cases/case4_infeasible_lock` | 异常 B | **物理极限无解硬锁拒止**（20A 走 10mil 1oz 锁死加宽换层） | 返回 `REJECTED_INFEASIBLE`、原工程 SHA-256 0 字节改动、输出 3 套折中方案 |
| `cases/case5_official_4layer_ai_board` | 官方真实 4 层板 | **嘉立创官方 5MB / 295 器件 4 层 AI 实板**（CH32V203 + 2×HT16K33A + Type-C） | 5V 由 F1.2 向 U2.28、U3.28、U4.1 分别供电 1、1、0.5 A。修复前后均需通过弧形覆铜网格收敛和守恒验证。部分层距由插值估计，剩余 DFM 违规使板级结论为 `PARTIAL` |

## 社区 3 块开源工程的历史试修记录（[`community/README.md`](community/README.md)）

除内置 5 案基准外，我们直接从 GitHub 上游公开仓拉取了 **3 块完全陌生、涵盖 MCU 开发板 / 多口 USB Hub / 机器人双路大电流电源板的真实开源 `.eprj3` 工程**执行原地试修，全部通过本机 `lceda-pro format validate 0 ERROR` 与防篡改签核证书验真（支持 `python scripts/run_community_trials.py` 一键复现）：

| 真实开源社区板卡 | 上游出处 | 历史分析结果 | 3D 机械限高扫描 & 证据包 |
| :--- | :--- | :--- | :--- |
| **立创·地奇星 RA6E2 MCU 开发板**（2.18 MB） | [easyeda/easyeda-viewer](https://github.com/easyeda/easyeda-viewer/tree/main/samples/RA6E2-eprj3) (`Apache-2.0`) | 丝印压焊盘 **`20 → 0`**、跨分割 **`1 → 0`**、`P814_USB_DP/P815_USB_DM` 精准配对 `92.3Ω` 零误改、高密挪件越界 $O(1)$ 回滚 | 5.0 mm 壳检出 `H2/H3` 干涉 `80.0 mm³` · [证书](community/board1_ra6e2_mcu_devboard/signoff-certificate.json) |
| **开源 SL2.1A 四口 USB 2.0 Hub 扩展坞**（1.01 MB） | [xunjra/USB-Hub-2.0](https://github.com/xunjra/USB-Hub-2.0) | 4 口 2A `VBUS` 模型温升 **`+86.8 → +14.1°C（-83.8%）`**、压降 **`94.7 → 58.7 mV（-38.0%）`**、丝印 **`4 → 0`**、捕获全 5 对 USB 差分线 | 7.0 mm 铝壳检出 4 口 USB-A 干涉 `789.3 mm³` · [证书](community/board2_usb_hub_4port/signoff-certificate.json) |
| **EdgeMind 机器人双路 MP2236 电源板**（1.01 MB） | [Tinsiag/EdgeMind-Robot](https://github.com/Tinsiag/EdgeMind-Robot/tree/main/pcb/power) | 双路 4A `VCCIN` 多段干路模型压降 **`235.0 → 88.2 mV（-62.5%）`**、模型温升 **`+50.4 → +25.0°C（-50.4%）`**、中文位号 `左电机/右电机` 锁区 `0.00 mm` | 5.5 mm 舱盖检出 `SW2` 等干涉 `179.6 mm³` · [证书](community/board3_edgemind_robot_power/signoff-certificate.json) |

---

#嘉立创EDA AI生态热身赛
