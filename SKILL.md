---
name: physpcb-agent
description: >-
  Physics-aware PCB self-healing and transactional verification agent for JLCEDA Pro
  (.eprj3 + lceda-pro CLI). Runs 2D nodal IR-Drop & IPC-2152 thermal analysis,
  2D irregular copper-pour FDM current-crowding PDE, JLCPCB stackup controlled
  impedance (Hammerstad-Jensen 50/90/100/120 Ohm), decoupling loop & split-plane
  return checks, 45-degree A* obstacle-aware micro-routing, and O(1) append-only
  rollback repairs verified by official `lceda-pro format validate` and `PCB_Drc.checkDetailed`.
  Trigger on: "physpcb", "铜场智修", "IR-Drop", "PCB物理自愈", "压降热力图",
  "嘉立创阻抗修正", "铜皮缩颈", "eprj3精修", "PCB DFM自动修复".
---

# PhysPCB-Agent（铜场智修）Agent Skill

This skill equips any Agent Skills-compatible coding assistant (Claude Code, Cursor,
Trae, Codex, Google Antigravity, or JLCEDA Dedicated Agent) to analyze and safely
self-heal JLCEDA Pro `.eprj3` PCB projects without breaking locked mounting holes
or connectors.

## Capabilities

1. **Deterministic 9-Engine Physics, EM & Thermal Audit**:
   - `physpcb inspect <project_dir>`: Parse V3 `.eprj3` (`.epcb2` + `.esch2`), stackup thickness, copper weight, and auditable schematic load current derivations.
   - `physpcb analyze <project_dir> --net <NET> --load-a <AMPS> --stackup JLC04161H-7628`: Solve 2D/4-layer IR-Drop, IPC-2152 steady & Crank-Nicolson 2D transient pulse thermal PDE, 2.5D irregular pour FDM crowding, first-principles 2D cross-section Laplace FVM electrostatic impedance, PEEC frequency-domain PDN anti-resonance impedance (10 kHz–500 MHz), odd/even-mode crosstalk (NEXT/FEXT) + skin/FR-4 loss, 16-preset JLCPCB microstrip/stripline/CPWG impedance & ±0.02mm etch tolerance, 3D via-stitched GND floating islands & geodesic return path, IPC-2221B HV clearance, 3D keepout interference, and Shapely DFM/FILL geometry.
   - `physpcb selftest`: Run `20/20` closed-form analytical, 2D EM field, 3D return path & 9-fault mutation self-proof in seconds.
2. **Transactional Closed-Loop Healing (`O(1)` Rollback)**:
   - `physpcb heal <project_dir> --out <out_dir> --net <NET> --load-a <AMPS> [--verify-cli]`:
     Applies Tier 1–3 collision-free repair operators (corridor widening, KiCad PNS-style 45° push-and-shove corridor/crosstalk separation, via arrays, opposite-layer parallel shunt, 2.5D pour neck bridging, 45° A* obstacle reroute, impedance width retuning, silkscreen/edge cleanup, decoupling cap relocation), validates via official `lceda-pro format validate` and `PCB_Drc.checkDetailed`, and emits an offline multi-view curtain HTML report.
3. **MCP Server Mode (13 Tools)**:
   - Run `physpcb mcp` to expose 13 JSON-RPC 2.0 tools (`inspect_project`, `analyze_physics`, `analyze_pdn_impedance`, `analyze_crosstalk_si`, `solve_2d_field_impedance`, `analyze_etch_tolerance`, `check_3d_clearance`, `heal_pcb`, `validate_format`, `selftest_physics`, `verify_certificate`, `provider_status`, `doctor_cli`) downstream of any schematic/PCB generator agent. See `AGENTS.md` for full architecture routing.
4. **Cross-Vendor Benchmark**:
   - `physpcb eval --cases cases --providers <vendor1,vendor2>`: Reproduce `evals/MODEL_MATRIX.md` across 14 built-in global, domestic, and local Ollama vendors using environment-only API keys.

## Safety & Verification Rules

- Never mutate the original project directly; always operate inside a sandbox copy created by `HardwareTransactionManager.create_sandbox`.
- Never fabricate physics numbers or skip failed DRC gates; on any clearance or mechanical-lock violation (`> 0.00 mm`), rollback immediately and report exact coordinates.
- Never print, log, or write LLM API keys to disk.
