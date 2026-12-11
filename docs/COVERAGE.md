# PhysPCB-Agent 能力覆盖与诚实工程边界（`COVERAGE`）

> 借鉴形式化硬件验证工程规范：**能算出来的用确定性数学与官方 CLI 算死，算不出来的绝不靠大模型拍脑袋编造，明确留给人工签核。**

| 档位 | 能力维度 | 具体覆盖范围 | 物理/技术依据与代码位置 |
| :---: | :--- | :--- | :--- |
| 🟢 **确定性证明** | `.eprj3`/`.epcb2` V3 格式合法性 | 多 `DOCHEAD` 折叠、递增 `ticket`、`|\n` 追加事务与 $O(1)$ 回滚 | 本机 `lceda-pro format validate` 字节级零错误校验（[tx_engine.py](../src/physpcb/tx_engine.py)） |
| 🟢 **确定性证明** | 机械约束锁与不可动器件保护 | 定位孔、指定接插件/器件 `(x, y, angle)` 位移严格 `= 0.00 mm` | 事务前后快照欧氏距离门禁，违例即 $O(1)$ 回滚（[tx_engine.py](../src/physpcb/tx_engine.py)） |
| 🟢 **确定性证明** | 2.5D 压降、4 层内电层、覆铜跨桥与瞬态热 PDE | 走线/过孔节点导纳矩阵 $G\cdot V=I$、多层内电层扩散电阻桥接；**2.5D 混合节点-有限差分（Hybrid Nodal-FDM）覆铜跨桥 PDE** + **Crank-Nicolson 2D 瞬态脉冲热 PDE** | `scipy.sparse.linalg.spsolve`/`splu` + `20/20` 解析/场解/3D回流与 9 类变异自证（含跨桥缩颈 `-58.0%` 与脉冲温升曲线）（[ir_drop.py](../src/physpcb/physics/ir_drop.py)、[pour_fdm.py](../src/physpcb/physics/pour_fdm.py)） |
| 🟢 **确定性证明** | 第一性原理 2D 截面静电场解与蚀刻公差预算 | 2D 非均匀网格变介电常数拉普拉斯 FVM（无经验系数）交叉校验微带/带状线/CPWG/奇偶模差分；16 套嘉立创叠层 `±0.02mm` 蚀刻灵敏度 | `ANA_09` / `ANA_10`（场解偏差 `0.59%–1.95%`），集成至 MCP `solve_2d_field_impedance` / `analyze_etch_tolerance`（[field_2d_em.py](../src/physpcb/physics/field_2d_em.py)、[impedance.py](../src/physpcb/physics/impedance.py)） |
| 🟢 **确定性证明** | PEEC 频域 PDN 阻抗谱与反谐振抑制对比 | FastHenry2 风格 Grover 矩形走线自感 + 过孔柱电感 + 10 kHz–500 MHz 多电容并行 RLC + 优化前后双曲线 Bode 对比（dB 压低量化） | 解析双电容反谐振频率误差 `< 1.3%`（`ANA_07`），集成至 MCP `analyze_pdn_impedance`、报告与 `physpcb ui`（[pdn_peec.py](../src/physpcb/physics/pdn_peec.py)） |
| 🟢 **确定性证明** | 奇偶模平行串扰、趋肤深度与 PNS 45° 局部推挤 | 奇偶模互易 $\sqrt{Z_{\text{even}}Z_{\text{odd}}}=Z_0$、NEXT/FEXT、100MHz 趋肤与 1GHz 插损 + **KiCad PNS 风格 45° 局部推挤避让（严保起止端点连通）** | `ANA_08` / `MUT_07` / `MUT_08` 闭环自证（串扰推离至 `< -24 dB` 且 0 碰撞），集成至 MCP `analyze_crosstalk_si`（[crosstalk_si.py](../src/physpcb/physics/crosstalk_si.py)、[operators.py](../src/physpcb/operators.py)） |
| 🟢 **确定性证明** | 3D 过孔缝合地孤岛、测地回流与洋葱皮微创差异 | 多层地平面 3D 过孔缝合连通分量检出悬空孤岛（`GND_FLOATING_ISLAND`）、8 邻域 C 形割槽 Dijkstra 测地回流路径与电感增量、改版前后洋葱皮原铜未动占比与显微放大 | `ANA_11` / `MUT_09` 闭环自证（2.21× 绕行路径 / `93.6%` 原铜未动实测）（[loop_return.py](../src/physpcb/physics/loop_return.py)、[diff_visual.py](../src/physpcb/diff_visual.py)） |
| 🟢 **确定性证明** | 3D 机械限高包络与外壳 Keepout 干涉 | 基于 `3D Model Title` 与器件旋转封装计算顶/底层 Z 向包络及精确干涉体积（`mm³`） | 纯 Python Shapely 2D 交集 × 越限高度精确积分，已集成至 MCP `check_3d_clearance`（[mech_3d.py](../src/physpcb/physics/mech_3d.py)） |
| 🟢 **确定性证明** | 异网间距、`FILL` 避障、IPC-2221B 高压域与板边 | Shapely `STRtree` 全板几何核验（含静态铜填充区 `FILL` 解析、全钻孔 `Hole vs Hole`、铺铜 SMD 焊盘呼吸走廊、24V/48V/220V IPC-2221B 高压间距）+ PNS 推挤 / 45° A* + 官方 CLI DRC | 离线几何与本机 `eda.pcb_Drc.checkDetailed` 8/8 全 0 误差双口径互验（[dfm_geom.py](../src/physpcb/physics/dfm_geom.py)、[operators.py](../src/physpcb/operators.py)、[lceda_bridge.py](../src/physpcb/lceda_bridge.py)） |
| 🟢 **确定性证明** | 物理极限无解硬锁拦截 | 超出 IPC-2152 载流上限且同时锁死加宽/换层时 0 字节拒止 | 返回 `REJECTED_INFEASIBLE` + SHA-256 不变 + 3 套工程折中（[ir_drop.py](../src/physpcb/physics/ir_drop.py)） |
| 🟢 **确定性证明** | 签核证书防篡改与证据溯源 | 输入/输出 `.epcb2` SHA-256、事务日志哈希链、证书自签摘要 | `physpcb verify-cert` 独立离线验真（[certificate.py](../src/physpcb/certificate.py)） |
| 🟡 **模型近似 / 需人工复核** | 稳态铜箔温升估算 | IPC-2152 经验公式 + 2D 稳态热传导 PDE（自由对流 $h=14\text{ W/m}^2\text{K}$） | 未计入密闭金属外壳风道或外置散热器，真实结温 $T_j$ 需实板热成像复核 |
| 🟡 **模型近似 / 需人工复核** | 受控阻抗计算（外层微带 + 内层带状线） | 嘉立创真实板厂叠层 + Hammerstad-Jensen 微带 / **IPC-2141 内层带状线**与边缘耦合差分模型 | 准静态模型精度约 ±3–5%，极高频（> 5 GHz）或复杂过孔反焊盘需 3D 场解/TDR 实测 |
| 🟡 **模型近似 / 需人工复核** | `.esch2` 自动推导负载电流 | 常见芯片规则表 + 限流电阻欧姆定律反算（显式标明置信度与公式） | 非标/未知 IC 仍推荐在 `case_spec.json` 显式给定峰值工况电流 |
| 🔴 **明确非目标（不做）** | 全板从零自动布局布线 | 不做替代资深 Layout 工程师的全板大挪移（遵循最小扰动精修原则） | 与官方从零生成 Demo 及社区画板 Agent 互补，定位为其下游物理精修与签核闭环 |
| 🔴 **明确非目标（不做）** | 3D 全波电磁仿真 / IBIS-AMI 眼图 | 不试图在纯 Python 中替代 HFSS / SIwave 全波 3D 求解器 | 签核证书 `human_signoff_required` 中显式保留给硬件工程师实测确认 |
