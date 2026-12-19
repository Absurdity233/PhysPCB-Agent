# PhysPCB-Agent 铜场智修

[![CI](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg)](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml)
**v1.8.0** · Python 3.10+ · 嘉立创 EDA 专业版 · #嘉立创EDA AI生态热身赛

给铜场智修一份已有的 `.eprj3` 工程，指定供电端、负载和锁区。它会定位压降、发热、回流与 DFM 问题，在沙盒里试修走线、过孔、回流缝合及去耦布局，在相同多工况与官方 DRC 门禁下比较原板与候选，并从达标方案中选取**物理扰动最小**的改版。原工程保持零改动。

**[在线展台](https://absurdity233.github.io/PhysPCB-Agent/)** · [配置与验收指南](docs/GUIDE.md) · [陌生板与消融评测](docs/ABLATION.md) · [官方签核正例](docs/optimization-robot_power.html) · [实跑账本](docs/FACTS.md) · [能力边界](docs/COVERAGE.md)

![本地三维工作台中的四层 AI 板，右侧显示直流压降、温升、结温与违规位置](docs/assets/workbench-4layer.png)

## 工作区新增功能

- [传播时延与连续参考地](docs/PAIR_DELAY.md)在 envmon 上按工况调整信号孔、双向折返和低速邻线。主路径最长足宽缺口从 121.82 缩至 106.88 mil，达标共用截面的连续横向覆盖从 8.26 增至 20.76 mil。按本例配置通过官方复验。快速估算最大时差为 0.0091 ps，二维场对照为 0.2450 ps，后者超出 0.05 ps 的示例限值。全程逐段严检仍未通过。[复查图](docs/envmon-link-review.html)可比较五套工程。
- [全链路等长与过孔迁移](docs/PAIR_MATCH.md)同时校正 envmon 两种 USB-C 插接方向。两套方案的平面长度差均小于 0.001 mil，USB_DM_C 最长足宽地铜缺口从 130.76 缩至 106.29 mil。68 mm² 方案保留 4 / 6 颗信号孔，72 mm² 方案达到 6 / 6 颗。两套均通过各自配置的官方复验，全程逐段严检仍未通过。[交互复查图](docs/envmon-link-review.html)可对照迁孔前后和各网络的最长缺口。
- [跨串联器件的全链路复查](docs/PAIR_LINK.md)从 U1 追踪到 USB-C 两组引脚，单列 U5 支路。envmon 原预算方案把 USB_DP 最长足宽平面缺口从 142.60 缩至 104.81 mil。单独的 68 mm² 探索配置使 USB_DP_C 最长连续足宽平面达到 220.00 mil。两者均通过各自配置的官方复验，严格链路检查仍拒签。[打开交互复查图](docs/envmon-link-review.html)可逐段核对三工况估值和横向地铜。
- [差分对、邻网与参考地联合重布线](docs/PAIR_JOINT.md)在授权的慢速网络上局部绕行和等长移线，再核对原交叉点能否接入足宽地铜。envmon 的 USB_DM 最长连续足宽平面覆盖从 55.26 增至 95.26 mil，顶层 65.87 mil 平行区的标称截面估值从 222.16 降至 203.63 Ω。[复查图](docs/envmon-pair-review.html)可放大三处改动。全网配置签核通过，严格分段检查仍拒绝交付。
- 长任务可在开始时启用 [`--checkpoint-search`](docs/SEARCH_RECOVERY.md)。中断后用 `--resume-search <原运行目录>` 继续求解，结果写入新目录。CLI 和 MCP 使用相同的检查和恢复逻辑。
- 配对评测可用 [`--seed-workers 3`](docs/ABLATION.md) 让三个种子并行运行。种子回执和汇总仍按给定顺序核对。标称求解可跨轮次复用已验证的电源网络结果。
- [多工况 DFM 联合修复](docs/DFM_REPAIR.md)按蚀刻偏差补偿线宽，处理同网焊盘内的冗余折返、丝印冲突和局部间距问题。搜索可在新沙盒内复现上轮的电气修复，再消除剩余制造违规。
- [共享回流缝合](docs/SHARED_RETURN.md)按过孔预算合并相邻回流需求，并根据原工程间距和蚀刻公差调节差分线宽。
- [差分对与参考地协同优化](docs/PAIR_ROUTING.md)按分段线距调宽、选择有主地铜支撑的走廊并补铜。双层板可配置 `optimization.pair_constraints`，逐工况检查参考地缺口和分段阻抗。`envmon` 按原配置通过嘉立创重铺与重开 DRC，[严格配置](docs/physpcb.envmon-strict.json)拒绝交付。可在[复查图](docs/envmon-pair-review.html)定位剩余缺口。
- [扇出与参考层绕线示例](docs/physpcb.envmon-fanout.json)用 `optimization.pair_routing` 指定差分对、信号孔可移动距离和允许绕行的低速网络。不等宽平行段用二维电容矩阵复算，未设置严格约束时分段估值仅供复查。
- [焊盘到焊盘重布线](docs/physpcb.envmon-chain.json)联合搜索两端引出段和换层间主干，沿走线及线间缺口生成接入主地的铜带。该配置下保存后较低的中心线覆盖率由 17.94% 升至 26.62%，[严格检查](docs/physpcb.envmon-chain-strict.json)仍未通过。
- [差分对回流路径与折角优化](docs/PAIR_RETURN.md)把地焊盘、走线和两面接地的过孔纳入选路。[复查图](docs/envmon-pair-review.html)可切换参考平面和 6 mil 足宽可达区域。相对上一轮全链路方案，USB_DP 的足宽可达覆盖率由 30.94% 升至 43.15%，USB_DM 由 22.18% 略降至 22.08%。[严格配置](docs/physpcb.envmon-return-strict.json)仍拒绝交付。
- 可按真实轮廓解析 V3 的 `POLYGON` 焊盘。[USB-C 输入板](docs/HOLDOUT.md)用于检查源端连通、轮廓缺失拒算、规则基线拒签和联合修复后的官方复验。

## v1.8.0 · 交付恢复与发布前审计

搜索结束后，`optimize` 会保留候选工程和 `delivery-checkpoint.json`。编辑器中断时，在新目录使用 [`--resume-delivery`](docs/DELIVERY_RECOVERY.md) 复查原候选。四层板的[多工况优化报告](docs/optimization-case5.html)、[六板留出评测](docs/HOLDOUT.md)与[实板测量对照](docs/CALIBRATION.md)分别记录了改版结果、拒修边界和模型误差。

在安装开发依赖、Node.js 和 ngspice 的环境中，用 `python scripts/release_audit.py --fetch --out tmp_out/rc-01` 生成[发布审计回执](docs/RELEASE_AUDIT.md)。该命令下载固定版本的测试板，复跑离线测试、配对种子和证书验真，并重新生成事实账本与展台。加 `--verify-cli` 可同时验证嘉立创首次签核、恢复签核和预期拒签。

## 工程验证与 v1.6.0 历史归档

| 能力维度 | 实测结论（均附固定哈希与复现命令） | 归档证据 |
| --- | --- | --- |
| **嘉立创官方签核闭环** | 动态覆铜开源板 `robot_power` 完成修复、官方重铺铜、保存、重开与全工况复算，达到 **`signed_off=true`**（官方 DRC `0` 错误，锁区位移 `0.0000 mm`）；Case 3 存在官方连接错误时保持拒签回归 | [正例数据](docs/optimization-robot_power.json) · [正例报告](docs/optimization-robot_power.html) |
| **统一门禁与残留回流拦截** | 选优、拒修与签核共用同一规则，原板必检回流违规阻止放行；`Volti Ext DMX` 双隔离地 `GND_ISO` 上 **8 处关键高速回流全部清零（8 → 0）**；首选官方 DRC 失败时支持按预算复验备选 | [delivery_policy.py](src/physpcb/agent/delivery_policy.py) · [ablation-volti_dmx.json](docs/ablation-volti_dmx.json) |
| **冻结池最小扰动选优** | 冻结同一批全工况达标候选，仅切选优规则即将 4 块板改铜分别减少 **`-52.2%`**（`maze-car`）、**`-72.1%`**（`Volti DMX`）、**`-67.1%`**（`Volti Audio`）、**`-42.1%`**（`case3`），同时如实保留搜索方法收益不可分辨的结论 | [对照评测](docs/ABLATION.md) · [最小扰动回归](tests/test_min_disturbance_comparison.py) |
| **多拓扑陌生板与跨板经验** | 3 块不同拓扑 GitHub 开源板同口径复现；跨板经验门禁（`0.50`）准确拦截不相似板（`0.3589` / `0.1498` → `NO_MEMORY_MATCH`），跨板命中（`0.6428`）将 `Volti Audio` 改铜再降 **`-30.8%`** | [ablation-volti_audio.json](docs/ablation-volti_audio.json) · [陌生板回归](tests/test_unfamiliar_boards_and_transfer.py) |
| **同版本双云端模型实跑** | `v1.6.0` 下 DeepSeek（`deepseek-chat`）与 GLM（`glm-4.7`）在两块陌生板累计 **24 次调用 / 24 次有效决策 / 0 次规则接管**；`llm_hybrid` 4/4 全工况达标，扰动低于无模型基线 | [maze-car 双模型](docs/ablation-maze-llm.json) · [Volti DMX 双模型](docs/ablation-volti_dmx-llm.json) · [V1.6 矩阵](evals/V1.6_MATRIX.md) |
| **离线测试与物理自检** | `physpcb selftest` **20/20**，包括 11 项解析与场解检查和 9 项变异测试。独立交叉验证使用 `scikit-fem` 和 `ngspice`，各项误差见实跑账本 | [实跑账本](docs/FACTS.md) · [目标验收表](docs/目标验收表.md) |

## v1.7.0 · 配对多随机种子搜索评测

搜索方法会受随机种子和候选池影响。新增 `physpcb ablate --seeds 17,29,41`，在同一工程、工况和预算下为每个种子重跑规则基线、混合搜索、贝叶斯、NSGA-II 与自主精修，并将各次独立复验保存在 `seed-<n>/` 子目录。中断后加 `--resume` 会复用报告和运行文件哈希均匹配的完整种子；不完整运行保留并在 retry 子目录重跑。清单绑定输入 PCB、配置、代码指纹、版本和种子，任一变化都会拒绝续跑。

可选 `optimization.design_limits` 用来要求压降、温升或 PDN 额外裕量，也可以限制改铜面积和过孔变化数。所有对照方法使用相同约束，门槛同时作用于候选筛选和独立文件复验。Case 3 与 maze-car 配置分别在 [physpcb.seed_case3.json](docs/physpcb.seed_case3.json) 和 [physpcb.seed_maze.json](docs/physpcb.seed_maze.json) 中展示了 2% 压降裕量、5% 温升裕量、100 mm² 改铜上限及 32 个过孔变化上限。

```bash
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.seed_case3.json --seeds 17,29,41 --out tmp_out/paired-seeds
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.seed_case3.json --seeds 17,29,41 --resume --out tmp_out/paired-seeds
```

Case 3 和陌生开源 maze-car 均以三个固定种子实跑。两块板的 hybrid、Bayesian、NSGA-II 和自主精修都各 **3/3** 通过离线全工况，规则基线单列且均 0/3。Case 3 的自主精修中位压降为 37.86 mV，改铜 37.90 mm²；maze-car 分别为 57.49 mV 和 45.92 mm²。maze-car 的自主精修在三个配对种子中均比 hybrid 少改铜，压降、温升依旧通过门禁。证据仅支持这两块板、这些种子和预算。完整结果绑定 PCB 哈希、代码基准指纹和配置摘要。

`all_search_methods_passed` 汇总四种搜索方法。`--strict` 仍要求包括规则基线在内的全部请求方法达标，因此这两组对照开启严格模式时退出码为 1。

[Case 3 配对结果](docs/ablation-paired-case3.json) · [maze-car 配对结果](docs/ablation-paired-maze.json) · [配置](docs/physpcb.seed_case3.json)

**收紧预算后再测**。maze-car 的首轮试验把改铜限制为 60 mm²，过孔变化限制为 16 个。hybrid 和 Bayesian 均为 0/3。将几何预算检查提前到多保真求解前，再用相同配置和种子复测，四种搜索方法各 3/3 达标。其中 NSGA-II 的扰动代价中位数最低。查看[首轮记录](docs/ablation-paired-maze-tight-before.json)、[复测结果](docs/ablation-paired-maze-tight.json)与[配置](docs/physpcb.seed_maze_tight.json)。

各阶段的验收条件和后续计划见[开发路线](docs/ROADMAP.md)。

## 快速开始

在 Python 3.10 或更高版本的虚拟环境中运行。内置案例与确定性搜索无需模型密钥；官方重铺铜与 DRC 签核需要本机安装嘉立创 EDA 专业版 CLI。

```bash
git clone https://github.com/Absurdity233/PhysPCB-Agent.git
cd PhysPCB-Agent
python -m pip install -e .
physpcb selftest
physpcb ui
```

浏览器打开 [本地工作台](http://127.0.0.1:8765/) 后，选择「四层板瞬态示例」。切换到「温度」，点击「板面热点」或器件 U4，再播放启动、工作与冷却过程。三维视图需要 WebGL 2，前端资源已随项目打包。

| 想做什么 | 从哪里开始 |
| --- | --- |
| 检查自己的板 | 用 `physpcb inspect <工程目录> --net <网络名>` 查板号与焊盘，按[配置指南](docs/GUIDE.md#选择工程配置)填写 `physpcb.json` |
| 比较改线方案与最小扰动 | 运行 `physpcb ablate <工程目录> --config <配置> --include-search-methods --out <输出目录>`，查看冻结池对照 |
| 跑真实官方重铺铜与 DRC 签核 | 去掉 `--no-verify-cli`，执行 `physpcb optimize <工程目录> --config <配置> --autonomous --out <输出目录>` |
| 看频谱如何影响器件温度 | 选择 Case 5，指定 [physpcb.coupled.json](docs/physpcb.coupled.json)，打开三维物理工作台 |
| 接入画板 Agent | 运行 `physpcb mcp` 使用 [13 个 MCP 工具](AGENTS.md)，或按 [Skill 说明](SKILL.md)接入宿主 |

## Agent 精修 · 在达标方案中尽量少改原板

在工作台选择 Case 3，勾选「Agent 精修」，运行后可在三维视图中回看每次诊断、试修、回滚和复验。下图为本地规划器实跑，绿色高亮显示选中方案新增的铜。

![Case 3 的 Agent 精修回放与改铜统计](docs/assets/agent-replay.png)

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --autonomous --memory-dir tmp_out/memory --no-verify-cli --strict --out tmp_out/agent-case3
```

原板已达标时保留原板；存在必检残留回流违规或在预算内找不到合格方案时拒绝放行并给出建议。增加 `--provider <厂商名>` 可让云端模型按违规和失败记录选择诊断工具与算子，工程参数、锁区与最终验证由本地求解器控制；若模型异常触发规则接管，报告会显式标记 `FALLBACK` 且不计入模型通过数。

详见[决策与交付约定](docs/GUIDE.md#自主精修)、[陌生开源板与模型对照](docs/ABLATION.md)和[本版厂商评测矩阵](evals/V1.6_MATRIX.md)。

## 实例一 · 比较窄走廊的改版方案

Case 3 的电源走线被周围器件限制，直接加宽可能引入新的间距违规。优化器先做等温直流筛选，再复算标称电热，最后重新解析晋级候选，验证全部工况。

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --search hybrid --no-verify-cli --strict --out tmp_out/demo-hybrid
```

![Case 3 原板与 c04 在同一温度色标下的标称工况对比](docs/assets/workbench-comparison.png)

图中是**标称工况**。选中的 `c04` 在 3.5 A 下压降为 23.35 mV，峰值温升为 14.77 °C；计入负载与制造公差后，三个工况最差值分别为 **29.29 mV 和 20.56 °C**。在同一批 12 个冻结全工况候选中切换至扰动代价优先时，增铜可从 `65.44 mm²` 降至 `37.90 mm²`（`-42.1%`），仍满足全部必检约束。

打开输出目录中的 `optimization.html` 比较方案，或查看 [Case 3 复验数据](docs/optimization-case3.json)与 [Case 3 消融数据](docs/ablation-case3.json)。每次优化请使用新目录。

## 实例二 · 检查四层板的工作频谱

```bash
physpcb analyze cases/case5_official_4layer_ai_board/project --config docs/physpcb.coupled.json
```

示例为三个负载设置了 1 MHz 和 5 MHz 的电流分量。每一步根据局部温度更新铜阻、电容有效容量及 ESR，再把板内交流损耗送回热网络。**1 A RMS 扫频激励仅用于计算阻抗**，未配置工作频谱时不会据此产生热源。

| 联算结果 | 如何解读 |
| --- | --- |
| 板内交流损耗 0.73062 mW | 按示例工作电流和相角计算，板外电源损耗单列 |
| C5 有效容量 1.00000 → 0.98429 µF，ESR 30.000 → 31.571 mΩ | 基于示例温度曲线，实际项目需替换为器件数据 |
| 板面峰值温升 40.31 °C | 电热与频域已收敛，仍超过 25 °C 限值 |

首页三维截图使用[两轮脉冲示例](docs/physpcb.transient.json)，此处使用[工作频谱联算示例](docs/physpcb.coupled.json)。以上均为模型计算，尚未做实板测温。详见[独立校核与逐步求解记录](docs/multiphysics-validation.json)。

## 如何判断可否交付

`physpcb optimize` 默认在独立副本上调用官方 CLI 重铺铜、保存、重开并复验（上述 Case 3 演示命令显式关闭了官方复验）。正式复验时去掉 `--no-verify-cli` 并指定新目录。

| 查看 `optimization.json` | 含义 |
| --- | --- |
| `status = IMPROVED` | 搜索找到了优于原板的方案，仍可能存在违规 |
| `delivery.offline_passed = true` | 本次要求的离线检查通过（含必检残留回流项）；未要求且缺少依据的 PDN 检查可能为 `null` |
| `delivery.signed_off = true` | 所选文件通过了官方保存、重开、DRC、文件一致性、锁区零位移及必检工况复验 |

官方工具缺失、UUID 不符、保存后文件异常或必检项失败时立即停止放行，查看 `official.reason` 与 `delivery.failed` 定位原因。更多细节见[交付判定](docs/GUIDE.md#查看交付结果)。

## 验证与资料

```bash
physpcb eval --cases cases --baseline-only --strict --runs tmp_out/bench_runs --matrix-out tmp_out/bench_matrix.md
```

PhysPCB-Bench 按每个案例的验收条件计分。**5/5 包含正确拒绝不可行改版和报告残留超限**。本次离线结果如下，官方 DRC 单独记录。

| 案例 | 验证重点 | 板级结果 |
| --- | --- | --- |
| [Case 1](cases/case1_power_pour_neck) | 覆铜缩颈跨桥后仍有电热超限 | `PARTIAL` |
| [Case 2](cases/case2_highspeed_impedance_astar) | 差分阻抗调宽和 A* 绕障 | `HEALED` |
| [Case 3](cases/case3_narrow_corridor_rollback) | 碰撞回滚与异层分流 | `HEALED` |
| [Case 4](cases/case4_infeasible_lock) | 锁区限制使目标不可达 | `REJECTED_INFEASIBLE` |
| [Case 5](cases/case5_official_4layer_ai_board) | 四层板电热、拓扑与剩余 DFM 违规 | `PARTIAL` |

上表记录规则基线。[Case 5 多候选优化](docs/optimization-case5.json)另行使用三个工况检查联合修复，查看其中的 `delivery` 字段可区分离线达标和官方签核。

- [陌生板与最小扰动评测](docs/ABLATION.md) · [官方签核正例](docs/optimization-robot_power.json) · [事实账本](docs/FACTS.md) · [模型范围](docs/COVERAGE.md)
- [v1.6 模型矩阵](evals/V1.6_MATRIX.md) · [历史模型矩阵 (v0.8.0)](evals/MODEL_MATRIX.md) · [社区开源板历史试修](community/README.md)
- [开发与调用地图](AGENTS.md) · [项目定位](docs/COMPETITOR_DIFFERENTIATION.md) · [目标验收表](docs/目标验收表.md)
