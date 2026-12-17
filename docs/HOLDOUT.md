# 陌生真实 PCB 留出评测（Holdout Suite）

> 本评测用于检验 `PhysPCB-Agent` 在**未参与开发、未参与经验库构建的陌生真实开源嘉立创专业版工程**上的离线表现与拒止边界。所有工程按上游 commit 与文件 SHA-256 冻结，配置经哈希锁定，经验检索强制关闭（`memory_sha256 = []`），未请求官方 DRC（`signed_off = false`、`official_drc = "not_requested"`）。

---

## 一、 评测协议与防作弊审计

1. **上游冻结与零漂移校验**：`docs/holdout/manifest.json` 固定 6 块开源真实 PCB 的 GitHub 仓库、commit、目标 `.epcb2` 路径、PCB UUID、逐文件 SHA-256、全部电源/回流焊盘审计坐标以及冻结配置摘要 `config_sha256`。`scripts/holdout_bench.py` 在运行前后两次执行 `preflight()`，任何文件、焊盘或配置改动都会立即中止。
2. **零经验泄漏（Zero-Experience）**：6 份冻结配置（`docs/holdout/*.json`）均禁止配置 `experience`；`audit_run()` 强断言 `memory_sha256 == []`、不存在 `experience_transfer` 字段、所有方法臂 `provider is None` 且无外部检索记录。
3. **缺配置硬拦截负对照（4/4）**：每块板在正式评测前均执行 4 项负对照突变（缺失供电端 `source`、空负载 `loads`、缺失正向负载电流 `load_current`、缺失回流端 `return`），全部必须抛出 `ValueError` 并返回 `signed_off=False`。
4. **配对多种子与三类结果边界**：统一采用配对种子 `[17, 29, 41]`，在相同工况、预算和候选复算协议下比较 `rules`、`hybrid`、`bayesian`、`nsga2`、`autonomous` 五种方法，并将每轮结果严格归类为：
   - `OFFLINE_PASS`：全工况物理解验通过且无任何必检违规；
   - `REJECTED`：物理求解已验证，但因残余 DFM、阻抗、回流或 PDN 违规被统一门禁拦截；
   - `PHYSICS_UNVERIFIED`：前端几何/端点无法证实电气连通（例如自定义封装异形焊盘导致 `POWER_SOURCE_UNRESOLVED`），求解器 fail-closed 拒算且拒绝放行。

---

## 二、 6 块陌生真实 PCB 清单（6 种供电拓扑）

| 留出板 | 上游来源（固定 commit） | PCB 文件 / UUID | 供电拓扑 | 目标网络 | PCB SHA-256（前 16 位） | 配置 SHA-256（前 16 位） |
| :--- | :--- | :--- | :--- | :--- | :---: | :---: |
| `buck` | `jzwsbdem/Balance-Car@d7c75b35` | `pcb/BUCK.epcb2` / `75cf4cc4090d74a8` | `dual_layer_switch_pours`（双层开关覆铜） | `$1N24` | `b974734f40ae5fe1` | `8cb5629019ea57dd` |
| `example_car` | `jzwsbdem/Balance-Car@d7c75b35` | `pcb/Example.epcb2` / `945b5a383cb3f4ec` | `multi_load_star_no_pour`（无铺铜五负载星形干路） | `3V3` | `cef4d52163883f0c` | `6d3fb39a7e9e82cc` |
| `envmon` | `WXFffff666/envmon@ccb7ccaa` | `pcb/PCB-EnvMon.epcb2` / `4c58b10297fd4f24` | `five_load_tree`（五负载树形供电） | `3V3` | `e826dc7a70a6ab35` | `12bdd173cd5e8444` |
| `rs485` | `gjjjjjjjjjy/easyboard@fc205a16` | `pcb/PCB1.epcb2` / `17a30f08fbe9bbd7` | `trace_and_static_fills`（走线+静态铜区+PDN 约束） | `3V3` | `36742cc0f4700fbc` | `9666cb29c2e32139` |
| `tilink` | `zyf722/ti-link@fcf133a2` | `pcb/PCB.epcb2` / `3a9f0e5b03feb06f` | `dual_layer_gnd_pour_usb_rail`（双层地覆铜 USB 电源轨） | `USB_VBUS5` | `8305f1c03796a3f4` | `a4c6a4be20881cb3` |
| `aht20` | `gjjjjjjjjjy/easyboard@fc205a16` | `pcb/PCB1.epcb2` / `82c5a3d0d745ea36` | `cross_layer_usb_input`（跨层 USB-C 输入负例） | `5V` | `1a148d7a1b54bfb0` | `f103db9f69ccc2f3` |

---

## 三、 历史实跑结果汇总（`v1.7.0` · 种子 `17, 29, 41` · 机器数据见 [`results-summary.json`](holdout/results-summary.json)）

当前开发版已补充异形焊盘解析。下面的归档保留当时的结果。当前 `aht20` 检查见本节表后说明。

