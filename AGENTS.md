# PhysPCB-Agent（铜场智修）v1.8 开发与调用指南

> 进入仓库后先阅读本文件。下方按求解、修改、复验和交付列出源码入口。调用示例见 `SKILL.md`，实跑数据见 `docs/FACTS.md`。

---

## 一、 项目定位与架构地图

`PhysPCB-Agent` 接收现有嘉立创 EDA 专业版 `.eprj3` 工程，对选定 PCB 做物理分析、局部修复与复验。所有工程修改都在沙盒副本中执行。

1. 用 `physpcb inspect <工程目录> --pcb-uuid <UUID> --net <网络名>` 核对目标板和焊盘。单板工程可省略 `--pcb-uuid`。
2. CLI、MCP 和工作台共用 `physpcb.json`。显式提供 PCB UUID、供电端、各负载电流、回流端、锁区和工程限值。用 `analyze` 的 `power_connectivity_verified`、`power_endpoints` 和 `solver_diagnostics` 核对求解依据。
3. `heal` 通过 `--verify-cli` 请求官方复验。`optimize` 默认执行官方复验，用 `--no-verify-cli --strict` 可单独检查离线交付条件。输出目录应与输入工程分离，优化时使用全新目录。
4. 查看 `optimization.json` 中的 `delivery.offline_passed` 和 `delivery.signed_off`。仅在后者为真时报告已签核，交付路径与哈希读取 `best_project` 和 `best_sha256`。出现 `IMPROVED` 或收到 HTML 报告时仍需检查这两项判定。
5. 长搜索可开启 `--checkpoint-search`。使用 `--resume-search <旧目录>` 继续未完成的任务，或在候选池已冻结时用 `--resume-delivery <旧目录>` 重试官方交付。两者都需全新的输出目录。配对评测 `ablate --seeds` 可用 `--seed-workers`，复用完整种子时仍在原目录加 `--resume`。

### 源码模块路由（`src/physpcb/`）

