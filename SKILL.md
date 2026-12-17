---
name: physpcb-agent
description: >-
  Physics-aware PCB self-healing and transactional verification agent for JLCEDA Pro
  (.eprj3 + lceda-pro CLI). Use to inspect existing layouts, solve IR drop and
  layered electrothermal feedback, evaluate PDN impedance and working spectra,
  optimize repairs across manufacturing corners, or verify saved boards.
  Trigger on: "physpcb", "铜场智修", "IR-Drop", "PCB物理自愈", "压降热力图",
  "嘉立创阻抗修正", "铜皮缩颈", "eprj3精修", "PCB DFM自动修复".
---

# PhysPCB-Agent（铜场智修）Agent Skill

This skill equips any Agent Skills-compatible coding assistant (Claude Code, Cursor,
Trae, Codex, Google Antigravity, or JLCEDA Dedicated Agent) to analyze and safely
self-heal JLCEDA Pro `.eprj3` PCB projects without breaking locked mounting holes
or connectors.

## Select the board and operating point

1. Run `physpcb inspect <project_dir> --net <NET>`. For a multi-board project, select the intended document with `--pcb-uuid <UUID>`. Check `power_pads` before assigning terminals.
2. Use the project's `physpcb.json` or pass `--config <file>` to analyze, heal, or optimize. Match the PCB UUID, supply, individual load currents, return pads, locks and limits. Resolve ambiguous terminals before editing. Project configuration takes precedence over the CLI's fallback net and current.
3. Run `physpcb analyze <project_dir> --config <file>`. Read `power_connectivity_verified`, `power_endpoints`, `solver_diagnostics` and `findings`. An unverified field has no usable pass result, even if the command exits successfully.

For layered transient analysis, set `power_spec.thermal_model.waveform`. Supply measured or design RMS tones in `power_spec.pdn_model.spectrum` for AC heating. The 1 A impedance probe adds no heat. Treat component curves and spectra in the repository's `docs/physpcb.coupled.json` as illustrative assumptions.

## Choose a repair workflow

Use a fresh output directory outside the input project. Run `physpcb doctor` to check the local EDA bridge.

| Goal | Command | Evidence |
|---|---|---|
| Apply transactional repairs | `physpcb heal <project_dir> --config <file> --out <dir> --verify-cli` | Inspect `status`, `cli_verification`, `phys-report.html` and `signoff-certificate.json`. Omitting `--verify-cli` skips official DRC. |
| Rank candidates offline | `physpcb optimize <project_dir> --config <file> --search hybrid --out <dir> --no-verify-cli --strict` | Inspect `optimization.json` and `optimization.html`. Only fully evaluated variants enter the Pareto front. Check `delivery.offline_passed`. |
| Resume a search | `physpcb optimize <project_dir> --config <file> --resume-search <previous_dir> --out <new_dir>` | Start the original run with `--checkpoint-search`. Match search method, model and verification options. Keep the entire old directory. Inspect `search_checkpoint.reused`. |
| Retry official delivery | `physpcb optimize <project_dir> --config <file> --resume-delivery <previous_dir> --out <new_dir>` | Requires a completed `delivery-checkpoint.json`. Verify the new sign-off independently. Both recovery commands accept `--checkpoint-sha256`. |
| Minimize physical changes | `physpcb optimize <project_dir> --config <file> --autonomous --out <dir> --strict` | Check `decision.outcome` and `delivery.signed_off` separately. On refusal retain the original and relay `decision.advice`. Model participation is recorded in `exploration.agent`. |
| Audit joint DFM repairs | Inspect `candidates[].dfm_repair` in `optimization.json` | Check the changed tracks, omitted stubs, labels, reroutes and width screens. A follow-up records its earlier candidate in `parameters.parent`. Use `verified_corners` and `delivery` for acceptance. |
| Review shared return vias and impedance | Inspect `candidates[].return_stitching`, `signal_tuning` and `corners[].impedance_checks` | Check per-via coverage, actual via changes, and the worst manufacturing corner. A refused design may have a diagnostic `decision.signal_review`. Only use `best_project` and `best_sha256` as signed results when `delivery.signed_off` is true. |
| Review a rerouted differential pair | Inspect the selected candidate's `pair_route` and the final `pair_review` | Report length skew, minimum gap at maximum width, out-of-target parallel sections and opposite-layer ground coverage. PCB sign-off alone cannot establish uniform impedance or USB compliance. |
| Verify the selected design | `physpcb optimize <project_dir> --config <file> --search hybrid --out <dir> --strict` | Official repour, save and verification run by default. Only report a signed-off design when `delivery.signed_off` is true. Read `best_project` and `best_sha256` from this run. |
| Check a healing certificate | `physpcb verify-cert <certificate> --epcb2 <output_board>` | Verify the certificate and board fingerprint. Check the recorded engineering and DRC outcomes separately. |

Search modes include `hybrid`, `bayesian` and `nsga2`. Use repeatable `--experience <experience.json>` to import strategies from prior runs. Recheck each trial under the current project's constraints.

An optional `optimization.design_limits` block can set extra worst-corner margin and geometry limits. Supported fields are `drop_headroom_pct`, `thermal_headroom_pct`, `pdn_headroom_pct`, `max_changed_copper_mm2` and `max_via_changes`. The optimizer screens exact geometry budgets before full physics, then recomputes all configured limits after independent file analysis and after official save. Missing required physical evidence fails the limit check.

To compare local search methods across fixed seeds, run `physpcb ablate <project_dir> --config <file> --seeds 17,29,41 --out <new_dir>`. Add `--seed-workers 3` to run three independent seeds in parallel. A paired run includes the rule baseline, hybrid search, Bayesian search, NSGA-II and autonomous refinement. The reports summarize pass rates and descriptive paired differences. Add `--resume` to reuse completed seeds with matching input, configuration, engine and output hashes. `--strict` requires the baseline and every search method to pass.

## Other entry points

- `physpcb ui` opens the local workbench for WebGL 2 layered views, thermal playback and synchronized candidate comparison.
- `physpcb mcp` serves 13 JSON-RPC tools over stdio. See `AGENTS.md` for the full list. For optimization, call `heal_pcb` with `project_path`, `output_dir`, `config_path`, `optimize=true` and `search="hybrid"`. Omit `profile`. Set `verify_cli=false` for offline runs.
- For a bound handoff, pass the UUID and digest from `inspect_project` as `expected_pcb_uuid` and `expected_sha256` to `heal_pcb` with `autonomous=true` and `handoff=true`. Release only when `can_release` is true.
- From the repository root, run `physpcb selftest` and `physpcb eval --cases cases --baseline-only --strict --runs tmp_out/bench --matrix-out tmp_out/matrix.md` for deterministic checks. Use `--providers <vendor1,vendor2>` in place of `--baseline-only` for an authorized provider evaluation.

## Safety & Verification Rules

- Never mutate the original project directly. Use `HardwareTransactionManager.create_sandbox` for all project edits. Check `verify_lock_integrity` and require zero movement of locked components.
- Never fabricate physics numbers or skip failed DRC gates. Roll back a trial that introduces a clearance violation or moves a locked component and report the affected coordinates.
- Never print, log, or write LLM API keys to disk.
