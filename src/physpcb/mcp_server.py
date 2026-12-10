"""Standard stdio JSON-RPC 2.0 MCP Server exposing 6 PhysPCB-Agent tools."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List

from physpcb import __version__
from physpcb.agent.providers import list_builtin_providers
from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.report import generate_html_report

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "inspect_project",
        "description": "Parse a JLCEDA Pro .eprj3 folder or .epcb2 file and return counts of components, nets, tracks, vias, pours, and stackup.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string"}},
            "required": ["project_path"],
        },
    },
    {
        "name": "analyze_physics",
        "description": "Run 2D DC IR-Drop/IPC-2152 thermal, decoupling loop/split-plane, and JLCPCB DFM geometry analysis on a .eprj3 project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "net_name": {"type": "string"},
                "load_a": {"type": "number"},
                "nominal_voltage_v": {"type": "number"},
            },
            "required": ["project_path", "net_name", "load_a"],
        },
    },
    {
        "name": "heal_pcb",
        "description": "Run closed-loop transactional PCB physical healing on a sandbox copy of .eprj3 with O(1) rollback and optional CLI DRC verification.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string"},
                "output_dir": {"type": "string"},
                "net_name": {"type": "string"},
                "load_a": {"type": "number"},
                "verify_cli": {"type": "boolean"},
            },
            "required": ["project_path", "output_dir", "net_name", "load_a"],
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
        "name": "doctor_cli",
        "description": "Probe the local JLCEDA Pro desktop client CLI bridge health.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def call_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name == "inspect_project":
        proj = parse_epcb2(arguments["project_path"])
        payload = {
            "epcb2_path": proj.epcb2_path,
            "copper_oz": proj.copper_oz,
            "board_thickness_mm": proj.board_thickness_mm,
            "components": len(proj.components),
            "tracks": len(proj.tracks),
            "vias": len(proj.vias),
            "pours": len(proj.pours),
            "nets": proj.nets,
            "max_ticket": proj.max_ticket,
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "analyze_physics":
        proj = parse_epcb2(arguments["project_path"])
        spec = PowerSpec(
            net_name=arguments["net_name"],
            nominal_voltage_v=float(arguments.get("nominal_voltage_v", 5.0)),
            loads=[{"current_a": float(arguments["load_a"])}],
        )
        snap = analyze_project(proj, spec)
        payload = {
            "metrics": snap.summary_metrics(),
            "findings": [asdict(f) for f in snap.all_findings],
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "heal_pcb":
        spec = PowerSpec(
            net_name=arguments["net_name"],
            loads=[{"current_a": float(arguments["load_a"])}],
        )
        out_dir = Path(arguments["output_dir"])
        res = run_healing_loop(
            arguments["project_path"],
            out_dir / "healed_project",
            spec,
            lock=ConstraintLock(),
            verify_with_cli_drc=bool(arguments.get("verify_cli", False)),
        )
        rep = generate_html_report(res, out_dir / "phys-report.html")
        payload = {
            "status": res.status,
            "before": res.before.summary_metrics(),
            "after": res.after.summary_metrics(),
            "rounds": len(res.timeline),
            "report_html": str(rep),
        }
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}

    if name == "validate_format":
        br = LcedaBridge()
        r = br.validate_file(arguments["file_path"], lenient=True)
        return {"content": [{"type": "text", "text": json.dumps({"ok": r.ok, "data": r.data}, ensure_ascii=False)}]}

    if name == "provider_status":
        return {"content": [{"type": "text", "text": json.dumps(list_builtin_providers(), ensure_ascii=False)}]}

    if name == "doctor_cli":
        br = LcedaBridge()
        r = br.doctor()
        return {"content": [{"type": "text", "text": json.dumps({"available": br.available, "ok": r.ok, "data": r.data}, ensure_ascii=False)}]}

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_rpc(request: Dict[str, Any]) -> Dict[str, Any]:
    method = request.get("method")
    req_id = request.get("id")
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
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
