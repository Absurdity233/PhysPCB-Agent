# 实板物理标定与误差对照

版本：`1.8.0`。本文件严格区分**公开实板测量数据**与 **PhysPCB-Agent 求解器未调参预测结果**，用于量化工程误差与模型适用边界。

## 一、高频微带线阻抗、有效介电常数与插损（嘉立创 1.6 mm FR-4 实板 + R&S ZVA VNA）

- 实测来源：`ZiadHatab/SMA-PCB-mTRL-kit`（commit `031c6947e991`），JLCPCB 2-layer 1.6 mm FR-4 (1 oz / 35 um Cu)，Rohde & Schwarz ZVA VNA (100 MHz - 20 GHz, multiline TRL)。
- Touchstone 原始文件 SHA-256 已固定并复核。

### 1.1 特征阻抗（`JLC02161H-2L`, `ε_r = 4.5`）

| 试样 | 线宽 mm | 标称目标 Ω | 解析解 Ω | 解析偏差 | 2D FVM 场解 Ω | 2D 场解偏差 |
|---|---:|---:|---:|---:|---:|---:|
| matched_50ohm | 2.94 | 50.0 | 50.05 | +0.10% | 49.95 | -0.10% |
| stepped_90ohm | 0.88 | 90.0 | 88.57 | -1.59% | 88.76 | -1.38% |

### 1.2 有效介电常数与高频插损（W = 2.94 mm, 50 Ω 线）

| 频点 GHz | VNA 实测 ε_eff | 2D FVM ε_eff | ε_eff 偏差 | VNA 实测插损 dB/cm | 仿真插损 dB/cm | 插损偏差 |
|---:|---:|---:|---:|---:|---:|---:|
| 1.0 | 3.527 | 3.344 | -5.19% | 0.0437 | 0.0404 | -7.57% |
| 2.0 | 3.428 | 3.344 | -2.45% | 0.0649 | 0.0768 | +18.29% |
| 3.0 | 3.675 | 3.344 | -9.01% | 0.1099 | 0.1125 | +2.35% |
| 5.0 | 3.529 | 3.344 | -5.24% | 0.1656 | 0.1830 | +10.53% |

> 误差归因：2D FVM predicts bare microstrip er_eff ~5% below VNA because real JLCPCB boards carry liquid photoimageable solder mask (er~3.5-4.0) and glass-weave er~4.6.

## 二、四层电源板稳态红外测温（FLIR T640 实测）

- 实测来源：Zhang, Y. & Chen, L. (2024). PLOS ONE 19(9): e0310237（DOI: `10.1371/journal.pone.0310237`），FLIR T640 IR thermal camera + RIGOL DP832 + GDS-2202E。
- 实板条件：四层 FR-4 `29 mm × 40 mm`、`1.6 mm` 厚、自然对流 `h = 10.0 W/(m²·K)`、环境温度 `10.2 °C`、`LMZ20501SIL (θ_JB = 9.4 K/W)`。

| 工况 | 功耗 W | FLIR 实测温度 °C | 实测温升 °C | 仿真结温 °C | 仿真温升 °C | 温差 °C | 温升相对误差 |
|---|---:|---:|---:|---:|---:|---:|---:|
| Load_A_0.216W | 0.216 | 27.7 | 17.5 | 25.66 | 15.46 | -2.04 | -11.64% |
| Load_B_0.360W | 0.360 | 39.2 | 29.0 | 35.97 | 25.77 | -3.23 | -11.13% |

- 功率-温升线性斜率比（Load B / Load A）：实测 `1.657`，仿真 `1.667`（偏差 `+0.59%`）。
> 误差归因：Simulated rise is ~11% lower than FLIR T640 because the test board's partial inner fills and insulating 8.6 mm nylon mounting post reduce effective spreading and underside convection relative to full-plane coupons.

## 三、双层孤立走线与单过孔大电流热电偶测温及直流压降（Brooks & Adam 2019 Table 2）

- 实测来源：Brooks, D. & Adam, J. (2019). Vias Are Cooler Than We Think. Signal Integrity Journal, Table 2（`https://www.signalintegrityjournal.com/articles/1459-vias-are-cooler-than-we-think`）。
- 实板条件：双层 `1.6 mm` FR-4、1 oz 铜、总长 `3.0 in` 顶/底层走线经单个 `10 mil` 过孔连接，室温约 `22.0 °C`。

| 工况 | 实测走线 °C | 实测过孔 °C | 仿真峰值 °C | 温升误差 | 偏保守 | 实测温下直流压降 mV | IEC 60028 参考 mV | 压降偏差 |
|---|---:|---:|---:|---:|:---:|---:|---:|---:|
| 27mil_4.75A | 66.0 | 64.5 | 103.6 | +85.4% | 是 | 319.73 | 317.51 | +0.70% |
| 27mil_6.65A | 114.0 | 109.0 | 228.7 | +124.7% | 是 | 519.14 | 515.52 | +0.70% |
| 200mil_4.75A | 30.5 | 31.5 | 32.9 | +28.5% | 是 | 47.80 | 45.83 | +4.31% |
| 200mil_8.55A | 40.5 | 44.5 | 60.4 | +107.5% | 是 | 89.29 | 85.60 | +4.31% |

> 适用边界与误差归因：DC resistance/voltage drop matches IEC 60028 copper + via barrel physics within 5%. On isolated high-current narrow traces (27 mil at 4.75-6.65 A), the constant-HTC linear thermal model systematically over-predicts temperature rise (conservative safety bias) because it omits nonlinear natural convection (h ~ dT^0.25), radiative T^4 cooling, and axial heat sinking into laboratory power leads.

## 四、标定结论与复现命令

| 标定域 | 核心误差指标 | 工程结论 |
|---|---|---|
| 嘉立创 FR-4 微带线 VNA（阻抗 / ε_eff / 插损） | 阻抗最大偏差 `1.59%`，ε_eff 最大偏差 `9.01%`，1–5 GHz 平均插损偏差 `9.69%` | 满足工程精度 |
| 四层电源板 FLIR T640 稳态测温 | 温升最大误差 `11.64%`（`3.23 °C`），负载线性度偏差 `+0.59%` | 满足工程精度 |
| 孤立走线+过孔直流压降与热电偶 | 直流压降最大偏差 `4.31%`；宽线低ΔT偏差 `+2.42 °C`；高ΔT窄线呈偏保守高估 | 直流精确，热模型偏保守安全 |

```powershell
python scripts/validate_physical_calibration.py --out docs/physical-calibration.json --md docs/CALIBRATION.md
```
