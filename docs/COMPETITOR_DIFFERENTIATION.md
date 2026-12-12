# PhysPCB-Agent（铜场智修）与嘉立创 AI-EDA 生态互补与差异化定位

> **核心定位**：不做重复造轮子的“又一个 0→1 画板 Agent”，也不做只输出纸面建议的“只读文本审查工具”，而是填补整个嘉立创 EDA（`.eprj3` + `lceda-pro` CLI）AI 生态中最关键的中下游断层——**多物理场真源求解 + Append-Only $O(1)$ 事务级原地自愈 + 官方重铺铜/DRC 闭环签核引擎**。

---

## 一、 与生态内各类代表方案的精准互补关系

| 生态类别 | 典型代表方向 | 解决的问题 | 尚未覆盖的工程缺口 | PhysPCB-Agent（铜场智修）的互补与突破 |
| :--- | :--- | :--- | :--- | :--- |
| **0→1 全流程画板类** | `easyboard`、`agent-eda-flow`、`circuit-bricks` | 根据自然语言选型、出原理图、规则布局布线生成初版 `.eprj3` | 初版板在大电流压降/铜箔温升、不规则铜皮缩颈、真实板厂叠层阻抗、高密区回流跨分割上易留隐患 | **作为上游所有画板 Agent 的标准下游精修终审引擎**（通过 `physpcb mcp` 13 工具、`AGENTS.md` 或 `physpcb install-skill` 一键挂载），直接接手初版 `.eprj3` 完成物理精修与投板签核 |
| **只读审查 / Diff / 对账类** | `eda-diff-mcp`、`boarddiff`、`copperledger`、`jlc-review-agent` | 工程对比、DRC 噪声过滤、ECO 审查清单与只读体检 | 只出“病历单”与纸面建议，不真正安全改写 `.epcb2` 磁盘文件，改完后的物理指标变化无法闭环验证 | **真改盘 + 硬护栏**：V3 增量内存折叠追加日志 + 机械锁 `0.00 mm` 位移门禁 + 碰线即 $O(1)$ 字节截断回滚 + 本机 `lceda-pro format validate 0 ERROR` & `PCB_Drc.checkDetailed` 归零 |
| **原理图改版 / 引脚契约类** | `refit`、`pincontract`、`pinpact`、`first-light` | 器件换型改版、原理图与 MCU 固件引脚一致性对齐 | 聚焦逻辑连接与软件引脚层，未涉及 PCB 铜箔载流电热场与高速传输线电磁物理 | 互补上游逻辑层；同时通过 [schematic.py](../src/physpcb/schematic.py) 向下衔接 `.esch2` 器件信息用于电流工况三源推导 |
| **结构外壳协同类** | 官方 `eext-pcb-enclosure-generator`、`Shell2Eprj` | 由 PCB 生成外壳，或由异形 CAD 外壳反向编译禁布约束 | 聚焦结构几何与外形禁布，不涉及电热 PDE 求解、阻抗调宽与 45° A* 绕障重布 | 在物理精修引擎内原生内置 [mech_3d.py](../src/physpcb/physics/mech_3d.py) 3D 限高与 Keepout 干涉体积计算（`mm³`），在电热/阻抗/DFM 同一工作台协同预警装壳撞件 |
| **传统商业场解软件** | Ansys SIwave、Cadence Sigrity、HyperLynx | 极高精度的 3D 全波电磁与电热场仿真 | 授权费高昂（数十万/年）、配置复杂、不支持嘉立创 `.eprj3` 原生格式、**只仿真不自动修板** | **零商业软件依赖、纯 Python 开源**：用 2.5D Hybrid Nodal-FDM + 第一性原理 2D 拉普拉斯静电场 FVM + PEEC PDN + 节点导纳 + Hammerstad-Jensen/IPC-2141/CPWG 覆盖 85%+ 常规打样与量产痛点，且能**边算边安全改盘自愈**；同时在 [COVERAGE.md](COVERAGE.md) 诚实标明全波 3D / 实板热成像保留给人工签核 |

---

## 二、 五大不可替代的核心技术护城河

1. **2.5D Hybrid Nodal-FDM 覆铜缩颈跨桥闭环**：不仅能求解不规则带槽铜皮的 2D 连续电流拥挤 PDE，还能在稀疏导纳矩阵中显式增广跨桥节点，通过 `bridge_pour_neck` 跨槽搭异层宽铜带 + 对称过孔阵列，将缩颈峰值电流密度从 `200.5 A/mm²` 实打实压降至 `84.2 A/mm²（-58.0%）`，并输出可拖动前后卷帘对比。
2. **真机实盘闭环（而非仅靠纯 Python 模拟）**：打通本机 JLCEDA Pro `4.1.128` Headless 会话，执行真实 `rebuildAllCopperRegions()` 重铺铜、`PCB_Drc.checkDetailed` 物理 DRC 归零验收与官方 2D 渲染图前后对比导出，5 块基准板（含官方 5MB/295 器件 4 层板）与 3 块第三方真实开源社区板自愈后全部保持 `format validate 0 ERROR`。
3. **20/20 解析解、2D 静电场、3D 回流 + 9 类变异自证 + 防篡改签核证书**：`physpcb selftest` 无需外部工程即可在数秒内验证 11 项解析/2D 截面场解/3D 地孤岛与测地回流校验（含 6 层板内层带状线 `+0.00 Ω` 与 2D 静电场偏差 `0.59%–1.95%`）与 9 类故障及洋葱皮微创扰动注入 100% 检出自愈/拒止；每次自愈签发防篡改 `signoff-certificate.json`，支持 `physpcb verify-cert` 独立验真。
4. **海内外十大真实云端大模型三阶段推理链大满贯（50/50）+ 三大原生协议全真机验证**：`OpenAI (gpt-6.2-sol)`、`Anthropic (claude-sonnet-5-5，原生 /v1/messages)`、`Google Gemini (gemini-3.8-flash，原生 :generateContent)`、`xAI Grok (grok-4.7)`、`DeepSeek (deepseek-chat)`、`Alibaba Qwen (qwen-plus)`、`Zhipu GLM (glm-4.7)`、`Moonshot Kimi (kimi-k3)`、`MiniMax (MiniMax-M4-Highspeed)` 与 `Volcengine Doubao (doubao-seed-2-1-pro-260628)` 十家海内外独立云端大模型均已在同一 5 案基准上实测 **`5 / 5` 全通**（累计 **232 步**真实三阶段诊断、方案权衡与回滚反思脱敏存档，其中 8 家 **100% 0 降级**，零 API Key 泄露），完整真机打通 OpenAI 兼容、Anthropic 原生、Google Gemini 原生全部三大协议栈。
5. **五位一体开箱即用交付形态**：`CLI` + `13 工具 MCP Server` + `一键跨宿主 Skill (physpcb install-skill)` + `零依赖中文可视化工作台 (physpcb ui + 一键下载交付 ZIP)` + `GitHub Pages 六视图在线交互展台`。
