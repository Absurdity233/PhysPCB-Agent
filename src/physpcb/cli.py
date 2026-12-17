"""Unified CLI entry point for PhysPCB-Agent (`physpcb`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional

from physpcb.agent.evaluator import run_benchmark_matrix
from physpcb.agent.providers import UnifiedLLMClient, list_builtin_providers
from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.certificate import (
    ENGINEERING_PROFILES,
    run_solver_diagnostics,
    solver_diagnostics,
    summarize_cli_verification,
    verify_signoff_certificate,
    write_signoff_certificate,
)
from physpcb.lceda_bridge import LcedaBridge
from physpcb.mcp_server import serve_stdio
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.project_config import ProjectConfig, load_project_config
from physpcb.report import generate_html_report
from physpcb.schematic import infer_power_loads_from_project
from physpcb.selftest import run_full_selftest


def install_skill_to_target(
    target: str,
    *,
    dest_dir: Optional[str | Path] = None,
    repo_root: Optional[Path] = None,
) -> Dict[str, object]:
    """Install PhysPCB-Agent SKILL.md (and AGENTS.md) into a host coding-agent skills directory."""
    root = (repo_root or Path(__file__).resolve().parent.parent.parent).resolve()
    home = Path.home()
    target_key = target.strip().lower()
    if target_key == "custom":
        if not dest_dir:
            raise ValueError("--dest is required when --target custom")
        out_dir = Path(dest_dir).expanduser().resolve()
    elif target_key == "claude":
        out_dir = home / ".claude" / "skills" / "physpcb-agent"
    elif target_key == "codex":
        out_dir = home / ".codex" / "skills" / "physpcb-agent"
    elif target_key == "antigravity":
        out_dir = home / ".gemini" / "antigravity" / "skills" / "physpcb-agent"
    elif target_key == "cursor":
        out_dir = home / ".cursor" / "skills" / "physpcb-agent"
    else:
        raise ValueError(f"Unsupported install-skill target: {target}")

    out_dir.mkdir(parents=True, exist_ok=True)
    copied: List[Dict[str, str]] = []
    for fname in ("SKILL.md", "AGENTS.md"):
        src = root / fname
        if src.exists():
            dst = out_dir / fname
            shutil.copy2(src, dst)
            h = hashlib.sha256(dst.read_bytes()).hexdigest()
            copied.append({"file": fname, "dest": str(dst), "sha256": h})
    return {
        "ok": len(copied) > 0,
        "target": target_key,
        "installed_dir": str(out_dir),
        "files": copied,
    }


def _read_project_config(parser: argparse.ArgumentParser, args: argparse.Namespace) -> ProjectConfig | None:
    try:
        config = load_project_config(args.path, args.config)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if config is None and not args.net:
        parser.error(f"{args.cmd} requires --config or --net")
    return config


def main(argv: Optional[List[str]] = None) -> int:
    # Windows pipes otherwise inherit the ANSI code page, which cannot represent units such as mm².
    if (sys.platform == "win32" and argv is None and not os.getenv("PYTHONIOENCODING")
            and hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty()):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="physpcb", description="PhysPCB-Agent (铜场智修) CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    from physpcb.agent import ablation
    ablation.register(sub)

    sub.add_parser("doctor", help="Check local JLCEDA Pro CLI bridge and 14 built-in LLM providers")

    p_ins = sub.add_parser("inspect", help="Inspect a .eprj3 folder or .epcb2 file (incl. .esch2 load inference)")
    p_ins.add_argument("path")
    p_ins.add_argument("--pcb-uuid", help="Select a PCB in a multi-board project")
    p_ins.add_argument("--net", help="List the selectable pads on this net")

    p_ana = sub.add_parser("analyze", help="Run 9-engine physics, EM, impedance & DFM analysis")
    p_ana.add_argument("path")
    p_ana.add_argument("--config", help="Use the shared JSON project configuration")
    p_ana.add_argument("--net", help="Target power net name when no project configuration is provided")
    p_ana.add_argument("--load-a", type=float, default=2.0, help="Total load current in Amps")
    p_ana.add_argument("--voltage", type=float, default=5.0, help="Nominal voltage in Volts")
    p_ana.add_argument("--stackup", default="JLC04161H-7628", help="JLCPCB stackup code")
    p_ana.add_argument("--max-drop-mv", type=float, default=50.0)
    p_ana.add_argument("--max-temp-c", type=float, default=25.0)

    search = sub.add_parser("optimize", help="Search sandbox PCB variants across operating and manufacturing corners")
    search.add_argument("path")
    search.add_argument("--config", help="Shared project configuration with explicit power terminals")
    search.add_argument("--search", choices=("hybrid", "bayesian", "nsga2"), help="Multi-fidelity search strategy")
    search.add_argument("--autonomous", action="store_true", help="Require compliant minimum-disturbance refinement")
    search.add_argument("--provider", help="Enable autonomous planning with this LLM provider")
    search.add_argument("--model", help="Override the provider model")
    search.add_argument("--memory-dir", help="Read and store verified transferable repair strategies")
    search.add_argument("--experience", action="append", default=[], metavar="FILE",
                        help="Retrieve repair strategies from a prior experience.json (repeatable)")
    search.add_argument("--out", required=True, help="New directory for candidates, protected snapshots and reports")
    search.add_argument("--checkpoint-search", action="store_true",
                        help="Atomically save the search queue and each ordered result")
    search.add_argument("--resume-search", metavar="RUN",
                        help="Resume an interrupted search in a fresh output directory")
    search.add_argument("--resume-delivery", metavar="RUN",
                        help="Recheck a frozen candidate pool in a new directory and retry official delivery")
    search.add_argument("--checkpoint-sha256", metavar="HEX",
                        help="Expected file SHA-256 of the search or delivery checkpoint")
    search.add_argument("--strict", action="store_true", help="Fail unless every required offline delivery check passes")
    search.add_argument("--verify-cli", action=argparse.BooleanOptionalAction, default=True,
                        help="Repour and recheck the saved winner using JLCEDA Pro (default enabled)")
    search.set_defaults(net=None)

    p_heal = sub.add_parser("heal", help="Run closed-loop transactional PCB physical healing")
    p_heal.add_argument("path")
    p_heal.add_argument("--out", required=True, help="Output directory for sandbox .eprj3 and HTML report")
    p_heal.add_argument("--config", help="Use the shared JSON project configuration")
    p_heal.add_argument("--net", help="Target power net name when no project configuration is provided")
    p_heal.add_argument("--load-a", type=float, default=3.0)
    p_heal.add_argument("--voltage", type=float, default=5.0)
    p_heal.add_argument("--stackup", default="JLC04161H-7628")
    p_heal.add_argument("--profile", default="jlcpcb_standard", choices=list(ENGINEERING_PROFILES.keys()), help="Engineering derating profile")
    p_heal.add_argument("--provider", default=None, help="LLM vendor key (openai/anthropic/gemini/deepseek/qwen/glm/kimi/minimax/doubao/ollama)")
    p_heal.add_argument("--model", default=None)
    p_heal.add_argument("--verify-cli", action="store_true", help="Invoke running JLCEDA Pro CLI to rebuild pours & run official DRC")
    p_heal.add_argument("--probe-rollback", action="store_true", help="Demonstrate narrow-corridor DRC rollback & Tier-2 self-healing")

    p_st = sub.add_parser("selftest", help="Run 20-check (11 analytical/2D-EM/3D-return + 9-fault mutation) physics self-proof")
    p_st.add_argument("--fixture", default="tests/fixtures/official_example", help="Baseline .eprj3 fixture for mutation self-proof")

    p_vc = sub.add_parser("verify-cert", help="Independently verify a signoff-certificate.json integrity hash & optional .epcb2 file")
    p_vc.add_argument("cert_path")
    p_vc.add_argument("--epcb2", default=None, help="Optional output .epcb2 file path to match SHA-256")

    p_eval = sub.add_parser("eval", help="Run PhysPCB-Bench across model vendors and generate evals/MODEL_MATRIX.md")
    p_eval.add_argument("--cases", default="cases", help="Benchmark cases directory")
    p_eval.add_argument("--runs", default="evals/runs", help="Directory for auditable JSON traces")
    p_eval.add_argument("--matrix-out", default="evals/MODEL_MATRIX.md", help="Output Markdown matrix path")
    p_eval.add_argument("--providers", default=None, help="Comma-separated vendor keys (omit for all 14 built-in vendors)")
    p_eval.add_argument(
        "--include-baseline",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include deterministic baseline reference (use --no-include-baseline to disable)",
    )
    p_eval.add_argument("--verify-cli", action="store_true", help="Run live JLCEDA Pro CLI verification on every case")
    p_eval.add_argument("--baseline-only", action="store_true", help="Run only the deterministic baseline")
    p_eval.add_argument("--strict", action="store_true", help="Require all selected runs and cases to pass in this invocation")

    sub.add_parser("mcp", help="Start stdio JSON-RPC 2.0 MCP server")

    p_ui = sub.add_parser("ui", help="Launch zero-dependency local Chinese visual workbench in browser")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default 8765)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not auto-open browser window")

    p_ins_sk = sub.add_parser("install-skill", help="One-click install PhysPCB-Agent SKILL.md into Claude Code / Codex / Antigravity / Cursor")
    p_ins_sk.add_argument("--target", required=True, choices=["claude", "codex", "antigravity", "cursor", "custom"])
    p_ins_sk.add_argument("--dest", default=None, help="Destination directory (required when --target custom)")

    args = parser.parse_args(argv)

    if args.cmd == "doctor":
        br = LcedaBridge()
        doc = br.doctor()
        print(
            json.dumps(
                {
                    "lceda_cli_path": str(br.exe) if br.exe else None,
                    "lceda_connected": doc.ok,
                    "lceda_doctor": doc.data,
                    "providers": list_builtin_providers(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "inspect":
        proj = parse_epcb2(args.path, pcb_uuid=args.pcb_uuid)
        sch = infer_power_loads_from_project(proj)
        print(
            json.dumps(
                {
                    "epcb2_path": proj.epcb2_path,
                    "pcb_uuid": proj.pcb_doc_uuid,
                    **({"power_pads": [asdict(pad) for pad in proj.all_pads() if pad.net_name == args.net]} if args.net else {}),
                    "rule_template": proj.rule_template,
                    "copper_oz": proj.copper_oz,
                    "board_thickness_mm": proj.board_thickness_mm,
                    "components": len(proj.components),
                    "tracks": len(proj.tracks),
                    "vias": len(proj.vias),
                    "pours": len(proj.pours),
                    "silk_texts": len(proj.silk_texts),
                    "nets": proj.nets,
                    "max_ticket": proj.max_ticket,
                    "esch2_files": len(sch.esch2_files),
                    "inferred_loads": [asdict(x) for x in sch.inferred_loads],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "analyze":
        config = _read_project_config(parser, args)
        proj = parse_epcb2(args.path, pcb_uuid=config.pcb_uuid if config else None)
        spec = config.power_spec if config else PowerSpec(
            net_name=args.net,
            nominal_voltage_v=args.voltage,
            max_drop_mv=args.max_drop_mv,
            max_temp_rise_c=args.max_temp_c,
            loads=[{"current_a": args.load_a}],
        )
        options = config.runtime_options if config else {"stackup_code": args.stackup}
        snap = analyze_project(proj, spec, lock=config.lock if config else None, include_schematic=True, **options)
        print(
            json.dumps(
                {
                    "metrics": snap.summary_metrics(),
                    "solver_diagnostics": solver_diagnostics(snap),
                    "pcb_uuid": proj.pcb_doc_uuid,
                    "power_connectivity_verified": snap.ir_drop.connectivity_verified,
                    "power_endpoints": [asdict(endpoint) for endpoint in snap.ir_drop.endpoints],
                    "impedance": [asdict(i) for i in snap.impedance.items],
                    "findings": [asdict(f) for f in snap.all_findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "ablate":
        return ablation.run(args)

    if args.cmd == "optimize":
        from physpcb.agent.optimizer import optimize_project
        config = _read_project_config(parser, args)
        if not config:
            parser.error("Optimization requires a project configuration")
        if args.model and not args.provider:
            parser.error("--model requires --provider")
        if args.resume_delivery is not None and (args.provider or args.memory_dir or args.experience or not args.verify_cli):
            parser.error("--resume-delivery requires official verification and no new search inputs")
        if args.checkpoint_sha256 is not None and args.resume_delivery is None and args.resume_search is None:
            parser.error("--checkpoint-sha256 requires --resume-delivery or --resume-search")
        try:
            result = optimize_project(args.path, args.out, config.with_search(args.search), verify_cli=args.verify_cli,
                                      resume_delivery=args.resume_delivery, expected_checkpoint_sha256=args.checkpoint_sha256,
                                      resume_search=args.resume_search, checkpoint_search=args.checkpoint_search,
                                      autonomous=args.autonomous, memory_dir=args.memory_dir,
                                      llm_client=UnifiedLLMClient(args.provider, model=args.model) if args.provider else None,
                                      experience_paths=args.experience)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return int(result["status"] == "UNVERIFIED" or (args.strict and not result["delivery"]["offline_passed"])
                   or (args.verify_cli and not result["delivery"]["signed_off"]))

    if args.cmd == "heal":
        config = _read_project_config(parser, args)
        prof = ENGINEERING_PROFILES[args.profile]
        spec = config.power_spec if config else PowerSpec(
            net_name=args.net,
            nominal_voltage_v=args.voltage,
            max_drop_mv=prof.max_drop_mv,
            max_temp_rise_c=prof.max_temp_rise_c,
            loads=[{"current_a": args.load_a}],
        )
        client = UnifiedLLMClient(args.provider, model=args.model) if args.provider else None
        options = config.runtime_options if config else {
            "stackup_code": args.stackup,
            "min_clearance_mil": prof.min_clearance_mil,
            "min_edge_clearance_mil": prof.min_edge_clearance_mil,
            "impedance_tolerance_pct": prof.impedance_tolerance_pct,
        }
        out_dir = Path(args.out)
        res = run_healing_loop(
            args.path,
            out_dir / "healed_project",
            spec,
            lock=config.lock if config else ConstraintLock(),
            llm_client=client,
            expected_pcb_uuid=config.pcb_uuid if config else None,
            verify_with_cli_drc=args.verify_cli,
            demonstrate_rollback_probe=args.probe_rollback,
            **options,
        )
        rep = generate_html_report(res, out_dir / "phys-report.html")
        cert = write_signoff_certificate(res, out_dir / "signoff-certificate.json", profile_name=args.profile)
        print(
            json.dumps(
                {
                    "status": res.status,
                    "profile": args.profile,
                    "decision_source": res.decision_source,
                    "elapsed_s": res.elapsed_s,
                    "before": res.before.summary_metrics(),
                    "after": res.after.summary_metrics(),
                    "solver_diagnostics": run_solver_diagnostics(res),
                    "topology": res.topology,
                    "power_connectivity_verified": res.after.ir_drop.connectivity_verified,
                    "power_endpoints": [asdict(endpoint) for endpoint in res.after.ir_drop.endpoints],
                    "power_findings": [asdict(finding) for finding in res.after.ir_drop.findings],
                    "effective_limits": res.effective_limits,
                    "pcb_uuid": res.pcb_uuid,
                    "epcb2_path": res.epcb2_path,
                    "cli_verification": summarize_cli_verification(res),
                    "lock_displacement_mm": res.lock_displacement_mm,
                    "rounds": len(res.timeline),
                    "report_html": str(rep),
                    "certificate_json": str(cert),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if args.verify_cli and res.status != "HEALED" else 0

    if args.cmd == "selftest":
        fixture_p = Path(args.fixture)
        res = run_full_selftest(fixture_p if fixture_p.exists() else None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "verify-cert":
        res = verify_signoff_certificate(args.cert_path, args.epcb2)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["valid"] else 1

    if args.cmd == "eval":
        if args.baseline_only and (args.providers is not None or not args.include_baseline):
            p_eval.error("--baseline-only cannot be combined with --providers or --no-include-baseline")
        prov_list = [p.strip() for p in args.providers.split(",") if p.strip()] if args.providers is not None else None
        if args.providers is not None and not prov_list:
            p_eval.error("--providers requires at least one provider key")
        if args.baseline_only:
            prov_list = []
        summary = run_benchmark_matrix(
            cases_dir=args.cases,
            runs_dir=args.runs,
            matrix_md=args.matrix_out,
            providers=prov_list,
            include_baseline=args.include_baseline,
            verify_cli=args.verify_cli,
            merge_history=not (args.strict or args.baseline_only or args.verify_cli),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.strict or args.verify_cli:
            required_runs = summary
            if not args.strict and prov_list is None:
                required_runs = [run for run in summary if run["status"] != "SKIPPED_NO_KEY"]
            if not required_runs or any(run["status"] != "PASSED" for run in required_runs):
                return 1
        return 0

    if args.cmd == "mcp":
        serve_stdio()
        return 0

    if args.cmd == "ui":
        from physpcb.web_ui import serve_ui

        serve_ui(host=args.host, port=args.port, open_browser=not args.no_open)
        return 0

    if args.cmd == "install-skill":
        res = install_skill_to_target(args.target, dest_dir=args.dest)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