| 层级 | 文件路径 | 核心职责 |
| :--- | :--- | :--- |
| **入口与配置** | `cli.py`、`mcp_server.py`、`web_ui.py`、`project_config.py` | 命令行、JSON-RPC 2.0 MCP、本地中文工作台和共享工程配置，含可选物理裕量与改版预算 |
| **三维工作台** | `field_capture.py`、`scene.py`、`viewer/` | 采集带方向的支路电流和分层温度，校验快照，使用本地 Three.js 与 WebGL 2 展示瞬态和 Pareto 对比 |
| **数据模型与解析** | `models.py`、`parser.py`、`schematic.py` | V3 `.eprj3`/`.epcb2` 多 `DOCHEAD` 解析、旋转焊盘精确几何、`.esch2` 三源电流推导 |
| **事务引擎与官方桥** | `tx_engine.py`、`lceda_bridge.py`、`certificate.py` | Append-Only 增量内存折叠事务、$O(1)$ 字节截断回滚、`lceda-pro` CLI 重铺铜与 DRC、SHA-256 防篡改证书 |
| **铜几何与直流** | `copper.py`、`physics/normalization.py`、`physics/ir_drop.py`、`physics/multiphysics.py` | 去重同层铜，检查端点连通性，联立一维走线、分段孔壁和二维覆铜 FVM。IPC 载流筛查单独记录 |
| **分层电热** | `physics/thermal_3d.py`、`physics/transient.py`、`physics/crowding.py`、`physics/element_limits.py` | 局部热网格加密、器件结温、脉冲与周期稳态、支路 RMS 与 I²t、局部电流密度和超限检查 |
| **频域与热反馈** | `physics/feedback.py`、`physics/pdn_revision.py`、`physics/pdn_sweep.py`、`physics/pdn_materials.py`、`physics/pdn_transient.py` | 多电源共享回流、温度相关器件参数、工作频谱损耗、100 kHz 至 100 MHz 自适应复扫与负载阶跃验证 |
| | `physics/pour_fdm.py` | 2.5D Hybrid Nodal-FDM 覆铜缩颈跨桥 PDE + Crank-Nicolson 2D 瞬态脉冲热 PDE |
| | `physics/pdn_peec.py` | 快速 PEEC 估算与去耦建议曲线。由 `physics/pdn_revision.py` 读取改版前后的工程文件并复算阻抗 |
| | `physics/crosstalk_si.py` | openEMS/Wadell 奇偶模平行串扰 (NEXT/FEXT) + 100MHz 趋肤深度 + 1GHz FR-4 插损 |
| | `physics/impedance.py` | 16 套嘉立创标准叠层、微带/带状线/椭圆积分 CPWG、板厂 `±0.02mm` 蚀刻公差灵敏度 |
| | `physics/field_2d_em.py` | 第一性原理 2D 截面变介电常数拉普拉斯静电场 FVM 求解器（单端/带状线/CPWG/奇偶模差分） |
| | `physics/loop_return.py` | 4/6 层邻近参考地平面感知、**3D 过孔缝合地平面孤岛检出 (`GND_FLOATING_ISLAND`)**、**8 邻域测地回流绕行路径与电感估算**、去耦环路面积 |
| | `diff_visual.py` | **改版前后洋葱皮微创差异图（Onion-Skin Surgical Diff）+ 热点高倍局部显微放大（含毫米比例尺与原铜未动占比）** |
| | `physics/dfm_geom.py`、`physics/mech_3d.py` | Shapely `STRtree` 全板间距/丝印/板边/IPC-2221B 高压域 + 3D 机械限高干涉体积 (`mm³`) |
| | `physics/astar_router.py` | 45° 障碍感知微布线 A* 求解器 |
| **分级物理修复算子** | `operators.py` | Tier 1 走廊加宽/阻抗调宽/丝印避让/回流过孔；Tier 1.5 KiCad PNS 45° 局部推挤；Tier 2 异层并联分流/覆铜跨桥/过孔阵列/45° A*；Tier 3 去耦电容 4 角度试摆 |
| **候选搜索** | `agent/optimizer.py`、`agent/exploration.py`、`agent/search_model.py`、`agent/search_experience.py`、`agent/decoupling.py` | 受约束贝叶斯、NSGA-II、跨工程策略检索、去耦方案和多保真度筛选 |
| **中断恢复** | `agent/search_checkpoint.py`、`agent/delivery_checkpoint.py`、`physics/incremental.py` | 重建搜索队列、预算与已记录的规划动作，核对冻结候选，按轮次共享已验证的标称直流结果。详见 `docs/SEARCH_RECOVERY.md` |
| **多工况 DFM 联合修复** | `agent/dfm_repair.py`、`physics/dfm_geom.py`、`agent/exploration.py` | 按蚀刻工况确定最小线宽，检查冗余折返、丝印与间距，并在新沙盒内复现前轮策略。示例见 `docs/DFM_REPAIR.md` |
| **共享回流缝合与阻抗** | `agent/return_stitch.py`、`agent/signal_repair.py` | 联合检查孔环与参考层接触、剩余过孔预算、工程间距及各工况阻抗。`decision.signal_review` 仅供诊断。示例见 `docs/SHARED_RETURN.md` |
| **差分对协同重布线** | `agent/paired_route.py`、`agent/pair_chain.py`、`agent/pair_fanout.py` | 双层板两次换层的无分支差分对可用 `pair_routing.full_chain` 联合搜索焊盘引出段与主干。核对 `pair_route.chain` 和 `rerouted_terminals` |
| **参考地走廊与分段复核** | `agent/pair_ground.py`、`agent/pair_corridor.py`、`agent/pair_review.py`、`physics/pair_sections.py`、`physics/pair_field.py` | 生成接入主地的铜带，保存后查阅 `pair_review.corridor` 的足宽覆盖和缺口。分段交付条件由 `optimization.pair_constraints` 单独配置。全网签核不保证全程阻抗，见 `docs/PAIR_ROUTING.md` |
| **地焊盘与跨层回流** | `physics/pair_return.py`、`agent/pair_transfer.py` | 在 `pair_routing.return_path` 指定可搭接的地焊盘及附加孔预算。查阅 `pair_review.return_path` 中的连通投影和足宽可达投影，两者只用于几何诊断。 |
| **差分对、邻网与参考地联合重布线** | `agent/pair_joint.py`、`agent/pair_relief.py` | 通过 `pair_routing.joint` 限制局部绕行、移线及试算次数。只允许改动 `movable_nets` 中可编辑的低速邻网。核对交叉点足宽接地、同层等长移线和各工况截面估值，见 `docs/PAIR_JOINT.md`。 |
| **跨串联器件的差分链路** | `physics/pair_link.py`、`agent/pair_link.py`、`agent/pair_bridge.py` | 用 `pair_routing.link` 按极性指定两端、串联引脚和支路，用 `corridor.bridge_via` 允许双面落地。核对 `pair_review.link.trace.paths`、各工况的 `pair_checks` 和横向覆盖。参见 `docs/PAIR_LINK.md`。 |
| **双向等长与过孔迁移** | `agent/pair_match.py`、`physics/pair_link.py` | 在 `pair_routing.link.matching` 指定长度差、连接器过孔迁移范围、换层次数与参考地限制。按保存后 `pair_review.link.matching`、逐工况复算和改铜预算验收。几何等长无法证明电气等时。参见 `docs/PAIR_MATCH.md`。 |
| **时延与连续地铜** | `physics/pair_delay.py`、`agent/pair_match.py`、`agent/pair_relief.py` | 用 `matching.delay` 约束两组主路径的估算时差。启用 `joint.parallel_relief` 后只允许在列出的低速邻网上等长调整转角。核对 `pair_review.link.delay` 与 `official.verified_corners[].pair_checks`，理想参考面模型不能证明实板时序。参见 `docs/PAIR_DELAY.md`。 |
| **搜索复现评测** | `agent/ablation.py`、`agent/seed_checkpoint.py`、`tests/test_paired_seed_ablation.py` | `physpcb ablate --seeds` 按配对随机种子复跑规则、贝叶斯、NSGA-II、混合与自主精修；通过文件哈希回执恢复完整种子，汇总中位数、范围、通过率和配对差值 |
| **最小扰动精修** | `agent/planner.py`、`agent/disturbance.py`、`agent/ablation.py` | `optimize --autonomous` 按反馈调整试修顺序，`ablate` 独立复核对照组。MCP 可传 `autonomous=true`、`expected_pcb_uuid`、`expected_sha256`、`handoff=true`。 |
| **鲁棒性与签核** | `physics/corners.py`、`physics/uncertainty.py`、`agent/design_limits.py`、`agent/robustness.py`、`agent/saved_optimization.py` | 工况、公差抽样、可选物理裕量与改版预算、保存后复算、文件一致性和官方 DRC 检查 |
| **Agent 与评测自证** | `agent/runtime.py`、`agent/providers.py`、`agent/evaluator.py`、`selftest.py`、`report.py` | 三阶段显式推理闭环、14 厂商三协议适配、`runs_registry.json` 增量评测、`20/20` 解析+2D场解+3D回流+9类变异自证、多视图离线 HTML 报告 |

