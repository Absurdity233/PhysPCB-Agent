"""Standard stdio JSON-RPC 2.0 MCP Server exposing 13 PhysPCB-Agent tools."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

from physpcb import __version__
from physpcb.agent.providers import UnifiedLLMClient, list_builtin_providers
from physpcb.tx_engine import sha256_file
from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.certificate import (
    ENGINEERING_PROFILES,
    run_solver_diagnostics,
    solver_diagnostics,
    summarize_cli_verification,
    summarize_delivery_verification,
    verify_signoff_certificate,
    write_signoff_certificate,
)
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.crosstalk_si import analyze_crosstalk_si
from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_etch_tolerance
from physpcb.physics.mech_3d import HeightKeepoutZone, analyze_3d_mechanical_clearance
from physpcb.physics.pdn_peec import analyze_pdn_peec
from physpcb.project_config import load_project_config
from physpcb.report import generate_html_report
from physpcb.schematic import infer_power_loads_from_project
from physpcb.selftest import run_full_selftest

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "inspect_project",
        "description": "Parse a JLCEDA Pro .eprj3 folder or .epcb2 file and return counts of components, nets, tracks, vias, pours, stackup, and 3D height profile.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "pcb_uuid": {"type": "string"},
                "net_name": {"type": "string", "description": "List pads on this net for terminal selection."},
                "config_path": {"type": "string", "description": "Shared project configuration JSON path."},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "analyze_physics",
        "description": "Run 9-engine physics, EM, impedance & DFM analysis (IR-Drop/IPC-2152, 2.5D pour FDM, PEEC PDN, crosstalk SI, 3D GND islands/geodesic return, JLCPCB stackup impedance, Shapely DFM).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "config_path": {"type": "string", "description": "Shared project configuration JSON path."},
                "net_name": {"type": "string"},
                "load_a": {"type": "number"},
                "nominal_voltage_v": {"type": "number"},
                "stackup_code": {"type": "string"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "heal_pcb",
        "description": "Run closed-loop transactional PCB physical healing on a sandbox .eprj3 copy with O(1) rollback, HTML curtain report, and tamper-evident signoff certificate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "output_dir": {"type": "string"},
                "config_path": {"type": "string", "description": "Shared project configuration JSON path."},
                "net_name": {"type": "string"},
                "load_a": {"type": "number"},
                "profile": {"type": "string"},
                "verify_cli": {"type": "boolean"},
                "optimize": {"type": "boolean", "description": "Parallel Pareto search in a fresh directory. Official saved-board replay by default, verify_cli=false for offline runs."},
                "search": {"type": "string", "enum": ["hybrid", "bayesian", "nsga2"]},
                "experience_paths": {"type": "array", "items": {"type": "string"}},
                "autonomous": {"type": "boolean", "description": "Optimize for minimum physical disturbance under all required checks. Implies optimize."},
                "memory_dir": {"type": "string"},
                "provider": {"type": "string", "description": "Optional LLM planning provider in autonomous mode."},
                "model": {"type": "string"},
                "expected_pcb_uuid": {"type": "string"},
                "expected_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "resume_delivery": {"type": "string", "description": "Prior run directory or delivery-checkpoint.json to recheck and retry official delivery without re-searching."},
                "checkpoint_search": {"type": "boolean", "description": "Save an ordered checkpoint during candidate search."},
                "resume_search": {"type": "string", "description": "Prior run directory or search-checkpoint.json to continue in fresh output."},
                "expected_checkpoint_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "handoff": {"type": "boolean", "description": "Return compact machine-readable optimization evidence for an upstream agent."},
            },
            "required": ["project_path", "output_dir"],
        },
    },
    {
        "name": "check_3d_clearance",
        "description": "Extract component 3D height envelopes (mm) and compute exact 3D interference volumes (mm^3) against enclosure height keepout zones.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "keepout_zones": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "layer_id": {"type": "integer"},
                            "x_min_mil": {"type": "number"},
                            "y_min_mil": {"type": "number"},
                            "x_max_mil": {"type": "number"},
                            "y_max_mil": {"type": "number"},
                            "max_height_mm": {"type": "number"},
                        },
                        "required": ["name", "layer_id", "x_min_mil", "y_min_mil", "x_max_mil", "y_max_mil", "max_height_mm"],
                    },
                },
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "selftest_physics",
        "description": "Run 20-check analytical, 2D electrostatic field, 3D return path & 9-fault mutation self-proof.",
        "inputSchema": {
            "type": "object",
            "properties": {"fixture_path": {"type": "string"}},
        },
    },
    {
        "name": "verify_certificate",
        "description": "Independently verify a signoff-certificate.json SHA-256 digest and optional healed .epcb2 file hash.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cert_path": {"type": "string"},
                "epcb2_path": {"type": "string"},
            },
            "required": ["cert_path"],
        },
    },
    {
        "name": "validate_format",
        "description": "Invoke official JLCEDA Pro CLI `format validate` on an .epcb2/.esch2 file.",
        "inputSchema": {
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
        },
    },
    {
        "name": "provider_status",
        "description": "List all 14 built-in global/domestic/local LLM providers and whether their API key environment variables are configured.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "analyze_pdn_impedance",
        "description": "Run FastHenry2-inspired PEEC mounting inductance and 10kHz-500MHz multi-capacitor PDN anti-resonance impedance sweep with Bode SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "net_name": {"type": "string"},
                "nominal_voltage_v": {"type": "number"},
                "transient_current_a": {"type": "number"},
                "ripple_pct": {"type": "number"},
            },
            "required": ["project_path", "net_name"],
        },
    },
    {
        "name": "analyze_crosstalk_si",
        "description": "Run odd/even-mode coupled crosstalk (NEXT/FEXT), 100MHz copper skin depth, and 1GHz FR-4 insertion loss analysis on parallel signal tracks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "stackup_code": {"type": "string"},
                "rise_time_ns": {"type": "number"},
                "max_next_db": {"type": "number"},
            },
            "required": ["project_path"],
        },
    },
    {
        "name": "solve_2d_field_impedance",
        "description": "Solve 2D cross-section electrostatic Laplace PDE (FVM, first-principles) for MICROSTRIP, STRIPLINE, CPWG, or MICROSTRIP_DIFF (odd/even modes) and cross-check closed-form formulas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "structure": {"type": "string"},
                "w_mil": {"type": "number"},
                "stackup_code": {"type": "string"},
                "spacing_or_gap_mil": {"type": "number"},
            },
            "required": ["structure", "w_mil"],
        },
    },
    {
        "name": "analyze_etch_tolerance",
        "description": "Evaluate JLCPCB fab etch-tolerance impedance sensitivity dZ/dW [Ohm/mm], +/-0.02mm drift, and allowable width tolerance across 16 official stackups.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "w_mil": {"type": "number"},
                "stackup_code": {"type": "string"},
                "mode": {"type": "string"},
                "topology": {"type": "string"},
                "spacing_or_gap_mil": {"type": "number"},
                "etch_tol_mm": {"type": "number"},
            },
            "required": ["w_mil"],
        },
    },
    {
        "name": "doctor_cli",
        "description": "Probe the local JLCEDA Pro desktop client CLI bridge health.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name == "inspect_project":
        project_path = arguments["project_path"]
        config = load_project_config(project_path, arguments.get("config_path"))
        uuid = arguments.get("pcb_uuid") or (config.pcb_uuid if config else None)
        net_name = arguments.get("net_name") or (config.power_spec.net_name if config else None)
        proj = parse_epcb2(project_path, pcb_uuid=uuid)
        m3d = analyze_3d_mechanical_clearance(proj)
        schematic = infer_power_loads_from_project(proj)
        payload = {
            "epcb2_path": proj.epcb2_path,
            "sha256": sha256_file(proj.epcb2_path),
            "pcb_uuid": proj.pcb_doc_uuid,
            "copper_oz": proj.copper_oz,
            "board_thickness_mm": proj.board_thickness_mm,
            "components": len(proj.components),
            "tracks": len(proj.tracks),
            "vias": len(proj.vias),
            "pours": len(proj.pours),
            "nets": proj.nets,
            "max_ticket": proj.max_ticket,
            "max_top_height_mm": m3d.max_top_height_mm,
            "max_bottom_height_mm": m3d.max_bottom_height_mm,
            "schematic_warnings": schematic.sch_pcb_mismatch_warnings,
        }
        if net_name:
            payload["power_pads"] = [asdict(pad) for pad in proj.all_pads() if pad.net_name == net_name]
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "analyze_physics":
        project_path = arguments["project_path"]
        config = load_project_config(project_path, arguments.get("config_path"))
        if config is None and not arguments.get("net_name"):
            raise ValueError("analyze_physics requires a project configuration or net_name")
        proj = parse_epcb2(project_path, pcb_uuid=config.pcb_uuid if config else None)
        spec = config.power_spec if config else PowerSpec(
            net_name=arguments["net_name"],
            nominal_voltage_v=float(arguments.get("nominal_voltage_v", 5.0)),
            loads=[{"current_a": float(arguments.get("load_a", 2.0))}],
        )
        options = config.runtime_options if config else {"stackup_code": arguments.get("stackup_code", "JLC04161H-7628")}
        snap = analyze_project(proj, spec, lock=config.lock if config else None, **options)
        payload = {
            "metrics": snap.summary_metrics(),
            "solver_diagnostics": solver_diagnostics(snap),
            "pcb_uuid": proj.pcb_doc_uuid,
            "power_connectivity_verified": snap.ir_drop.connectivity_verified,
            "power_endpoints": [asdict(endpoint) for endpoint in snap.ir_drop.endpoints],
            "findings": [asdict(f) for f in snap.all_findings],
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "heal_pcb":
        project_path = arguments["project_path"]
        config = load_project_config(project_path, arguments.get("config_path"))
        autonomous = arguments.get("autonomous") is True
        resume_delivery = arguments.get("resume_delivery")
        resume_search = arguments.get("resume_search")
        optimizing = (autonomous or arguments.get("optimize") is True or resume_delivery is not None
                      or resume_search is not None or arguments.get("checkpoint_search") is True)
        if (not optimizing and any(k in arguments for k in (
                "handoff","expected_sha256","expected_pcb_uuid","memory_dir","experience_paths","search",
                "expected_checkpoint_sha256"))):
            raise ValueError("Handoff and search options require optimize or autonomous")
        if resume_delivery is not None and (
            arguments.get("provider") or arguments.get("model") or arguments.get("memory_dir")
            or arguments.get("experience_paths") or arguments.get("verify_cli") is False
        ):
            raise ValueError("resume_delivery requires official verification and no new search inputs")
        if arguments.get("expected_checkpoint_sha256") is not None and resume_delivery is None and resume_search is None:
            raise ValueError("expected_checkpoint_sha256 requires resume_delivery or resume_search")
        if not autonomous and ("provider" in arguments or "model" in arguments):
            raise ValueError("LLM optimization requires autonomous=true")
        if optimizing:
            if not config or arguments.get("profile"):
                raise ValueError("Optimization requires project configuration without a profile override")
            from physpcb.agent.optimizer import optimize_project
            if arguments.get("expected_pcb_uuid", config.pcb_uuid) != config.pcb_uuid:
                raise ValueError("Upstream PCB UUID mismatch")
            client = None
            if arguments.get("provider"):
                client = UnifiedLLMClient(arguments["provider"], model=arguments.get("model"))
            result = optimize_project(project_path, arguments["output_dir"], config.with_search(arguments.get("search")),
                                      experience_paths=arguments.get("experience_paths", []),
                                      autonomous=autonomous, llm_client=client, memory_dir=arguments.get("memory_dir"),
                                      expected_sha256=arguments.get("expected_sha256"),
                                      verify_cli=arguments.get("verify_cli", True),
                                      resume_delivery=resume_delivery,
                                      resume_search=resume_search, checkpoint_search=arguments.get("checkpoint_search") is True,
                                      expected_checkpoint_sha256=arguments.get("expected_checkpoint_sha256"))
            if arguments.get("handoff"):
                result = {k:result.get(k) for k in ("version","pcb_uuid","original_sha256","best_sha256",
                          "delivery_checkpoint","search_checkpoint","decision","delivery","design_limits","status","selected","best_project","report_path","official_drc")}
                result["can_release"] = result["delivery"]["signed_off"]
                result["next_action"] = ("release" if result["can_release"] else "review_constraints"
                                         if not result["delivery"]["offline_passed"] else "review_official_drc")
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
        if config is None and not arguments.get("net_name"):
            raise ValueError("heal_pcb requires a project configuration or net_name")
        profile_name = str(arguments.get("profile", "jlcpcb_standard"))
        if profile_name not in ENGINEERING_PROFILES:
            raise ValueError(f"Unknown profile: {profile_name}")
        profile = ENGINEERING_PROFILES[profile_name]
        spec = config.power_spec if config else PowerSpec(
            net_name=arguments["net_name"],
            loads=[{"current_a": float(arguments.get("load_a", 3.0))}],
            max_drop_mv=profile.max_drop_mv,
            max_temp_rise_c=profile.max_temp_rise_c,
        )
        options = config.runtime_options if config else {
            "min_clearance_mil": profile.min_clearance_mil,
            "min_edge_clearance_mil": profile.min_edge_clearance_mil,
            "impedance_tolerance_pct": profile.impedance_tolerance_pct,
        }
        verify_cli = bool(arguments.get("verify_cli", False))
        out_dir = Path(arguments["output_dir"])
        res = run_healing_loop(
            project_path,
            out_dir / "healed_project",
            spec,
            lock=config.lock if config else ConstraintLock(),
            expected_pcb_uuid=config.pcb_uuid if config else None,
            verify_with_cli_drc=verify_cli,
            **options,
        )
        rep = generate_html_report(res, out_dir / "phys-report.html")
        cert = write_signoff_certificate(res, out_dir / "signoff-certificate.json", profile_name=profile_name)
        official_drc, file_integrity = summarize_delivery_verification(res, require_official_drc=verify_cli)
        payload = {
            "status": res.status,
            "physical_status": res.physical_status or res.status,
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
            "official_drc": official_drc,
            "file_integrity": file_integrity,
            "rounds": len(res.timeline),
            "report_html": str(rep),
            "certificate_json": str(cert),
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "check_3d_clearance":
        proj = parse_epcb2(arguments["project_path"])
        zones = [HeightKeepoutZone(**z) for z in (arguments.get("keepout_zones") or [])]
        m3d = analyze_3d_mechanical_clearance(proj, keepout_zones=zones)
        payload = {
            "total_components": m3d.total_components,
            "max_top_height_mm": m3d.max_top_height_mm,
            "max_bottom_height_mm": m3d.max_bottom_height_mm,
            "total_interference_volume_mm3": m3d.total_interference_volume_mm3,
            "interferences": [asdict(i) for i in m3d.interferences],
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "selftest_physics":
        res = run_full_selftest(arguments.get("fixture_path"))
        return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

    if name == "verify_certificate":
        res = verify_signoff_certificate(arguments["cert_path"], arguments.get("epcb2_path"))
        return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}

    if name == "validate_format":
        br = LcedaBridge()
        r = br.validate_file(arguments["file_path"], lenient=True)
        return {"content": [{"type": "text", "text": json.dumps({"ok": r.ok, "data": r.data}, ensure_ascii=False)}]}

    if name == "provider_status":
        return {"content": [{"type": "text", "text": json.dumps(list_builtin_providers(), ensure_ascii=False)}]}

    if name == "analyze_pdn_impedance":
        proj = parse_epcb2(arguments["project_path"])
        rep = analyze_pdn_peec(
            proj,
            net_name=arguments["net_name"],
            nominal_voltage_v=float(arguments.get("nominal_voltage_v", 5.0)),
            transient_current_a=float(arguments.get("transient_current_a", 1.5)),
            ripple_pct=float(arguments.get("ripple_pct", 5.0)),
        )
        payload = {
            "net_name": rep.net_name,
            "target_z_ohm": rep.target_z_ohm,
            "frequency_convergence": rep.frequency_convergence,
            "plane_cap_pf": rep.plane_cap_pf,
            "decap_count": len(rep.decap_branches),
            "max_z_in_band_ohm": rep.max_z_in_band_ohm,
            "max_z_freq_mhz": rep.max_z_freq_mhz,
            "anti_resonances": [asdict(pk) for pk in rep.anti_resonances],
            "findings": [asdict(f) for f in rep.findings],
            "bode_svg_len": len(rep.bode_svg),
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "analyze_crosstalk_si":
        proj = parse_epcb2(arguments["project_path"])
        rep = analyze_crosstalk_si(
            proj,
            stackup_code=str(arguments.get("stackup_code", "JLC04161H-7628")),
            rise_time_ns=float(arguments.get("rise_time_ns", 0.5)),
            max_next_db=float(arguments.get("max_next_db", -24.0)),
        )
        payload = {
            "stackup_code": rep.stackup_code,
            "pairs_checked": rep.pairs_checked,
            "worst_next_db": rep.worst_next_db,
            "worst_next_pct": rep.worst_next_pct,
            "skin_depth_100mhz_um": rep.skin_depth_100mhz_um,
            "loss_1ghz_db_per_inch": rep.loss_1ghz_db_per_inch,
            "top_pairs": [asdict(p) for p in rep.pairs[:8]],
            "findings": [asdict(f) for f in rep.findings],
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "solve_2d_field_impedance":
        st_code = str(arguments.get("stackup_code", "JLC04161H-7628"))
        st = JLCPCB_STACKUPS.get(st_code, JLCPCB_STACKUPS["JLC04161H-7628"])
        struct = str(arguments["structure"]).upper()
        h_use = st.b_mil if struct == "STRIPLINE" else st.h_mil
        t_use = st.t_inner_mil if struct == "STRIPLINE" else st.t_mil
        res = solve_2d_cross_section_impedance(
            structure=struct,
            w_mil=float(arguments["w_mil"]),
            h_mil=h_use,
            er=st.er,
            t_mil=t_use,
            spacing_or_gap_mil=float(arguments.get("spacing_or_gap_mil", 6.0)),
            render_svg=False,
        )
        return {"content": [{"type": "text", "text": json.dumps(asdict(res), ensure_ascii=False)}]}

    if name == "analyze_etch_tolerance":
        st_code = str(arguments.get("stackup_code", "JLC04161H-7628"))
        st = JLCPCB_STACKUPS.get(st_code, JLCPCB_STACKUPS["JLC04161H-7628"])
        res = analyze_etch_tolerance(
            float(arguments["w_mil"]),
            st,
            mode=str(arguments.get("mode", "SINGLE")),
            topology=str(arguments.get("topology", "MICROSTRIP")),
            spacing_or_gap_mil=float(arguments.get("spacing_or_gap_mil", 6.0)),
            etch_tol_mm=float(arguments.get("etch_tol_mm", 0.02)),
        )
        return {"content": [{"type": "text", "text": json.dumps(asdict(res), ensure_ascii=False)}]}

    if name == "doctor_cli":
        br = LcedaBridge()
        r = br.doctor()
        return {"content": [{"type": "text", "text": json.dumps({"available": br.available, "ok": r.ok, "data": r.data}, ensure_ascii=False)}]}

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_rpc(request: Dict[str, Any]) -> Dict[str, Any]:
    """Handle one JSON-RPC request.

    MCP clients send ``notifications/initialized`` after the handshake. JSON-RPC
    notifications do not carry an id and must not receive a response. Returning
    an empty mapping keeps the pure function convenient for tests while
    ``serve_stdio`` omits the wire response. ``ping`` is a regular MCP request
    and gets the empty result object required by the protocol.
    """
    method = request.get("method")
    req_id = request.get("id")
    if "id" not in request:
        return {}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "physpcb-agent", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        try:
            res = call_tool(params.get("name", ""), params.get("arguments") or {})
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}}


def serve_stdio() -> None:
    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        try:
            req = json.loads(s)
        except json.JSONDecodeError:
            continue
        resp = handle_rpc(req)
        if not resp:
            continue
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
