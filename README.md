# PhysPCB-Agent（铜场智修）

> **面向嘉立创 EDA 专业版（`.eprj3` + `lceda-pro` CLI）的物理场感知 PCB 自动精修与事务级原地自愈 Agent**

`#嘉立创EDA AI生态热身赛`

## 一句话定位

现有 AI 画板工具与社区开源初版工程往往能通过语法级 ERC/DRC，但板级物理质量隐患重重（大电流走线压降超标、局部温升过热、去耦环路过大、高速线跨地平面分割、丝印压焊盘）；而现有审查工具大多只读不改。

**PhysPCB-Agent（铜场智修）** 构建了 **「纯 Python 2D 物理场计算 → 多目标 Agent 决策 → `.epcb2` Append-Only 事务级原地写回 → `lceda-pro` CLI 官方重铺铜与 DRC 闭环 → 失败 $O(1)$ 自动回滚反思自愈」** 的完整闭环，既可独立运行，也可作为下游 MCP Server / Skill 接盘任意 AI 画板工具生成的初版 `.eprj3` 工程。

## 核心架构与技术亮点

1. **官方 V3 Append-Only 事务回滚引擎（`src/physpcb/tx_engine.py`）**：
   - 完整实现 EasyEDA Pro `.epcb2` 多 `DOCHEAD` 段解析与 `(type, id, ticket)` 最终一致性折叠；
   - 所有修改以合法 V3 JSON 行追加写回并保留 Checkpoint 字节游标；一旦 `format validate` / 机械约束锁（位移严格 `= 0.00 mm`）/ DRC 门禁不通过，执行 **$O(1)$ 字节截断零损回滚**。
2. **三大纯 Python 确定性物理引擎（零商业软件依赖）**：
   - **2D DC IR-Drop & IPC-2152 温升稀疏矩阵求解器**（`scipy.sparse` 解 $G \cdot V = I$，公开铜阻/孔铜/IPC-2152 常数并渲染内嵌热力 SVG）；
   - **去耦环路面积（$A_{\text{loop}}$）与参考地跨分割回流分析器**；
   - **嘉立创量产工艺 DFM & Shapely `STRtree` 空间几何内核**。
3. **三级最小扰动物理修复算子 + Self-Healer 反思自愈**：
   - Tier 1 原地走廊加宽、过孔阵列、回流缝合孔、丝印与板边修复；
   - Tier 2 **异层并联分流铜带 + 过孔阵列**（单层空间死锁触发 DRC 回滚时由 Agent 自动切换绕开）；
   - Tier 3 2-pin 去耦电容无碰撞贴靠重连。
4. **14 家全球主流模型厂商统一适配层（`src/physpcb/agent/providers.py`）**：
   - 覆盖 OpenAI、Anthropic、Google Gemini、DeepSeek、通义千问、智谱 GLM、Kimi、MiniMax、火山方舟豆包、xAI Grok、Mistral、百度千帆、讯飞星火及 Ollama 本地模型；API Key 仅从环境变量读取，永不落盘。
5. **单页离线交互式卷帘对比 HTML 报告（`src/physpcb/report.py`）**：
   - 零外部 CDN，断网秒开；支持 Before/After 热力图左右卷帘滑块对比、Agent 回滚反思时间轴与 SHA-256 密码学证据指纹。

## 快速开始

### 1. 安装（推荐 Python 3.10+）

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
```

### 2. 检测本机嘉立创 EDA CLI 与模型配置

```bash
physpcb doctor
```

### 3. 解析并运行端到端测试案例

```bash
# 解析官方真实 .eprj3 工程
physpcb inspect tests/fixtures/official_example

# 运行全套端到端回归测试（含官方 format validate、O(1) 回滚、Case 2/4/5 与 MCP 协议）
pytest -v
```

### 4. 运行自愈闭环并生成离线卷帘 HTML 报告

```bash
# 可选：配置任意厂商 API Key 启用 LLM 规划层（未配置时默认使用确定性基线规划器）
# export DEEPSEEK_API_KEY=<your_key>

physpcb heal tests/fixtures/official_example --out tmp_out/demo --net VCC --load-a 2.5
# 开启本机嘉立创 EDA 客户端实时重铺铜与官方 DRC 门禁：
physpcb heal tests/fixtures/official_example --out tmp_out/demo_cli --net VCC --load-a 2.5 --verify-cli
```

### 5. 作为 MCP Server 接入其他 AI Agent

```bash
physpcb mcp
```

## 测试案例矩阵

| 案例 | 场景类型 | 验证命令 | 预期结果 |
| :--- | :--- | :--- | :--- |
| **Test 1** | 官方 `.eprj3` 解析 + V3 校验 + $O(1)$ 回滚 | `pytest -k test_parse_official_eprj3_and_o1_rollback` | 准确解析 12 器件与 2 覆铜；追加记录通过 `lceda-pro format validate`；回滚后 SHA-256 字节级一致 |
| **Case 2** | 功率主干 IR-Drop / 温升 + 丝印 DFM 自愈 | `pytest -k test_case2_power_ir_drop_and_dfm_healing` | 压降下降 > 60%、温升下降 > 20℃、丝印压焊盘归零、锁区位移 `= 0.00 mm`、生成卷帘 HTML 报告 |
| **Case 4** | **异常 A**：窄走廊强加宽触发 DRC 回滚并换策自愈 | `pytest -k test_case4_narrow_corridor_rollback` | Round 1 `force_widen_probe` 被门禁拦截并 $O(1)$ 回滚 → 自动切换 `add_parallel_layer_shunt` 异层分流通过 0 碰撞且压降下降 > 60% |
| **Case 5** | **异常 B**：物理极限无解需求拒止 | `pytest -k test_case5_infeasible_constraint_guard` | 返回 `REJECTED_INFEASIBLE`、原工程 0 字节改动（SHA-256 不变）、输出 IPC-2152 缺口与 3 套折中方案 |
| **Live CLI** | **实机闭环**：重铺铜 + 官方 `checkDetailed` DRC + 2D 渲染图 | `pytest -k test_live_cli_closed_loop_rebuild_drc_and_render` | 驱动本机 JLCEDA Pro `4.1.128` 重建全部铜皮、官方物理/间距 DRC `1 → 0`、导出前后真实 2D PNG 并嵌入双视图卷帘 HTML 报告 |

## 文档导航

- 立项申报材料：[docs/立项目标.md](docs/立项目标.md)
- 目标验收表：[docs/目标验收表.md](docs/目标验收表.md)
- 14 家厂商评测配置：[evals/providers.yaml](evals/providers.yaml)

---

#嘉立创EDA AI生态热身赛