---

## 二、 13 工具 MCP 路由（`physpcb mcp`）

| 工具名 | 用途 |
| :--- | :--- |
| `inspect_project` | 解析 `.eprj3`/`.epcb2` 统计元件/网络/走线/过孔/覆铜与 3D 高度包络 |
| `analyze_physics` | 运行压降、回流、阻抗与 DFM 检查。按 `config_path` 配置启用覆铜、瞬态和工作频谱联算 |
| `analyze_pdn_impedance` | 快速估算 PEEC 阻抗曲线、反谐振及去耦建议的潜在效果 |
| `analyze_crosstalk_si` | 扫描同层平行耦合对 NEXT/FEXT、100MHz 趋肤与 1GHz FR-4 损耗 |
| `solve_2d_field_impedance` | 运行第一性原理 2D 截面静电场拉普拉斯 FVM 交叉验证微带/带状线/CPWG/差分阻抗 |
| `analyze_etch_tolerance` | 评估嘉立创 16 套标准叠层 `±0.02mm` 蚀刻公差引起的阻抗漂移与允许公差 |
| `check_3d_clearance` | 计算器件 3D 包络与外壳 Keepout 精确干涉体积（`mm³`） |
| `heal_pcb` | 默认在沙盒修复并出具报告与证书。指定 `optimize=true` 时运行多候选搜索，返回优化结果和独立交付判定 |
| `selftest_physics` | 运行 `20/20` 解析解、2D 静电场交叉验证、3D 测地回流与 9 类变异自证 |
| `verify_certificate` | 独立离线验真 `signoff-certificate.json` 与 `.epcb2` SHA-256 指纹 |
| `validate_format` | 调用本机 `lceda-pro format validate` 做官方字节级格式校验 |
| `provider_status` | 列出 14 家内置模型厂商配置状态（绝不输出任何 API Key） |
| `doctor_cli` | 探测本机嘉立创 EDA 专业版 CLI 桥接状态 |

MCP 优化请求需要 `project_path`、`output_dir` 和工程配置，省略 `profile`。可选 `search` 为 `hybrid`、`bayesian` 或 `nsga2`，`experience_paths` 接受历史 `experience.json` 路径数组。仅做离线优化时显式设置 `verify_cli=false`。

工作频谱由 `power_spec.pdn_model.spectrum` 指定。1 A RMS 扫频探测激励不计入热源。瞬态按工作频点做准稳态联算，稳态另做全频段收敛验证。`docs/physpcb.coupled.json` 中的工作频谱和器件曲线为演示假设。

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
