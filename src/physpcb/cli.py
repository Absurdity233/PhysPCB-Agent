"""Unified CLI entry point for PhysPCB-Agent (`physpcb`)."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional

from physpcb.agent.evaluator import run_benchmark_matrix
from physpcb.agent.providers import UnifiedLLMClient, list_builtin_providers
from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.certificate import ENGINEERING_PROFILES, summarize_cli_verification, verify_signoff_certificate, write_signoff_certificate
from physpcb.lceda_bridge import LcedaBridge
from physpcb.mcp_server import serve_stdio
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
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


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="physpcb", description="PhysPCB-Agent (铜场智修) CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check local JLCEDA Pro CLI bridge and 14 built-in LLM providers")

    p_ins = sub.add_parser("inspect", help="Inspect a .eprj3 folder or .epcb2 file (incl. .esch2 load inference)")
    p_ins.add_argument("path")

    p_ana = sub.add_parser("analyze", help="Run 9-engine physics, EM, impedance & DFM analysis")
    p_ana.add_argument("path")
    p_ana.add_argument("--net", required=True, help="Target power net name (e.g. VCC, +5V, VBUS_PWR)")
    p_ana.add_argument("--load-a", type=float, default=2.0, help="Total load current in Amps")
    p_ana.add_argument("--voltage", type=float, default=5.0, help="Nominal voltage in Volts")
    p_ana.add_argument("--stackup", default="JLC04161H-7628", help="JLCPCB stackup code")
    p_ana.add_argument("--max-drop-mv", type=float, default=50.0)
    p_ana.add_argument("--max-temp-c", type=float, default=25.0)

    p_heal = sub.add_parser("heal", help="Run closed-loop transactional PCB physical healing")
    p_heal.add_argument("path")
    p_heal.add_argument("--out", required=True, help="Output directory for sandbox .eprj3 and HTML report")
    p_heal.add_argument("--net", required=True)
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
        proj = parse_epcb2(args.path)
        sch = infer_power_loads_from_project(proj)
        print(
            json.dumps(
                {
                    "epcb2_path": proj.epcb2_path,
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
        proj = parse_epcb2(args.path)
        spec = PowerSpec(
            net_name=args.net,
            nominal_voltage_v=args.voltage,
            max_drop_mv=args.max_drop_mv,
            max_temp_rise_c=args.max_temp_c,
            loads=[{"current_a": args.load_a}],
        )
        snap = analyze_project(proj, spec, stackup_code=args.stackup, include_schematic=True)
        print(
            json.dumps(
                {
                    "metrics": snap.summary_metrics(),
                    "power_connectivity_verified": snap.ir_drop.connectivity_verified,
                    "impedance": [asdict(i) for i in snap.impedance.items],
                    "findings": [asdict(f) for f in snap.all_findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "heal":
        prof = ENGINEERING_PROFILES[args.profile]
        spec = PowerSpec(
            net_name=args.net,
            nominal_voltage_v=args.voltage,
            max_drop_mv=prof.max_drop_mv,
            max_temp_rise_c=prof.max_temp_rise_c,
            loads=[{"current_a": args.load_a}],
        )
        client = UnifiedLLMClient(args.provider, model=args.model) if args.provider else None
        out_dir = Path(args.out)
        res = run_healing_loop(
            args.path,
            out_dir / "healed_project",
            spec,
            lock=ConstraintLock(),
            llm_client=client,
            stackup_code=args.stackup,
            verify_with_cli_drc=args.verify_cli,
            demonstrate_rollback_probe=args.probe_rollback,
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
                    "power_connectivity_verified": res.after.ir_drop.connectivity_verified,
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
        prov_list = [p.strip() for p in args.providers.split(",") if p.strip()] if args.providers else None
        summary = run_benchmark_matrix(
            cases_dir=args.cases,
            runs_dir=args.runs,
            matrix_md=args.matrix_out,
            providers=prov_list,
            include_baseline=args.include_baseline,
            verify_cli=args.verify_cli,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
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
