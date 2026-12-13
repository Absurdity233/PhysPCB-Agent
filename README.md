# PhysPCB-Agent 铜场智修

[![CI](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml/badge.svg)](https://github.com/Absurdity233/PhysPCB-Agent/actions/workflows/physpcb-ci.yml)
**v1.6.0** · Python 3.10+ · 嘉立创 EDA 专业版 · #嘉立创EDA AI生态热身赛

给铜场智修一份已有的 `.eprj3` 工程，指定供电端、负载和锁区。它会定位压降、发热与回流问题，在沙盒里试修走线、过孔及去耦布局，再用相同工况比较原板和候选。原工程保持不变。

**[在线展台](https://absurdity233.github.io/PhysPCB-Agent/)** · [快速开始](#快速开始) · [配置与验收指南](docs/GUIDE.md) · [实跑数据](docs/FACTS.md) · [能力边界](docs/COVERAGE.md)

![本地三维工作台中的四层 AI 板，右侧显示直流压降、温升、结温与违规位置](docs/assets/workbench-4layer.png)

## 快速开始

在 Python 3.10 或更高版本的虚拟环境中运行。内置案例和确定性搜索无需模型密钥，官方复验需要本机安装嘉立创 EDA 专业版 CLI。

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
| 比较改线方案 | 选择 Case 3 和「贝叶斯 + NSGA-II」，运行自主优化，再打开「三维对比与 Pareto 前沿」 |
| 看频谱如何影响器件温度 | 选择 Case 5，指定 [physpcb.coupled.json](docs/physpcb.coupled.json)，打开三维物理工作台 |
| 接入画板 Agent | 运行 `physpcb mcp` 使用 [13 个 MCP 工具](AGENTS.md)，或按 [Skill 说明](SKILL.md)接入宿主 |

## Agent 精修 · 在达标方案中尽量少改原板

在工作台选择 Case 3，勾选「Agent 精修」，运行后可在三维视图中回看每次诊断、试修、回滚和复验。下图为本地规划器实跑。绿色高亮显示选中方案新增的铜。

![Case 3 的 Agent 精修回放与改铜统计](docs/assets/agent-replay.png)

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --autonomous --memory-dir tmp_out/memory --no-verify-cli --strict --out tmp_out/agent-case3
```

原板已达标时保留原板。在预算内找不到合格方案时返回 `REFUSED` 并给出建议。所选方案只代表已复验候选中的最低扰动。增加 `--provider <厂商名>` 可让大模型按违规和失败记录选择诊断工具与算子，工程参数和最终验证由本地程序控制。

详见[决策与交付约定](docs/GUIDE.md#自主精修)、[陌生工程对照](docs/ABLATION.md)和[本版厂商评测状态](evals/V1.6_MATRIX.md)。

## 实例一 · 比较窄走廊的改版方案

Case 3 的电源走线被周围器件限制，直接加宽可能引入新的间距违规。优化器先做等温直流筛选，再复算标称电热，最后重新解析晋级候选，验证全部工况。

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --search hybrid --no-verify-cli --strict --out tmp_out/demo-hybrid
```

![Case 3 原板与 c04 在同一温度色标下的标称工况对比](docs/assets/workbench-comparison.png)

图中是**标称工况**。选中的 `c04` 在 3.5 A 下压降为 23.35 mV，峰值温升为 14.77 °C。计入负载和制造公差后，三个工况中的最差值分别为 **29.29 mV 和 20.56 °C**。本次 32 次尝试中有 24 个方案进入粗筛，16 个进入标称复算，4 个进入全工况复验。

打开输出目录中的 `optimization.html` 比较方案。查看 [Case 3 复验数据](docs/optimization-case3.json) 可核对各工况、淘汰原因及文件哈希。每次优化请使用新目录。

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

首页三维截图使用[两轮脉冲示例](docs/physpcb.transient.json)，此处使用[工作频谱联算示例](docs/physpcb.coupled.json)。两组工况使用同一块板，热源与器件参数不同。以上均为模拟值。详见[独立校核与逐步求解记录](docs/multiphysics-validation.json)。

## 如何判断可否交付

`physpcb optimize` 默认在独立副本上调用官方 CLI 重铺铜、保存、重开并复验。上面的 Case 3 命令显式关闭了官方复验。正式复验时去掉 `--no-verify-cli` 并指定新目录。

| 查看 `optimization.json` | 含义 |
| --- | --- |
| `status = IMPROVED` | 搜索找到了优于原板的方案，仍可能存在违规 |
| `delivery.offline_passed = true` | 本次要求的离线检查通过，未要求且缺少依据的 PDN 检查可能为 `null` |
| `delivery.signed_off = true` | 所选文件通过了官方保存、重开、DRC、文件一致性及必检工况复验 |

官方工具缺失、保存后文件异常或必检项失败时，请查看 `official.reason` 与 `delivery.failed`。优化器保留原板和最佳候选，最终工程路径见 `best_project`。更多细节见[交付判定](docs/GUIDE.md#查看交付结果)。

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

- [事实账本](docs/FACTS.md) · [模型范围](docs/COVERAGE.md) · [独立校核命令](docs/GUIDE.md#独立验证)
- [社区开源板历史试修](community/README.md) · [历史云模型评测](evals/MODEL_MATRIX.md)
- [开发与调用地图](AGENTS.md) · [项目定位](docs/COMPETITOR_DIFFERENTIATION.md) · [目标验收表](docs/目标验收表.md)