| 留出板 | 状态类别 | 负对照拦截 | `rules` | `hybrid` | `bayesian` | `nsga2` | `autonomous` | 主要观察与拦截原因 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `buck` | `OFFLINE_PASS` | 4/4 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 原板双层开关覆铜即满足限值（中位压降 `1.18 mV`、温升 `0.15 °C`、DFM `0`），全部保留原板 `0.00 mm²` 零扰动 |
| `example_car` | `OFFLINE_PASS` | 4/4 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 呈现清晰的裕量-扰动帕累托前沿：`autonomous` 保留原板 `44.24 mV / 0 mm²`，`nsga2` 降至 `41.30 mV (+4.85 mm²)`，`hybrid` 降至 `36.76 mV (+13.78 mm²)`，`bayesian` 降至 `36.20 mV (+28.74 mm², 16 孔)` |
| `envmon` | `REJECTED` | 4/4 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | 原板存在 6 项 DFM、受控阻抗与回流违规，未清零前门禁保持拒放 |
| `rs485` | `REJECTED` | 4/4 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | `hybrid`/`bayesian`/`nsga2` 将 DFM 由 `6 → 0` 且压降由 `1.29 → 0.91 mV`，但严格 PDN 门禁比值仍为 `2.35×` 目标阻抗，诚实拒放 |
| `tilink` | `REJECTED` | 4/4 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | `hybrid`/`bayesian`/`nsga2` 将压降由 `21.91 → 20.77 mV`、DFM 由 `2 → 1`，但剩余 1 项 DFM、阻抗与 `4.92×` PDN 阻断放行 |
| `aht20` | `PHYSICS_UNVERIFIED` | 4/4 | 0/3 | 0/3 | 0/3 | 0/3 | 0/3 | USB-C 源端焊盘几何无法证实连通（`POWER_SOURCE_UNRESOLVED`），全臂 fail-closed 拒绝给出虚假压降或放行 |

---

### 当前开发版的 USB-C 输入检查

`aht20` 的 J1.A4B9 使用 `POLYGON` 铜轮廓。解析器在封装局部坐标系还原闭合线、圆弧和孔洞，应用镜像与旋转，再用实际铜面检查接触和间距。单个焊盘的多个独立铜岛、未闭合或自交的路径，以及带特殊分层定义的轮廓均不作为已验证的电源接点。

按原配置对原板从 J1.A4B9 到 U2.3 的 30 mA 负载复算，`nominal`、`peak_thin`、`wide` 的模型压降分别约为 0.495、0.609、0.483 mV，DFM 违规分别为 14、22、14 项。规则基线处理压焊盘的丝印后，最差工况仍有 9 项违规，离线门禁拒绝放行。[联合修复](DFM_REPAIR.md)处理了薄线、冗余折返和文字排布，三工况 DFM 均降为 0。[发布审计](RELEASE_AUDIT.md)还会在内存中移除源焊盘轮廓，确认求解器返回 `POWER_SOURCE_UNRESOLVED`。

该板已用于调试解析器和修复算子，后续按固定回归样例使用。评测保留原有上游版本、配置、种子和门禁，不能用这一轮结果推断全新板的成功率。

### envmon 回流与阻抗回归

后续开发使用了 `envmon`，现列为定向回归板。早期[共享回流缝合](SHARED_RETURN.md)用 7 个地孔解决必检回流问题，原地调宽仍无法满足 USB 阻抗要求。后续[协同重布线](PAIR_ROUTING.md)沿用原配置，新增 9 个地孔并通过三工况交付判定与两次官方 DRC。局部截面与参考地仍有风险。历史六板归档保持原样，这次结果不计入盲测通过率。

## 四、 `example_car` 多负载星形供电帕累托实测明细

| 方法 | 达标次数 | 选中候选（3 种子） | 中位最差压降 (mV) | 中位最大温升 (°C) | 中位改铜面积 (mm²) | 中位过孔变动 | 最差 DFM |
| :--- | :---: | :--- | ---: | ---: | ---: | ---: | :---: |
| `rules` | 3/3 | 基线 | 44.24 | 1.51 | 0.00 | 0 | 0 |
| `autonomous` | 3/3 | `original` ×3 | 44.24 | 1.51 | 0.00 | 0 | 0 |
| `nsga2` | 3/3 | `c08` ×3 | 41.30 | 1.33 | 4.85 | 0 | 0 |
| `hybrid` | 3/3 | `c12, c08, c12` | 36.76 | 1.17 | 13.78 | 0 | 0 |
| `bayesian` | 3/3 | `c09` ×3 | 36.20 | 1.08 | 28.74 | 16 | 0 |

---

## 五、 一键复现与回归验收

历史评测冻结了检出后的文件字节。`buck`、`example_car`、`envmon`、`rs485` 和 `tilink` 的上游文本使用 LF，冻结副本使用 CRLF。下载器只对清单显式声明 `checkout_eol=crlf` 的项目执行 LF 到 CRLF 转换，并拒绝包含 CR 或空字节的上游内容。`aht20` 按原始字节处理。每个文件必须匹配冻结的 SHA-256，整板全部匹配后才发布输入目录。通过 `--sources` 提供的本地工程始终按原字节读取。

`--resume` 会核对完整种子的文件、源 PCB 和该种子实际生效的配置。上一次尚未启动的板从头运行，下载中断且没有完整输入目录的板会重新下载。使用本地缓存时缺少源文件会报错。

```powershell
# 从固定上游 commit 拉取并离线复跑全部 6 块留出板（每块 3 种子 × 5 方法）
python scripts/holdout_bench.py --out tmp_out/holdout-repro

# 若已提前缓存上游源码目录，可离线复跑单板或断点续跑
python scripts/holdout_bench.py --out tmp_out/holdout-repro --sources tmp_out/holdout-v18/sources --resume

# 校验 manifest、冻结配置哈希、4/4 缺配置硬拦截、零经验审计与汇总文件一致性
pytest -v tests/test_holdout_benchmark.py
```
