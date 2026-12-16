# PhysPCB 工程配置与验收指南

[返回首页](../README.md) · [示例配置](#选择工程配置) · [三维视图](#三维工作台) · [电热与频谱](#分层电热与电源完整性) · [搜索策略](#多保真度搜索) · [查看交付结果](#查看交付结果) · [独立验证](#独立验证)

以下命令从仓库根目录运行。安装步骤见 [README](../README.md#快速开始)。示例输出目录仅供首次运行，重复优化请另取新目录。

## 选择工程配置

CLI、MCP 和工作台默认读取工程目录内的 `physpcb.json`。也可通过 CLI 的 `--config`、MCP 的 `config_path` 或工作台的「工程配置文件」指定同一份 JSON。指定配置后，板号、端点、电流、锁区和阈值以文件为准。

[窄走廊配置示例](physpcb.case3.json)使用顶层铜坐标，坐标单位为 mil。实际工程可用 `physpcb inspect <工程路径> --net <电源网名>` 查找 PCB UUID 和焊盘。供电端可填 `source_pad_id` 或 `source_designator` 与 `source_pin`，各负载可填 `pad_id` 或 `designator` 与 `pin`，并分别提供 `current_a`。端点缺失或存在多个候选时，分析会提示确认。HTML 报告在板图上标出已解析的端点。需要本机嘉立创 EDA 复验时，在 `heal` 命令上加 `--verify-cli`。

| 配置 | 匹配的板 | 适合验证 |
| --- | --- | --- |
| [physpcb.case3.json](physpcb.case3.json) | Case 3 窄走廊 | 3.5 A 单负载、锁区及跨层分流 |
| [physpcb.sampling.json](physpcb.sampling.json) | Case 3 窄走廊 | 制造公差、负载抽样与尾部风险 |
| [physpcb.case5.json](physpcb.case5.json) | Case 5 四层板 | 三个负载、回流端及多工况 PDN |
| [physpcb.transient.json](physpcb.transient.json) | Case 5 四层板 | U4 发热，两轮启动、工作和冷却 |
| [physpcb.coupled.json](physpcb.coupled.json) | Case 5 四层板 | 两个工作频点、C5 温度曲线和瞬态交流热源 |

在实际工程中先确认电源与回流端点，再填写每个负载的工作电流。下列命令只读取工程。

```bash
physpcb inspect cases/case5_official_4layer_ai_board/project --net 5V
physpcb inspect cases/case5_official_4layer_ai_board/project --net GND
```

## 三维工作台

在仓库根目录启动 `physpcb ui`，打开 [四层板瞬态示例](http://127.0.0.1:8765/viewer/)。工作台使用本地 Three.js、Lucide 与 WebGL 2。选择工程和配置后点击「三维物理工作台」打开沙盒快照。自主优化完成后从「三维对比与 Pareto 前沿」切换候选，按同一视角比较两份工程。预置示例使用仓库内的 `cases` 和 `docs`，仅安装 wheel 时可从工作台选择自己的工程和配置。

| 视图 | 数据来源与边界 |
|---|---|
| 实体、剖切、分层展开 | PCB 板框、铜多边形、孔壁与器件封装包络。缺失层距时插值估算，器件外形来自尺寸属性或封装估计。 |
| 温度、时间轴与热点 | 将裁剪后的热单元投影至显示网格，保留局部峰值。结温直接来自器件节点。无波形时只显示稳态。 |
| 电流 | 主电源轨带符号的走线、孔壁分段电流及抽样的铜面单元间电流。交流损耗按频点另列。 |
| Pareto | 散点显示标称工况，前沿资格采用全部必检工况。点击后重新核对文件 SHA-256 和 PCB UUID。未启用分层模型的旧双层板在三维视图中按 25 °C 环境独立复算。 |

## 分层电热与电源完整性

有板框的四层及以上工程默认启用分层热网络。双层板可配置 `power_spec.thermal_model`（例如 `{"grid_mm":1.0}`）启用。模型按各层实际铜覆盖率估算面内导热，按 FR-4 厚度和金属化孔壁截面积计算层间热导。诊断的 `thermal_3d` 包含每层温升、热点坐标和器件结温。网格采用单元内铜面积分数近似，不能分辨小于热网格的全部细节。

```bash
physpcb analyze cases/case5_official_4layer_ai_board/project --config docs/physpcb.transient.json
```

- [脉冲示例](physpcb.transient.json)使用四层板真实几何。U4 耗散 0.2 W、结至板热阻 35 K/W、热容 0.05 J/K 和温度限值均为演示假设。示例使用一个实际引脚作热接触。裸露散热焊盘可通过 `devices[].pad_ids` 单独指定，缺省按同器件各焊盘实际接触面积分配。外加负载热与器件热会叠加，避免重复配置同一功耗。
- `waveform` 从环境温度开始。每段通过 `current_scale`、`power_scale`、`duration_s` 和 `steps` 定义阶跃，`cycles` 控制重复次数。后向欧拉时间步内迭代更新电阻、焦耳热与温度。输出包含储热、散热和各器件的结温轨迹。该模型用于给定波形下的热响应，未求解开关电磁瞬变。
- `crowding` 独立报告 4 mil 半径内铜面电流密度的面积加权均方根、接触法向电流与网格变化。纯走线使用一维截面下界和可解析入口的局部子模型。配置 `thermal_model.max_crowding_a_mm2` 可要求全域二维峰值收敛并满足限值。
- 保存后的 PDN 复验支持 `power_spec.pdn_model`。可设置 `mutual`、`skin`、`proximity`、`loss_tangent`、`temperature_c`，在 `capacitors` 下按位号提供料号 `part_number`、标称容量 `capacitance_f`、`esl_nh` 及 `esr_ohm` 或 `esr_curve`。曲线为数值对数组，ESR 横轴为 Hz、纵轴为 Ω，`bias_curve` 和 `temperature_curve` 分别使用 V 与 °C，纵轴为容量保持比。表外拒绝外推。缺失的器件特性与估算项在复验中标明，1 A RMS 端口损耗不叠加到直流热源。

### 工作频谱

```bash
physpcb analyze cases/case5_official_4layer_ai_board/project --config docs/physpcb.coupled.json
```

[联算示例](physpcb.coupled.json)用 1 MHz、5 MHz 两组假设的工作频谱和 C5 示例温度曲线演示反馈。应按实测或设计工况填写 `pdn_model.spectrum`，各端口的 `rms_a` 为交流有效值，`phase_deg` 为相角。同频分量按复数相加，异频有功损耗分别累计。板外 VRM 损耗单列。1 A RMS 扫频激励只用于阻抗辨识。无工作谱时不会把探测功率加到热网。

每个隐式热时间步按工作频点准稳态重算导体、介质和器件损耗。波形分段 `spectrum_scale` 缩放 RMS 幅值，默认跟随 `current_scale`，与器件耗散 `power_scale` 独立。多电源共用同一热边界和时间轴。稳态独立复扫全频段，检查阻抗曲线、峰频、局部功率和温度变化。查看 `feedback` 中的冷热电容参数、分频损耗与收敛记录，以及 [可复算的证据](multiphysics-validation.json)。PDN 启动与负载阶跃单独验证。示例参数未用实物标定。

同一电源轨上的不同负载按配置顺序编号。下例为 [四层板示例](physpcb.coupled.json) 的 `power_spec.pdn_model` 中的频谱片段。

```json
{
  "spectrum": [
    {"port": 0, "frequency_hz": 1000000, "rms_a": 0.16},
    {"port": 1, "frequency_hz": 1000000, "rms_a": 0.08, "phase_deg": 60},
    {"port": 2, "frequency_hz": 5000000, "rms_a": 0.05}
  ]
}
```

### 参数与限值

表中 `thermal_model` 和 `pdn_model` 均位于 `power_spec` 下。坐标与线宽使用 mil，热网格和导热垫厚度使用 mm。

| 配置位置 | 参数和边界 |
| --- | --- |
| `power_spec.thermal_model.mesh` | 固定末级电气网格，局部细化层内热网格，厚度方向沿铜层中面。默认相对 3%、绝对 0.1°C，接近限值时加密。 |
| `thermal_model.heat_sinks` | 每项指定 `face`（top 或 bottom）、`box_mil`、`theta_sa_k_w`、`pad_mm`、`pad_k_w_mk`，瞬态可设 `capacity_j_k`。局部强制风冷用 `forced_convection` 的同面同区域和 `h_w_m2k`。 |
| `thermal_model.waveform` | `temperature_tol_c` 与 `peak_time_tol_s` 控制峰值和时刻加密，`periodic=true` 额外求周期稳态。可设置 `max_cycle_swing_c`、`max_restart_rise_c`。按温度摆幅与积热筛查风险，不预测寿命。 |
| `power_spec.element_limits` | 未设脉冲额定时连续限值约束峰值。另设 `max_pulse_current_a` 或 `max_pulse_current_density_a_mm2` 时需给连续额定及 `max_pulse_duration_s`。检查 RMS、峰值及连续超限时长，`max_i2t_a2s` 约束 I²t。 |
| `power_spec.pdn_model` | `rails` 为附加电源配置列表，使用各自供电端与负载端，共用连通回流网。每路 `target_curve` 为覆盖 100 kHz 至 100 MHz 的 [Hz, mΩ] 序列，按对数频率插值。按全部工况最差阻抗比验收。 |
| `pdn_model.spectrum` | 每项含 `frequency_hz`、`rms_a`、从零开始的 `port` 及 `phase_deg`。按实际工作谱计算同频相位与板内损耗，迭代反馈器件及导体温度。电容可设置 `esr_temperature_curve`，纵轴为 ESR 倍率。 |
| `pdn_model.transient` | `initial_source_v` 设置各电源初值，`segments` 各段设置 `duration_s`、`rise_s`、`currents_a`、`source_v`。端口按主网及附加网的正电流负载顺序排列。用 `max_drop_mv` 校核启动与阶跃跌落，采用带互感、低频 ESR 和直流铜阻的时域模型。 |
| `optimization.decoupling` | 例如 `{"sites":["C5","C6"],"values_f":[1e-7,1e-6],"allow_dnp":true,"allow_relocate":true,"max_edits":2}`。在现有焊位试算换容、移位、装配及停装组合。改版后须复核原理图、额定电压和供应商料号。 |
| `optimization.design_limits` | 可选工程门槛。支持压降、温升与 PDN 裕量百分比，以及 `max_changed_copper_mm2` 和 `max_via_changes`。未验证的指标视为不通过。门槛作用于候选筛选、独立文件复算及最终签核流程。 |

- 每条走线和各段孔壁独立检查稳态温升及 IPC 载流风险。可在 `power_spec.element_limits` 下按 `TRACK`、`VIA` 或 ID 指定上限，例如 `{"VIA":{"max_current_a":1.2,"max_current_density_a_mm2":80},"TRACK":{"max_temp_rise_c":25}}`。这些示例值需要按实际制造条件选择。同名上限按具体 ID 优先，工程温升总限值始终生效。
- `power_spec.source_return` 和 `loads[].return_pad` 明确回流焊盘。缺省只接受可唯一确定且连通的同器件回流，地脚断开时拒绝替代。自适应扫频同时检查峰值、峰频、峰值附近网格间距（均为相对变化或间距 ≤ 0.01%）、全带最大相对间距（≤ 0.6%）和中点误差（≤ 0.1%）。

## 自主精修

使用 `optimize --autonomous` 启用多轮精修。默认本地规则规划，指定 `--provider` 后允许模型选择诊断工具、调整算子顺序。每一轮只提供可用选项和上轮反馈。模型不可用、超时或回复不符合格式时回到本地规划，实际参与次数见 `exploration.agent.llm_decisions` 和 `fallback_count`。

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --autonomous --memory-dir tmp_out/memory --no-verify-cli --strict --out tmp_out/auto-case3
physpcb ablate cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --out tmp_out/compare-case3
```

比较随机搜索方法时，使用 `ablate --seeds 17,29,41`。每个种子会运行同一批规则、hybrid、Bayesian、NSGA-II 和 autonomous 对照臂，写入独立子目录，再生成 `repeated-ablation.json` 与 `repeated-ablation.md`。核对每个种子的 PCB 哈希、基准指纹、完整运行状态和相同的候选预算。统计仅报告中位数、范围、通过率与配对差值，不宣称小样本具有统计显著性。中断后对相同输出目录加 `--resume`，程序只复用报告和运行文件树哈希均匹配的完整种子，其他种子单独重跑。PCB、代码或配置指纹变化时拒绝续跑。

查看 [v1.7.0 配对评测结果](ABLATION.md#八v170-配对多种子搜索评测与断点恢复) 和 [后续路线](ROADMAP.md)。设计约束评测配置见 `physpcb.seed_case3.json` 与 `physpcb.seed_maze.json`。

在工作台勾选「Agent 精修」可查看运行进度。结果页的「三维回放 Agent 精修过程」显示试修、失败回滚和最终复验。没有有效物理场的中间步骤仅显示几何，回滚后不保留失败改版的模拟数值。

| `decision.outcome` | 处理 |
| --- | --- |
| `ALREADY_COMPLIANT` | 原板满足全部必检项，保留原设计 |
| `REPAIRED` | 在本轮预算内通过全工况验证的方案中选最低代价，再核对独立复算结果 |
| `REFUSED` | 没有合格候选，保留原板并返回 `decision.advice`，不声称物理上绝对无解 |

按网络和层分别合并已解析铜几何。保留率为原有铜面积扣除移除面积后占原面积的比例。保留 100% 仍可新增铜和过孔。排序采用以下固定工程偏好，面积以 mm² 计，位移以 mm 计。

```text
代价 = 新增面积 + 2 × 移除面积 + 过孔变动数 + 5 × 移动器件数
     + 元件总位移 + 2 × 装配变化数 + 0.1 × 丝印变化数
```

同代价时优先选最差指标相对限值更低的方案。权重用于排序，不代表价格或全局最优。查看 `decision.disturbance` 和 `decision.delivered_disturbance` 区分搜索候选与最终交付文件。任何结果都要另看 `delivery.signed_off`。

可选的 `--memory-dir` 指向工程与运行目录以外的本地目录。仅存储符合交付条件的成功策略、相对线宽与数量等参数。检索最多读取 32 条记录，在当前项目的合法算子上重建候选。检查 `exploration.retrieved` 确认实际匹配。详见[陌生开源板对照](ABLATION.md)。

MCP 上游先用 `inspect_project` 取得 `pcb_uuid` 和 `sha256`，再向 `heal_pcb` 传入 `project_path`、`config_path`、全新 `output_dir`、`autonomous=true`、`handoff=true`，并用 `expected_pcb_uuid`、`expected_sha256` 绑定输入版本。只在 `can_release=true` 时交付 `best_project`，核对 `best_sha256`。使用 `verify_cli=false` 仅做离线检查。

## 自主物理优化

直接查看[窄走廊候选对比](optimization-case3.html)和[真实四层板复验报告](optimization-case5.html)。在已安装本项目的环境内运行以下命令，每次使用新的输出目录。

1. 对最大负载压降求解伴随方程，按线宽对压降的导数排序。导数固定温度、网格和拓扑。已并入二维覆铜的走线不单独计算线宽梯度。候选必须独立求解电热反馈。
2. 并行试算单段或多段加宽、过孔阵列、异层分流、局部推挤、去耦移位等可执行方案。增量模型复用未变铜几何及接触关系，按电源网缓存求解结果。原板和最终快照均保留，选中工程重新解析并独立完整求解。
3. 拦截锁区变动、拓扑损坏、新增违规和不可验证解。按最差工况压降、温升、DFM 数量、改动记录数和有证据的 PDN 峰值形成 Pareto 前沿。优先选择全部工况电热达标、DFM 更少、归一化电热峰值更低的方案。搜索只覆盖预算内生成的候选。
4. 重新解析原板与保存后的 PCB，在 0.1 至 100 MHz 从 301 点开始自适应扫频。估算走线及孔壁互感、频变损耗、去耦 ESR/ESL 和相邻平面电容，连通铜面按等势处理。四层板示例显式指定 F1.2 的参考地 J1.B1A12。目标阻抗按 5% 电压纹波、半负载电流阶跃计算。

在工程 JSON 中可选配 `optimization`。默认最多 8 个全工况候选、3 个工作线程。默认工况覆盖标称、负载电流和外加热功率增加 10% 且铜厚减小 10% 和线宽减小 0.5 mil、线宽增加 0.5 mil。这些是假设值，具体工程应采用实际制造公差和负载。指定 `corners` 会替换默认附加工况，标称工况总是保留。详见[四层板配置](physpcb.case5.json)。

### 多保真度搜索

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --search hybrid --no-verify-cli --strict --out tmp_out/demo-hybrid
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --experience tmp_out/demo-hybrid/experience.json --strict --out tmp_out/demo-official
```

也可用工程配置 `"optimization":{"max_candidates":8,"max_rounds":3,"exploration":{"method":"hybrid","seed":15,"screen_factor":4,"promotion_factor":2}}`，或 MCP 工具 `heal_pcb` 的 `optimize=true`、`search`、`experience_paths`。支持 `bayesian`、`nsga2` 和 `hybrid`。不指定时保留原搜索方式。已有输出目录不会被覆盖。

1. 等温直流粗筛生成压降先验。用代理模型估计收益与失败概率，按可行性加权的期望改进安排复算。NSGA-II 按非支配层级和拥挤距离选取父代并生成新候选。
2. 标称工况做自适应电热和 PDN 复算。前两级的估计值只参与排序。历史经验只复用相似网络的相对宽度和数量等策略，所有修改仍受当前锁区和拓扑约束。
3. 重新解析各晋级文件，按同一最终精度复验全部工况与公差抽样。只允许全量验证的候选进入 Pareto 前沿。默认再对选中工程执行官方保存、重开和复验。失败概率仅用于调度，签核以 `delivery.signed_off` 为准。

### 公差抽样

```bash
physpcb optimize cases/case3_narrow_corridor_rollback/project --config docs/physpcb.sampling.json --out tmp_out/sample100 --no-verify-cli --strict
```

[抽样配置](physpcb.sampling.json)中 `optimization.sampling.method` 可选 `latin_hypercube` 或 `monte_carlo`。使用独立均匀分布区间，允许 `width_delta_mil`、`copper_scale`、`current_scale`、`heat_scale` 和 `ambient_delta_c`。所有候选使用相同种子和样本。P95、P99 仅统计抽样部分。Monte Carlo 给出二项通过率和顺序统计量的 95% 区间，样本无法支持的尾界留空。分层样本只给描述统计，不能当作实物良率。未收敛样本阻止交付。

## 查看交付结果

`physpcb optimize` 默认在独立目录重铺铜、保存、复算原有工况和抽样、重新打开并执行官方 DRC。只有文件、PCB UUID、锁区、拓扑、格式、物理检查与两次 DRC 均通过才会得到 `delivery.signed_off=true`。官方工具缺失或验证失败会返回非零，离线候选仍可查看。显式使用 `--no-verify-cli --strict` 可仅检查离线交付条件。

工作台可启动优化，MCP 使用 `heal_pcb` 的 `optimize=true`、`project_path`、`output_dir`、`config_path`。关闭自动复验使用 `verify_cli=false`。优化器创建 `original/`、`candidates/`、`best/` 独立沙盒。官方保存另用 `official_saved/`，最终目录见 `best_project`。打开 `optimization.html` 对比方案，`optimization.json` 提供原始数据。已有输出目录会受到保护。

| 结果 | 含义 |
| --- | --- |
| `IMPROVED` | 选中了优于原板的方案，仍需检查剩余 DFM、阻抗和 PDN 目标 |
| `UNCHANGED` | 保留原板，未找到更优且符合约束的候选 |
| `UNVERIFIED` | 必需的工况或 PDN 证据不足，CLI 退出码为 1 |

原板具有可验证的 PDN 时，任一工况目标比恶化或丢失依据会淘汰候选。`require_pdn=true` 要求原板具备 PDN 证据。查看 `pdn.meets_target` 确认是否达到阻抗和阶跃目标，`all_corners_within_limits` 仅描述电源压降、温升和已配置的覆铜检查。

- `physpcb optimize ... --strict` 在离线交付检查未通过时退出 1。查看 `delivery.checks` 与 `delivery.failed` 可区分电热、元件、DFM、阻抗、拓扑和必需的 PDN 证据。未要求且缺少基线的 PDN 检查为 `null`。

| 问题 | 查看位置 | 处理方式 |
| --- | --- | --- |
| 标称温升与报告值不同 | `verified_corners` | 比对同一个工况和热模型。报告可汇总最差工况，三维回放采用标称工况。 |
| 工程改进却未签核 | `delivery.failed`、`official.reason` | 先排查离线指标，再查本机 CLI、保存前后文件变化和两次 DRC。 |
| 电源分析未验证 | `solver_diagnostics` 的 `code`、`reason` | 核对网名、焊盘、板号、回流和网格预算。不可把缺失值当作零压降或零温升。 |
| 交流损耗为零 | `pdn_model.spectrum` 和波形的 `spectrum_scale` | 检查工作频谱与相位。阻抗测试激励不会给板加热。 |

### 直接修复与证书验真

以下命令演示 `heal` 的事务回滚和文件验真。证书校验检查绑定的 PCB 文件，官方 DRC 状态须另外查看。

```bash
physpcb heal cases/case3_narrow_corridor_rollback/project --config docs/physpcb.case3.json --out tmp_out/demo --probe-rollback
physpcb verify-cert tmp_out/demo/signoff-certificate.json --epcb2 tmp_out/demo/healed_project/pcb/PCB1.epcb2
```

## 物理模型与收敛

含覆铜、静态铜区或指定热源的电源网络自动进入电热耦合求解。走线按一维支路建模，覆铜按层划分二维有限体积。与覆铜重叠的同层直线段并入铜面，避免同一块铜重复导电。孔壁按相邻铜层中心距逐段加入同一矩阵。孔环和焊盘按实际相交面积分配电流，铜颈、挖空边界和小焊盘局部加密。原生覆铜支持带符号圆弧、热焊盘连接和多重挖空。

| 检查 | 默认验收条件 |
| --- | --- |
| 网格 | 至少两级不同数量的网格，步长逐次减半。最大压降变化 ≤ 2%，峰值温升变化 ≤ 3%，默认最多 3 级、每级合计 60,000 个铜面单元 |
| 电热反馈 | 按温度更新铜电阻，再由焦耳热和负载耗散更新温度。集总模型最大温度变化 < 0.1 °C，分层模型 < 0.01 °C，最多 40 次 |
| 守恒 | 最大节点电流残差与总供电电流之比 ≤ 10⁻⁶，输入电功与焦耳热相对偏差 ≤ 0.5%，热平衡相对偏差 ≤ 1% |

端点缺铜、铜岛断开、超出预算或守恒失败时，结果标为未验证并阻止放行。CLI、MCP、工作台、评测 Trace 和证书使用 `solver_diagnostics`。纯走线与覆铜共用同一电热迭代，走线按 45° 扩散、孔壁按柱面扩散近似。外加热为零时同样求解稳态温升。IPC 等效温升独立用于载流筛查。

**模型范围**　默认环境 25 °C，铜热导率 385 W/(m·K)，基材热导率 0.30 W/(m·K)，双面各按 14 W/(m²·K) 对流。双层板默认使用集总基板模型，无板框的校核试片固定供电端温度。显式请求分层求解需要有效板框。温升未包含完整三维封装、机箱气流或实测校准。

采用同网同层铜宽包络消除共线走线的重复电导。重复、反向、部分重合以及完全被宽线包住的窄线按实际覆盖处理。部分相交的非共线走线仍采用接触图近似。

## 铜几何与拓扑保护

每轮修复前后，系统按层建立实际铜箔接触图。走线、焊盘、孔环、静态铜区和已铺铜区共用同一套几何。A* 经过原有分支接点，在两个采样点之间检查整段路径。事务会拦截原有连接丢失、新增异网接触和新增的未验证铜几何。请求官方保存复验时，系统还会用保存后的文件重新建图，比对修复候选与原板。

HTML 报告的「原板与交付板的拓扑差异」展示接点数、连通分量、已消除的异网接触、回滚原因与验证范围。证书和 JSON 结果使用 `topology` 字段。保留原有拓扑表示已建模的原始连接仍可达，原板已有断路可能继续存在。未铺铜轮廓、无法准确解码的弧形铜区和跨层范围不明的过孔列为未验证。

过孔电阻按铜层中心距分段累计。缺少物理层距时使用插值或按板厚均分，并标记 `layer_depths_estimated`。覆铜电热模型在选定层上划分网格，通过走线与孔壁的电热支路连接其他层。无法解析的网格接触保留为未验证。

运行 `pytest -q tests/test_topology_protection.py tests/test_copper_dfm_return.py tests/test_multilayer_conduction.py tests/test_tx_model_parity.py` 可复现拓扑、物理层与事务一致性回归。

## 独立验证

独立对照依赖 `pip install -e ".[dev]"` 和 ngspice 命令行程序。可设置 `PHYSPCB_NGSPICE` 指向其可执行文件。缺少引擎时 SPICE 验证退出非零。见[验证记录](multiphysics-validation.json)。

```bash
python scripts/validate_multiphysics.py
python scripts/validate_thermal.py
python scripts/validate_spice.py
python -m pytest -v -k "not test_live_cli"
physpcb eval --cases cases --baseline-only --strict --matrix-out tmp_out/ci_matrix.md --runs tmp_out/ci_runs
```

在 20 °C、3 A 等温条件下，用独立 scikit-fem 三角网格复算矩形和缩颈铜片，用方阻公式和环形截面积分别校核矩形铜片与四层孔壁。详见[逐级网格和误差数据](multiphysics-validation.json)及[事实账本](FACTS.md)。该对照覆盖直流压降，未验证实板绝对温度。

三维热传导的独立校核使用受控几何上的四面体 FEM。ngspice 对照采用关闭趋肤、邻近与介质损耗的合成等效电路。两者的验证范围、误差和实板模型结果见[事实账本](FACTS.md)。已安装嘉立创 EDA 专业版 CLI 时，可另行运行 `python -m pytest -v -k test_live_cli` 检查官方复验流程。
