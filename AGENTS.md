# AGENTS.md — AI Agent 协作与工程契约地图

本文件面向任何进入本仓库的 AI Coding Agent（Claude Code / Cursor / Trae / Codex / Google Antigravity / 嘉立创专用 Agent）。

## 1. 快速导航（源码地图）

| 职责 | 核心模块 | 关键入口 |
| :--- | :--- | :--- |
| V3 解析与多段折叠 | `src/physpcb/parser.py` | `parse_epcb2()` |
| Append-Only 事务与 $O(1)$ 回滚 | `src/physpcb/tx_engine.py` | `HardwareTransactionManager` |
| 本机 JLCEDA Pro CLI 桥接 | `src/physpcb/lceda_bridge.py` | `LcedaBridge.verify_and_render_with_cli()` |
| 5 大物理与工艺引擎 | `src/physpcb/physics/` | `ir_drop.py` / `pour_fdm.py` / `impedance.py` / `loop_return.py` / `dfm_geom.py` / `astar_router.py` |
| `.esch2` 原理图负载推导 | `src/physpcb/schematic.py` | `infer_power_loads_from_project()` |
| Tier 1–3 物理修复算子 | `src/physpcb/operators.py` | `op_widen_trace_in_corridor` / `op_add_parallel_layer_shunt` / `op_tune_impedance_width` / `op_local_astar_reroute` 等 |
| Multi-Agent 自愈与 14 厂评测 | `src/physpcb/agent/` | `runtime.py` / `providers.py` / `evaluator.py` |
| 自检、变异自证与签核证书 | `src/physpcb/selftest.py`, `certificate.py` | `physpcb selftest` / `physpcb verify-cert` |
| 三视图报告、MCP 与 CLI | `src/physpcb/report.py`, `mcp_server.py`, `cli.py` | `physpcb` CLI / `physpcb mcp` |

## 2. 必须遵守的 5 条工程铁律

1. **绝不直接改原工程**：所有写操作必须在 `HardwareTransactionManager.create_sandbox()` 创建的沙盒中执行，且沙盒文件夹名须与内部 `.eprj3` 文件名一致。
2. **严格遵守 V3 `|\n` 记录分隔规范**：写入后必须通过 `lceda-pro format validate`（`0 ERROR`）。
3. **禁止捏造或手改统计数字**：所有项目统计数字由 `python scripts/build_showcase_and_facts.py` 实跑生成到 `docs/FACTS.md`。
4. **API Key 零泄露**：所有大模型 API Key 仅从环境变量读取，严禁写入代码、配置、Trace 或日志。
5. **改代码必跑全量验证**：提交前须通过 `pytest -v` 与 `physpcb selftest`。
