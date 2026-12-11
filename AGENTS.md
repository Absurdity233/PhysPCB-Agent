# AGENTS.md — PhysPCB-Agent（铜场智修）编码与调用总地图

> 本文件供所有 AI Coding / Hardware Agent（Claude Code、Cursor、Codex、Trae、Google Antigravity、DeepSeek Harness 等）在进入本仓库时**第一眼阅读**，快速定位物理内核、修复算子、13 工具 MCP 路由与工程安全铁律。

---

## 一、 项目定位与架构地图

`PhysPCB-Agent` 定位为所有 0→1 画板 Agent 与开源初版 `.eprj3` 工程的**下游“多物理场精修与事务级原地自愈终审引擎”**（不从零重画全板，严格执行最小扰动安全修改与 $O(1)$ 回滚）。

### 源码模块路由（`src/physpcb/`）

| 层级 | 文件路径 | 核心职责 |
| :--- | :--- | :--- |
| **入口与多形态接口** | `cli.py`、`mcp_server.py` (13 Tools)、`web_ui.py` (`physpcb ui`) | CLI 命令分发、JSON-RPC 2.0 MCP 服务、零依赖本地中文可视化工作台 |
| **数据模型与解析** | `models.py`、`parser.py`、`schematic.py` | V3 `.eprj3`/`.epcb2` 多 `DOCHEAD` 解析、旋转焊盘精确几何、`.esch2` 三源电流推导 |
| **事务引擎与官方桥** | `tx_engine.py`、`lceda_bridge.py`、`certificate.py` | Append-Only 增量内存折叠事务、$O(1)$ 字节截断回滚、`lceda-pro` CLI 重铺铜与 DRC、SHA-256 防篡改证书 |
| **物理内核（9 引擎）** | `physics/ir_drop.py` | 2D 节点导纳矩阵 $G\cdot V=I$、4 层内电层 2D 扩散电阻桥接、IPC-2152 载流温升 |
| | `physics/pour_fdm.py` | 2.5D Hybrid Nodal-FDM 覆铜缩颈跨桥 PDE + Crank-Nicolson 2D 瞬态脉冲热 PDE |
| | `physics/pdn_peec.py` | FastHenry2 风格 PEEC 部分电感 + 10kHz–500MHz PDN 反谐振扫频 + 优化前后双曲线 Bode 图 |
| | `physics/crosstalk_si.py` | openEMS/Wadell 奇偶模平行串扰 (NEXT/FEXT) + 100MHz 趋肤深度 + 1GHz FR-4 插损 |
| | `physics/impedance.py` | 16 套嘉立创标准叠层、微带/带状线/椭圆积分 CPWG、板厂 `±0.02mm` 蚀刻公差灵敏度 |
| | `physics/field_2d_em.py` | 第一性原理 2D 截面变介电常数拉普拉斯静电场 FVM 求解器（单端/带状线/CPWG/奇偶模差分） |
| | `physics/loop_return.py` | 4/6 层邻近参考地平面感知、**3D 过孔缝合地平面孤岛检出 (`GND_FLOATING_ISLAND`)**、**8 邻域测地回流绕行路径与电感估算**、去耦环路面积 |
| | `diff_visual.py` | **改版前后洋葱皮微创差异图（Onion-Skin Surgical Diff）+ 热点高倍局部显微放大（含毫米比例尺与原铜未动占比）** |
| | `physics/dfm_geom.py`、`physics/mech_3d.py` | Shapely `STRtree` 全板间距/丝印/板边/IPC-2221B 高压域 + 3D 机械限高干涉体积 (`mm³`) |
| | `physics/astar_router.py` | 45° 障碍感知微布线 A* 求解器 |
| **分级物理修复算子** | `operators.py` | Tier 1 走廊加宽/阻抗调宽/丝印避让/回流过孔；Tier 1.5 KiCad PNS 45° 局部推挤；Tier 2 异层并联分流/覆铜跨桥/过孔阵列/45° A*；Tier 3 去耦电容 4 角度试摆 |
| **Agent 与评测自证** | `agent/runtime.py`、`agent/providers.py`、`agent/evaluator.py`、`selftest.py`、`report.py` | 三阶段显式推理闭环、14 厂商三协议适配、`runs_registry.json` 增量评测、`20/20` 解析+2D场解+3D回流+9类变异自证、多视图离线 HTML 报告 |

---

## 二、 13 工具 MCP 路由（`physpcb mcp`）

| 工具名 | 用途 |
| :--- | :--- |
| `inspect_project` | 解析 `.eprj3`/`.epcb2` 统计元件/网络/走线/过孔/覆铜与 3D 高度包络 |
| `analyze_physics` | 运行 IR-Drop、2.5D FDM、回路/跨分割、受控阻抗与 DFM 全量体检 |
| `analyze_pdn_impedance` | 运行 PEEC 频域 PDN 扫频、反谐振检出与优化抑制对比 |
| `analyze_crosstalk_si` | 扫描同层平行耦合对 NEXT/FEXT、100MHz 趋肤与 1GHz FR-4 损耗 |
| `solve_2d_field_impedance` | 运行第一性原理 2D 截面静电场拉普拉斯 FVM 交叉验证微带/带状线/CPWG/差分阻抗 |
| `analyze_etch_tolerance` | 评估嘉立创 16 套标准叠层 `±0.02mm` 蚀刻公差引起的阻抗漂移与允许公差 |
| `check_3d_clearance` | 计算器件 3D 包络与外壳 Keepout 精确干涉体积（`mm³`） |
| `heal_pcb` | 在安全沙盒内运行多物理场闭环自愈并签发 HTML 报告与防篡改签核证书 |
| `selftest_physics` | 运行 `20/20` 解析解、2D 静电场交叉验证、3D 测地回流与 9 类变异自证 |
| `verify_certificate` | 独立离线验真 `signoff-certificate.json` 与 `.epcb2` SHA-256 指纹 |
| `validate_format` | 调用本机 `lceda-pro format validate` 做官方字节级格式校验 |
| `provider_status` | 列出 14 家内置模型厂商配置状态（绝不输出任何 API Key） |
| `doctor_cli` | 探测本机嘉立创 EDA 专业版 CLI 桥接状态 |

---

## 三、 改代码与运行必须遵守的安全铁律

1. **绝不直接修改原始工程**：所有写操作必须经由 `HardwareTransactionManager.create_sandbox()` 在沙盒副本执行，并通过 `verify_lock_integrity` 保证锁区器件位移严格 `= 0.0000 mm`。
2. **绝不伪造物理指标或手改事实账本**：`docs/FACTS.md` 与 `docs/index.html` 必须由 `python scripts/build_showcase_and_facts.py` 实跑生成。
3. **绝不泄露任何 API Key**：LLM Key 只允许从环境变量读取，严禁写入日志、Trace、JSON、HTML 或提交进 Git。
4. **每次改动后的必跑验收闭环**：
   ```bash
   physpcb selftest                              # 必须 20/20 PASS
   physpcb install-skill --target claude         # 一键安装 Skill 至宿主 Agent
   pytest -v -k "not test_live_cli"              # 全量离线/UI/EM/MCP 测试全绿
   python scripts/build_showcase_and_facts.py    # 同步刷新 docs/FACTS.md 与展台
   ```
