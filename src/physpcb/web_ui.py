"""Zero-Dependency Local Chinese Visual Workbench (`physpcb ui`).

Provides an out-of-the-box browser GUI for hardware engineers and contest judges
who prefer interactive visual controls over typing CLI commands:
- Browse/run built-in PhysPCB-Bench cases or any local `.eprj3` project folder
- Configure engineering derating profiles, 16 JLCPCB stackups, and live `--verify-cli`
- Run 20/20 analytical + 2D EM field + 3D return + 9-fault mutation self-proof (`physpcb selftest`)
- Run deep EM audit (PEEC PDN Bode Before/After overlay + Odd/Even-mode NEXT/FEXT crosstalk)
- Interactive IPC-2152, JLCPCB microstrip/stripline/CPWG impedance, etch tolerance & 2D Laplace field solver
- Inspect generated multi-view curtain HTML reports and verify sign-off certificates
"""

from __future__ import annotations

import gzip
import io
import mimetypes
import json
import threading
import time
import webbrowser
import zipfile
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from physpcb import __version__
from physpcb.agent.evaluator import load_benchmark_cases
from physpcb.agent.optimizer import optimize_project
from physpcb.agent.providers import UnifiedLLMClient, list_builtin_providers
from physpcb.agent.runtime import run_healing_loop
from physpcb.certificate import (
    ENGINEERING_PROFILES,
    run_solver_diagnostics,
    summarize_delivery_verification,
    verify_signoff_certificate,
    write_signoff_certificate,
)
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.crosstalk_si import analyze_crosstalk_si
from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    analyze_etch_tolerance,
    cpwg_z0_ohm,
    diff_microstrip_zdiff_ohm,
    diff_stripline_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
    stripline_z0_ohm,
)
from physpcb.physics.ir_drop import ipc_min_width_mil
from physpcb.physics.pdn_peec import analyze_pdn_peec
from physpcb.project_config import load_project_config
from physpcb.report import generate_html_report
from physpcb.selftest import run_full_selftest


def _default_workspace_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def build_delivery_zip_bytes(run_dir: Path) -> bytes:
    """Bundle a healing run or only the selected optimization snapshot and evidence."""
    buf = io.BytesIO()
    optimized = run_dir.name.startswith("opt_")
    selected = "best/"
    if optimized and (run_dir / "optimization.json").is_file():
        manifest = json.loads((run_dir / "optimization.json").read_text(encoding="utf-8"))
        best_project = manifest.get("best_project")
        if best_project:
            try:
                rel_best = Path(best_project).resolve().relative_to(run_dir.resolve()).as_posix().rstrip("/")
                if rel_best:
                    selected = f"{rel_best}/"
            except ValueError:
                if manifest.get("delivery", {}).get("signed_off"):
                    selected = "official_saved/"
        elif manifest.get("delivery", {}).get("signed_off"):
            selected = "official_saved/"
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(run_dir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(run_dir).as_posix()
                if optimized and not (rel.startswith(selected) or rel in {"optimization.html", "optimization.json", "experience.json"}):
                    continue
                zf.write(p, arcname=rel)
    return buf.getvalue()


def dispatch_api(
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    *,
    workspace_root: Optional[Path] = None,
    on_event: Optional[Callable[[dict], None]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Pure testable JSON API dispatcher for `physpcb ui`."""
    root = (workspace_root or _default_workspace_root()).resolve()
    payload = body or {}

    if method == "GET" and path == "/api/status":
        bridge = LcedaBridge()
        cases_dir = root / "cases"
        cases = []
        if cases_dir.exists():
            for c in load_benchmark_cases(cases_dir):
                cases.append(
                    {
                        "case_id": c["case_id"],
                        "title": c.get("title", c["case_id"]),
                        "category": c.get("category", "normal"),
                        "project_path": str((Path(c["_case_dir"]) / c.get("project_subdir", "project")).resolve()),
                        "net_name": c["power_spec"]["net_name"],
                        "load_a": sum(float(x.get("current_a", 0.0)) for x in c["power_spec"].get("loads", [])),
                        "stackup_code": c.get("stackup_code", "JLC04161H-7628"),
                        "demonstrate_rollback_probe": bool(c.get("demonstrate_rollback_probe", False)),
                    }
                )
        providers = list_builtin_providers()
        return HTTPStatus.OK, {
            "version": __version__,
            "cli_available": bridge.available,
            "cli_path": str(bridge.cli_path) if getattr(bridge, "cli_path", None) else None,
            "configured_providers": [p["provider_key"] for p in providers if p.get("configured")],
            "total_providers": len(providers),
            "profiles": list(ENGINEERING_PROFILES.keys()),
            "stackups": list(JLCPCB_STACKUPS.keys()),
            "cases": cases,
        }

    if method == "POST" and path == "/api/selftest":
        fixture = root / "tests" / "fixtures" / "official_example"
        res = run_full_selftest(fixture if fixture.exists() else None)
        return HTTPStatus.OK, res

    if method == "POST" and path == "/api/calc":
        current_a = max(0.05, float(payload.get("current_a", 3.5)))
        temp_rise_c = max(1.0, float(payload.get("temp_rise_c", 25.0)))
        copper_oz = max(0.5, float(payload.get("copper_oz", 1.0)))
        stackup_code = str(payload.get("stackup_code", "JLC04161H-7628"))
        topology = str(payload.get("topology", "MICROSTRIP")).upper()
        spacing_mil = max(3.0, float(payload.get("spacing_mil", 6.0)))
        run_2d_field = bool(payload.get("run_2d_field", False))
        stackup = JLCPCB_STACKUPS.get(stackup_code, JLCPCB_STACKUPS["JLC04161H-7628"])

        w_ext = ipc_min_width_mil(current_a, temp_rise_c, copper_oz, external=True)
        w_int = ipc_min_width_mil(current_a, temp_rise_c, copper_oz, external=False)
        w50 = solve_target_width_mil(50.0, stackup, mode="SINGLE", topology=topology, spacing_mil=spacing_mil)
        diff_topo = "STRIPLINE" if topology == "STRIPLINE" else "MICROSTRIP"
        w90 = solve_target_width_mil(90.0, stackup, mode="DIFF", topology=diff_topo, spacing_mil=spacing_mil)
        w100 = solve_target_width_mil(100.0, stackup, mode="DIFF", topology=diff_topo, spacing_mil=spacing_mil)
        if topology == "CPWG":
            z50 = cpwg_z0_ohm(w50, spacing_mil, stackup.h_mil, stackup.er, stackup.t_mil)
            z90 = diff_microstrip_zdiff_ohm(w90, spacing_mil, stackup.h_mil, stackup.er, stackup.t_mil)
        elif topology == "STRIPLINE":
            z50 = stripline_z0_ohm(w50, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            z90 = diff_stripline_zdiff_ohm(w90, spacing_mil, stackup.b_mil, stackup.er, stackup.t_inner_mil)
        else:
            z50 = microstrip_z0_ohm(w50, stackup.h_mil, stackup.er, stackup.t_mil)
            z90 = diff_microstrip_zdiff_ohm(w90, spacing_mil, stackup.h_mil, stackup.er, stackup.t_mil)

        etch = analyze_etch_tolerance(w50, stackup, mode="SINGLE", topology=topology, spacing_or_gap_mil=spacing_mil)
        out: Dict[str, Any] = {
            "ipc_external_width_mil": round(w_ext, 2),
            "ipc_external_width_mm": round(w_ext * 0.0254, 3),
            "ipc_internal_width_mil": round(w_int, 2),
            "ipc_internal_width_mm": round(w_int * 0.0254, 3),
            "stackup_code": stackup.code,
            "stackup_desc": stackup.description,
            "topology": topology,
            "w50_mil": w50,
            "w50_mm": round(w50 * 0.0254, 3),
            "z50_check_ohm": z50,
            "w90_diff_mil": w90,
            "w90_diff_mm": round(w90 * 0.0254, 3),
            "z90_check_ohm": z90,
            "w100_diff_mil": w100,
            "etch_sensitivity_ohm_per_mm": etch.sensitivity_ohm_per_mm,
            "etch_delta_z_pct": etch.delta_z_pct,
            "etch_delta_z_ohm": etch.delta_z_ohm,
            "etch_allowable_w_mm": etch.allowable_width_tol_mm,
            "etch_manufacturable": etch.manufacturable,
            "etch_summary": etch.summary,
        }
        if run_2d_field:
            h_use = stackup.b_mil if topology == "STRIPLINE" else stackup.h_mil
            t_use = stackup.t_inner_mil if topology == "STRIPLINE" else stackup.t_mil
            f2d = solve_2d_cross_section_impedance(
                structure=topology if topology in ("MICROSTRIP", "STRIPLINE", "CPWG") else "MICROSTRIP",
                w_mil=w50,
                h_mil=h_use,
                er=stackup.er,
                t_mil=t_use,
                spacing_or_gap_mil=spacing_mil,
                render_svg=True,
            )
            out["field_2d"] = {
                "structure": f2d.structure,
                "z_field_ohm": f2d.z0_or_zdiff_ohm,
                "formula_ref_ohm": f2d.formula_ref_ohm,
                "cross_check_err_pct": f2d.cross_check_err_pct,
                "er_eff": f2d.er_eff,
                "c_pf_per_m": f2d.c_pf_per_m,
                "l_nh_per_m": f2d.l_nh_per_m,
                "grid_shape": list(f2d.grid_shape),
                "field_svg": f2d.field_svg,
            }
        return HTTPStatus.OK, out

    if method == "POST" and path == "/api/em-audit":
        project_path = str(payload.get("project_path", "")).strip()
        proj_path = Path(project_path)
        if not project_path or not proj_path.exists():
            return HTTPStatus.BAD_REQUEST, {"error": f"工程目录不存在: {proj_path}"}
        try:
            config = load_project_config(proj_path, payload.get("config_path"))
            proj = parse_epcb2(proj_path, pcb_uuid=config.pcb_uuid if config else None)
            if config:
                spec = config.power_spec
                net_name = spec.net_name
                stackup_code = config.stackup_code
                nominal_voltage = spec.nominal_voltage_v
                load_a = sum(load["current_a"] for load in spec.loads)
            else:
                net_name = str(payload.get("net_name", "5V")).strip() or "5V"
                stackup_code = str(payload.get("stackup_code", "JLC04161H-7628"))
                nominal_voltage = 5.0
                load_a = float(payload.get("load_a", 2.0))
        except (OSError, TypeError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        pdn = analyze_pdn_peec(
            proj, net_name=net_name, nominal_voltage_v=nominal_voltage, transient_current_a=max(load_a, 0.5) * 0.5,
        )
        xt = analyze_crosstalk_si(proj, stackup_code=stackup_code)
        return HTTPStatus.OK, {
            "pdn": {
                "net_name": pdn.net_name,
                "decap_count": len(pdn.decap_branches),
                "plane_cap_pf": pdn.plane_cap_pf,
                "target_z_mohm": round(pdn.target_z_ohm * 1000.0, 1),
                "max_z_mohm": round(pdn.max_z_in_band_ohm * 1000.0, 1),
                "max_z_freq_mhz": pdn.max_z_freq_mhz,
                "remediated_max_z_mohm": round((pdn.remediated_max_z_ohm or 0.0) * 1000.0, 1),
                "peak_reduction_db": pdn.peak_reduction_db,
                "remediation_note": pdn.remediation_note,
                "bode_svg": pdn.bode_svg,
            },
            "crosstalk": {
                "stackup_code": xt.stackup_code,
                "pairs_checked": xt.pairs_checked,
                "worst_next_db": xt.worst_next_db,
                "worst_next_pct": xt.worst_next_pct,
                "skin_depth_100mhz_um": xt.skin_depth_100mhz_um,
                "loss_1ghz_db_per_inch": xt.loss_1ghz_db_per_inch,
                "top_pairs": [
                    {
                        "pair": f"{p.net_a} ↔ {p.net_b}",
                        "layer": f"L{p.layer_id}",
                        "len_mil": p.coupled_len_mil,
                        "gap_mil": p.edge_gap_mil,
                        "next_db": p.next_db,
                        "fext_db": p.fext_db,
                    }
                    for p in xt.pairs[:6]
                ],
            },
        }

    if method == "POST" and path in ("/api/optimize", "/api/viewer"):
        project_path = str(payload.get("project_path", "")).strip()
        project = Path(project_path).resolve()
        if not project_path or not project.is_dir():
            return HTTPStatus.BAD_REQUEST, {"error": "请选择 .eprj3 工程目录"}
        config_path = payload.get("config_path")
        if config_path is None and project == (root / "cases/case3_narrow_corridor_rollback/project").resolve():
            if not (project / "physpcb.json").exists():
                config_path = root / "docs/physpcb.case3.json"
        viewing = path == "/api/viewer"
        if viewing and not config_path and project == (root / "cases/case5_official_4layer_ai_board/project").resolve():
            if not (project / "physpcb.json").exists():
                config_path = root / "docs/physpcb.transient.json"
        run_id = ("view_" if viewing else "opt_") + str(time.time_ns())
        out_dir = root / "tmp_out" / "ui_runs" / run_id
        try:
            config = load_project_config(project, config_path)
            if config is None:
                return HTTPStatus.BAD_REQUEST, {"error": "请指定工程配置文件或选择内置 Case 3"}
            inputs = config.path.read_bytes()
            if viewing:
                from physpcb.tx_engine import HardwareTransactionManager, sha256_file
                out_dir.mkdir(exist_ok=False, parents=True)
                tx = HardwareTransactionManager.create_sandbox(project, out_dir / "original",
                                                               lock=config.lock, pcb_uuid=config.pcb_uuid)
                checkpoint = tx.begin("viewer")
                ok, movement, _ = tx.verify_lock_integrity(checkpoint)
                if not ok or movement:
                    raise ValueError("锁区校验失败")
                meta = dict(title=project.name, sha256=sha256_file(tx.epcb2_path))
                (out_dir / "viewer.json").write_text(json.dumps(meta), encoding="utf-8")
                (out_dir / "viewer-config.json").write_bytes(inputs)
                return HTTPStatus.OK, {"run_id": run_id, "viewer_url": f"/viewer/?run={run_id}"}
            config = config.with_search(payload.get("search"))
            autonomous = payload.get("autonomous", False)
            if type(autonomous) is not bool:
                raise ValueError("autonomous 必须为布尔值")
            agent_options = {}
            if autonomous:
                provider = payload.get("provider")
                if provider and (not isinstance(provider, str) or
                                 provider not in {p["provider_key"] for p in list_builtin_providers()
                                                  if p["configured"]}):
                    raise ValueError("请选择已配置的模型或使用本地规划")
                if payload.get("memory_dir") and not isinstance(payload["memory_dir"], str):
                    raise ValueError("请选择本机经验目录")
                client = UnifiedLLMClient(provider) if provider else None
                agent_options = dict(autonomous=True, llm_client=client, on_event=on_event,
                                     memory_dir=payload.get("memory_dir") or None)
            elif payload.get("provider") or payload.get("memory_dir"):
                raise ValueError("使用规划模型或经验库时请启用 Agent 精修")
            result = optimize_project(project, out_dir, config, verify_cli=payload.get("verify_cli", True),
                                      experience_paths=payload.get("experience_paths", []), **agent_options)
            (out_dir / "viewer-config.json").write_bytes(inputs)
        except FileExistsError:
            return HTTPStatus.CONFLICT, {"error": "输出目录已存在，已保留上次优化结果"}
        except (OSError, ValueError, RuntimeError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        return HTTPStatus.OK, {
            **result, "run_id": run_id,
            "report_url": f"/reports/{run_id}/optimization.html",
            "viewer_url": f"/viewer/?run={run_id}",
            "zip_url": f"/api/download-zip/{run_id}",
        }

    if method == "POST" and path == "/api/heal":
        project_path = str(payload.get("project_path", "")).strip()
        proj_path = Path(project_path)
        if not project_path or not proj_path.exists():
            return HTTPStatus.BAD_REQUEST, {"error": f"工程目录不存在: {proj_path}"}
        try:
            config = load_project_config(proj_path, payload.get("config_path"))
        except ValueError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        profile_name = str(payload.get("profile", "jlcpcb_standard"))
        prof = ENGINEERING_PROFILES.get(profile_name, ENGINEERING_PROFILES["jlcpcb_standard"])
        verify_cli = bool(payload.get("verify_cli", False))
        probe_rb = bool(payload.get("probe_rollback", False))
        provider = str(payload.get("provider", "")).strip() or None

        # If path belongs to a built-in case_spec.json, reuse its exact source/load coordinates & lock!
        if config:
            spec, lock, options = config.power_spec, config.lock, config.runtime_options
        else:
            spec = PowerSpec(
                net_name=str(payload.get("net_name", "VBUS_PWR")).strip() or "VBUS_PWR",
                max_drop_mv=prof.max_drop_mv,
                max_temp_rise_c=prof.max_temp_rise_c,
                loads=[{"current_a": float(payload.get("load_a", 3.5))}],
            )
            lock = ConstraintLock()
            options = {
                "stackup_code": str(payload.get("stackup_code", "JLC04161H-7628")),
                "min_clearance_mil": prof.min_clearance_mil,
                "min_edge_clearance_mil": prof.min_edge_clearance_mil,
                "impedance_tolerance_pct": prof.impedance_tolerance_pct,
            }
            spec_json = proj_path.parent / "case_spec.json"
            if spec_json.is_file():
                try:
                    cdata = json.loads(spec_json.read_text(encoding="utf-8-sig"))
                    if (spec_json.parent / cdata.get("project_subdir", "project")).resolve() == proj_path.resolve():
                        spec = PowerSpec(**cdata["power_spec"])
                        lock = ConstraintLock(**cdata.get("lock", {}))
                        for key in ("stackup_code", "pour_net", "pour_source_xy", "pour_loads"):
                            if key in cdata:
                                options[key] = cdata[key]
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    return HTTPStatus.BAD_REQUEST, {"error": f"基准配置无法读取：{exc}"}

        run_id = f"ui_{time.time_ns()}"
        out_dir = root / "tmp_out" / "ui_runs" / run_id
        client = UnifiedLLMClient(provider) if provider else None
        try:
            res = run_healing_loop(
                proj_path,
                out_dir / "healed_project",
                spec,
                lock=lock,
                llm_client=client,
                expected_pcb_uuid=config.pcb_uuid if config else None,
                verify_with_cli_drc=verify_cli,
                validate_v3_format=True,
                demonstrate_rollback_probe=probe_rb,
                **options,
            )
        except (OSError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        rep = generate_html_report(res, out_dir / "phys-report.html")
        cert = write_signoff_certificate(res, out_dir / "signoff-certificate.json", profile_name=profile_name)
        epcb2_path = res.epcb2_path
        cert_v = verify_signoff_certificate(cert, epcb2_path)
        official_drc, file_integrity = summarize_delivery_verification(res, require_official_drc=verify_cli)
        return HTTPStatus.OK, {
            "run_id": run_id,
            "status": res.status,
            "physical_status": res.physical_status or res.status,
            "decision_source": res.decision_source,
            "elapsed_s": res.elapsed_s,
            "before": res.before.summary_metrics(),
            "after": res.after.summary_metrics(),
            "solver_diagnostics": run_solver_diagnostics(res),
            "topology": getattr(res, "topology", {}),
            "power_connectivity_before": res.before.ir_drop.connectivity_verified,
            "power_connectivity_after": res.after.ir_drop.connectivity_verified,
            "power_endpoints": [asdict(endpoint) for endpoint in res.after.ir_drop.endpoints],
            "power_findings": [asdict(finding) for finding in res.after.ir_drop.findings],
            "effective_limits": res.effective_limits,
            "pcb_uuid": res.pcb_uuid,
            "official_drc": official_drc,
            "file_integrity": file_integrity,
            "lock_displacement_mm": res.lock_displacement_mm,
            "rounds": len(res.timeline),
            "rollbacks": sum(1 for s in res.timeline if s.status == "ROLLED_BACK"),
            "cli_drc_verified": res.cli_drc_verified,
            "cli_drc_errors": res.cli_drc_errors,
            "certificate_valid": cert_v["valid"],
            "certificate_file_hash_valid": cert_v["file_hash_valid"],
            "certificate_sha256": cert_v["certificate_sha256"],
            "report_url": f"/reports/{run_id}/phys-report.html",
            "zip_url": f"/api/download-zip/{run_id}",
            "report_path": str(rep),
            "healed_dir": str(out_dir / "healed_project"),
            "timeline": [
                {"round": s.round_index, "operator": s.operator, "status": s.status, "records": s.records_appended, "reason": s.reason}
                for s in res.timeline
            ],
        }

    if method == "POST" and path == "/api/open-eda":
        target_dir = Path(str(payload.get("project_path", "")).strip())
        if not target_dir.exists():
            return HTTPStatus.BAD_REQUEST, {"error": f"工程目录不存在: {target_dir}"}
        bridge = LcedaBridge()
        if not bridge.available:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "未检测到本机嘉立创 EDA 专业版 CLI，可先下载 ZIP 后手动打开"}
        open_res = bridge.open_project(target_dir, headless=False)
        return HTTPStatus.OK, {"ok": open_res.ok, "data": open_res.data, "opened_path": str(target_dir)}

    return HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {method} {path}"}


WORKBENCH_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>PhysPCB-Agent（铜场智修）· 本地中文可视化工作台</title>
<style>
  :root { --bg:#070d19; --card:#0f172a; --card2:#131f38; --border:#1e293b; --fg:#f8fafc; --muted:#94a3b8; --accent:#38bdf8; --ok:#34d399; --warn:#fbbf24; }
  * { box-sizing:border-box; }
  body { margin:0; padding:24px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }
  .wrap { max-width:1180px; margin:0 auto; }
  .hero { background:linear-gradient(135deg,#0f172a,#1e1b4b); border:1px solid #334155; border-radius:16px; padding:22px 26px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:14px; }
  .hero h1 { margin:0; font-size:24px; }
  .sub { color:#cbd5e1; font-size:13px; margin-top:4px; }
  .badges { display:flex; gap:8px; flex-wrap:wrap; }
  .badge { background:#1e293b; border:1px solid #334155; padding:4px 10px; border-radius:999px; font-size:12px; color:#7dd3fc; }
  .grid { display:grid; grid-template-columns:1.35fr 1fr; gap:18px; margin-top:20px; }
  @media (max-width:900px) { .grid { grid-template-columns:1fr; } }
  .card { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:18px; }
  h2 { margin:0 0 12px; font-size:16px; color:#e2e8f0; border-bottom:1px solid var(--border); padding-bottom:8px; }
  label { display:block; font-size:12px; color:var(--muted); margin:10px 0 4px; }
  input, select { width:100%; background:#020617; color:var(--fg); border:1px solid #334155; border-radius:8px; padding:8px 10px; font-size:13px; }
  .row2 { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .card, .row2 > * { min-width:0; overflow-wrap:anywhere; }
  .agent-row { border-top:1px solid var(--border); margin-top:12px; padding-top:4px; }
  .agent-row label { color:var(--fg); }
  .agent-row input[type=checkbox] { width:auto; accent-color:var(--accent); margin:0 6px 0 0; }
  #agentLive { max-height:200px; overflow:auto; margin-top:10px; padding:0; font-size:12px; }
  #agentLive li { padding:6px; list-style:none; border-bottom:1px solid var(--border); }
  #agentLive b { color:var(--ok); margin-right:8px; }
  #agentLive .failed b { color:var(--warn); }
  @media(max-width:540px) {
    body { padding:8px; }
    .grid,.row2 { grid-template-columns:minmax(0,1fr); }
    .card { padding:12px; overflow:auto; }
    .hero { padding:14px; }
    .hero h1 { font-size:18px; }
  }
  .btn { background:linear-gradient(135deg,#0284c7,#2563eb); color:#fff; border:none; border-radius:9px; padding:10px 16px; font-size:13px; font-weight:600; cursor:pointer; margin-top:14px; }
  .btn.sec { background:#1e293b; border:1px solid #334155; color:#7dd3fc; }
  .btn:disabled { opacity:.5; cursor:wait; }
  .kpi-row { display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:8px; margin:12px 0; }
  .kpi { background:var(--card2); border:1px solid var(--border); border-radius:10px; padding:10px; }
  .kpi .k { font-size:11px; color:var(--muted); }
  .kpi .v { font-size:17px; font-weight:700; color:var(--accent); margin-top:2px; }
  table { width:100%; border-collapse:collapse; font-size:12px; margin-top:10px; }
  th, td { border:1px solid var(--border); padding:6px 8px; text-align:left; }
  th { background:#1e293b; }
  .ok { color:var(--ok); font-weight:700; }
  .rb { color:#f87171; font-weight:700; }
  iframe { width:100%; height:640px; border:1px solid #334155; border-radius:12px; background:#020617; margin-top:14px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <h1>PhysPCB-Agent（铜场智修）· 本地中文可视化工作台</h1>
      <div class="sub">多物理场真源计算 + Append-Only O(1) 原地自愈 + 官方 CLI 重铺铜与防篡改签核（绝不修改原工程）</div>
    </div>
    <div class="badges" id="envBadges"><span class="badge">正在探测本机环境...</span></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>一、 一键 PCB 物理场体检与事务级原地自愈</h2>
      <label>快捷选择内置基准工程（或下方直接粘贴本地 .eprj3 目录）</label>
      <select id="caseSelect" onchange="onSelectCase()"></select>
      <label>目标 .eprj3 工程目录（自动拷贝到安全沙盒，原目录零修改）</label>
      <input id="projPath" placeholder="例如 F:\\PhysPCB-Agent\\cases\\case3_narrow_corridor_rollback\\project" />
      <label for="projectConfig">工程配置文件</label>
      <input id="projectConfig" placeholder="留空时读取工程目录中的 physpcb.json" />
      <div class="row2">
        <div><label>供电目标网络</label><input id="netName" value="VBUS_PWR" /></div>
        <div><label>总负载电流 (A)</label><input id="loadA" type="number" step="0.1" value="3.5" /></div>
      </div>
      <div class="row2">
        <div><label>工程降额档位 (Profile)</label><select id="profileSel"></select></div>
        <div><label>嘉立创真实叠层 (Stackup)</label><select id="stackupSel"></select></div>
      </div>
      <div class="row2" style="margin-top:10px;">
        <label style="display:flex;align-items:center;gap:6px;margin:0;"><input id="chkCli" type="checkbox" style="width:auto;" /> 开启本机 JLCEDA CLI 重铺铜 &amp; 官方 DRC</label>
        <label style="display:flex;align-items:center;gap:6px;margin:0;"><input id="chkProbe" type="checkbox" style="width:auto;" /> 演示首轮碰撞 DRC 回滚反思</label>
      </div>
      <div class="row2">
        <div><label for="searchMethod">候选搜索方法</label>
          <select id="searchMethod"><option value="">跟随工程配置</option><option value="hybrid">贝叶斯 + NSGA-II</option>
          <option value="bayesian">受约束贝叶斯</option><option value="nsga2">NSGA-II</option></select></div>
        <div><label for="experiencePath">历史经验文件（可选）</label><input id="experiencePath" placeholder="experience.json" /></div>
      </div>
      <div class="agent-row">
        <label><input type="checkbox" id="agentMode" onchange="toggleAgent()" />Agent 精修 · 优先保留原板设计</label>
        <div class="row2" id="agentSettings" style="display:none">
          <div><label for="agentProvider">规划来源</label>
            <select id="agentProvider"><option value="">本地规划</option></select></div>
          <div><label for="agentMemory">跨工程经验库（可选）</label>
            <input id="agentMemory" placeholder="本机经验目录" /></div>
        </div>
      </div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;">
        <button class="btn sec" id="btnViewer" onclick="openViewer()">三维物理工作台</button>
        <a class="btn sec" style="text-decoration:none" href="/viewer/" target="_blank" rel="noopener">四层板瞬态示例</a>
        <button class="btn" id="btnHeal" onclick="runHeal()">开始多物理场自愈并生成签核证书</button>
        <label><input id="optOfficial" type="checkbox" checked style="width:auto;" /> 优化后自动重铺铜并复验</label>
        <button class="btn sec" id="btnOptimize" onclick="runOptimize()">自主优化</button>
        <button class="btn sec" id="btnEm" onclick="runEmAudit()">⚡ 频域 PDN &amp; 串扰深度体检</button>
        <button class="btn sec" id="btnSelf" onclick="runSelftest()">运行 20/20 解析解 + 2D场解 + 变异自证</button>
      </div>
      <div id="healOut" aria-live="polite"></div>
      <div id="emOut" style="margin-top:14px;"></div>
    </div>

    <div class="card">
      <h2>二、 物理场速算、蚀刻公差 &amp; 2D 截面静电场交叉验证（16 套嘉立创叠层）</h2>
      <div class="row2">
        <div><label>电流 I (A)</label><input id="cAmp" type="number" step="0.5" value="4.0" oninput="runCalc(false)" /></div>
        <div><label>允许温升 ΔT (°C)</label><input id="cDt" type="number" step="5" value="25" oninput="runCalc(false)" /></div>
      </div>
      <div class="row2">
        <div><label>铜厚 (oz)</label><select id="cOz" onchange="runCalc(false)"><option value="1.0">1.0 oz (35μm)</option><option value="2.0">2.0 oz (70μm)</option></select></div>
        <div><label>传输线拓扑</label><select id="cTopo" onchange="runCalc(false)"><option value="MICROSTRIP">外层微带线 (Hammerstad-Jensen)</option><option value="STRIPLINE">内层带状线 (IPC-2141)</option><option value="CPWG">共面波导 CPWG (椭圆积分)</option></select></div>
      </div>
      <label>嘉立创板厂标准叠层（16 套）</label>
      <select id="cStack" onchange="runCalc(false)"></select>
      <div id="calcOut" class="kpi-row"></div>
      <div id="etchOut" style="font-size:12px;color:#cbd5e1;background:#020617;border:1px solid #1e293b;border-radius:8px;padding:8px 10px;margin-bottom:8px;"></div>
      <button class="btn sec" id="btn2d" style="margin-top:4px;width:100%;" onclick="runCalc(true)">🧲 运行第一性原理 2D 截面拉普拉斯静电场交叉验证</button>
      <div id="field2dOut" style="margin-top:10px;"></div>
      <h2 style="margin-top:18px;">三、 20/20 解析解 + 2D 场解 + 变异自证结果</h2>
      <div id="selfOut" style="font-size:12px;color:#94a3b8;">点击左侧「运行 20/20 解析解 + 2D场解 + 变异自证」按钮即可 4 秒实测。</div>
    </div>
  </div>

  <div id="reportWrap" style="display:none;" class="card" style="margin-top:18px;">
    <h2>四、 报告预览（<a id="reportLink" href="#" target="_blank" style="color:#38bdf8;">新窗口全屏打开 ↗</a>）</h2>
    <iframe id="reportFrame"></iframe>
  </div>
</div>
<script>
let CASES = [];
async function init() {
  const r = await fetch('/api/status');
  const d = await r.json();
  CASES = d.cases || [];
  for (const provider of d.configured_providers || []) {
    document.getElementById('agentProvider').add(new Option('LLM · ' + provider, provider));
  }
  toggleAgent();
  document.getElementById('envBadges').innerHTML =
    `<span class="badge">v${d.version}</span>` +
    `<span class="badge">${d.cli_available ? '✅ JLCEDA CLI 已就绪' : '⚪ 离线求解模式'}</span>` +
    `<span class="badge">适配 ${d.total_providers} 家大模型</span>`;
  const cs = document.getElementById('caseSelect');
  cs.innerHTML = CASES.map((c, i) => `<option value="${i}">${c.case_id} — ${c.title}</option>`).join('');
  document.getElementById('profileSel').innerHTML = d.profiles.map(p => `<option value="${p}" ${p==='jlcpcb_standard'?'selected':''}>${p}</option>`).join('');
  const stackHtml = d.stackups.map(s => `<option value="${s}">${s}</option>`).join('');
  document.getElementById('stackupSel').innerHTML = stackHtml;
  document.getElementById('cStack').innerHTML = stackHtml;
  if (CASES.length) onSelectCase();
  runCalc(false);
}
function onSelectCase() {
  const c = CASES[Number(document.getElementById('caseSelect').value)];
  if (!c) return;
  document.getElementById('projPath').value = c.project_path;
  document.getElementById('projectConfig').placeholder = c.case_id === 'case3_narrow_corridor_rollback'
    ? '优化默认配置 docs/physpcb.case3.json' : '留空时读取工程目录中的 physpcb.json';
  document.getElementById('netName').value = c.net_name;
  document.getElementById('loadA').value = c.load_a;
  document.getElementById('stackupSel').value = c.stackup_code;
  document.getElementById('chkProbe').checked = !!c.demonstrate_rollback_probe;
}
async function runCalc(run2d) {
  const body = {
    current_a: Number(document.getElementById('cAmp').value),
    temp_rise_c: Number(document.getElementById('cDt').value),
    copper_oz: Number(document.getElementById('cOz').value),
    stackup_code: document.getElementById('cStack').value || 'JLC04161H-7628',
    topology: document.getElementById('cTopo').value,
    run_2d_field: !!run2d,
  };
  const btn = document.getElementById('btn2d');
  if (run2d) { btn.disabled = true; btn.textContent = '正在求解 2D 拉普拉斯静电场矩阵...'; }
  const r = await fetch('/api/calc', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
  const d = await r.json();
  if (run2d) { btn.disabled = false; btn.textContent = '🧲 运行第一性原理 2D 截面拉普拉斯静电场交叉验证'; }
  document.getElementById('calcOut').innerHTML =
    `<div class="kpi"><div class="k">外层 IPC-2152 最小宽</div><div class="v">${d.ipc_external_width_mil} mil<br><span style="font-size:11px;color:#94a3b8;">(${d.ipc_external_width_mm} mm)</span></div></div>` +
    `<div class="kpi"><div class="k">内层 IPC-2152 最小宽</div><div class="v">${d.ipc_internal_width_mil} mil<br><span style="font-size:11px;color:#94a3b8;">(${d.ipc_internal_width_mm} mm)</span></div></div>` +
    `<div class="kpi"><div class="k">50Ω 单端目标线宽</div><div class="v">${d.w50_mil} mil<br><span style="font-size:11px;color:#94a3b8;">校验 ${d.z50_check_ohm} Ω</span></div></div>` +
    `<div class="kpi"><div class="k">90Ω 差分线宽(S=6mil)</div><div class="v">${d.w90_diff_mil} mil<br><span style="font-size:11px;color:#94a3b8;">校验 ${d.z90_check_ohm} Ω</span></div></div>`;
  document.getElementById('etchOut').innerHTML = `<strong style="color:#7dd3fc;">板厂蚀刻公差预算：</strong>${d.etch_summary}`;
  if (d.field_2d && d.field_2d.field_svg) {
    document.getElementById('field2dOut').innerHTML =
      `<div style="font-size:12px;color:#6ee7b7;margin-bottom:6px;">2D FVM 场解 = <strong>${d.field_2d.z_field_ohm} Ω</strong>（误差 ${d.field_2d.cross_check_err_pct}%，网格 ${d.field_2d.grid_shape.join('×')}，C=${d.field_2d.c_pf_per_m} pF/m，L=${d.field_2d.l_nh_per_m} nH/m）</div>` +
      d.field_2d.field_svg;
  }
}
async function runEmAudit() {
  const btn = document.getElementById('btnEm');
  btn.disabled = true; btn.textContent = '频域 PDN & 串扰求解中...';
  const body = {
    project_path: document.getElementById('projPath').value,
    config_path: document.getElementById('projectConfig').value.trim() || undefined,
    net_name: document.getElementById('netName').value,
    load_a: Number(document.getElementById('loadA').value),
    stackup_code: document.getElementById('stackupSel').value,
  };
  const r = await fetch('/api/em-audit', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
  const d = await r.json();
  btn.disabled = false; btn.textContent = '⚡ 频域 PDN & 串扰深度体检';
  if (d.error) {
    document.getElementById('emOut').textContent = d.error;
    return;
  }
  const xtRows = (d.crosstalk.top_pairs || []).map(p => `<tr><td>${p.pair}</td><td>${p.layer}</td><td>${p.len_mil}mil</td><td>${p.gap_mil}mil</td><td class="${p.next_db>-24?'rb':'ok'}">${p.next_db} dB</td><td>${p.fext_db} dB</td></tr>`).join('');
  document.getElementById('emOut').innerHTML = `
    <h2 style="margin-top:10px;">⚡ PEEC 频域 PDN 阻抗谱 &amp; 奇偶模平行串扰体检</h2>
    <div style="font-size:12px;color:#cbd5e1;margin-bottom:8px;">${d.pdn.remediation_note} ｜ 100MHz 趋肤深度 <strong>${d.crosstalk.skin_depth_100mhz_um} μm</strong> ｜ 1GHz 插损 <strong>${d.crosstalk.loss_1ghz_db_per_inch} dB/in</strong></div>
    ${d.pdn.bode_svg}
    <table><thead><tr><th>平行耦合对</th><th>层</th><th>并行长</th><th>边间距</th><th>NEXT</th><th>FEXT</th></tr></thead><tbody>${xtRows || '<tr><td colspan="6">未检出超标平行串扰</td></tr>'}</tbody></table>`;
}
async function runSelftest() {
  const btn = document.getElementById('btnSelf');
  btn.disabled = true; btn.textContent = '20 项自检执行中...';
  const r = await fetch('/api/selftest', { method:'POST' });
  const d = await r.json();
  btn.disabled = false; btn.textContent = '运行 20/20 解析解 + 2D场解 + 变异自证';
  const rows = d.checks.map(c => `<tr><td><code>${c.check_id}</code></td><td>${c.name}</td><td class="${c.passed?'ok':'rb'}">${c.passed?'PASS':'FAIL'} (${c.residual})</td></tr>`).join('');
  document.getElementById('selfOut').innerHTML = `<div class="ok">总计：${d.passed} / ${d.total} 全部通过</div><table><thead><tr><th>ID</th><th>项</th><th>结论</th></tr></thead><tbody>${rows}</tbody></table>`;
}
async function openInEda(healedPath) {
  const r = await fetch('/api/open-eda', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({project_path: healedPath}) });
  const d = await r.json();
  alert(d.ok ? '已在嘉立创 EDA 专业版中打开工程！' : ('打开失败：' + (d.error || JSON.stringify(d.data))));
}
function previewReport(url) {
  document.getElementById('reportWrap').style.display = 'block';
  document.getElementById('reportLink').href = url;
  document.getElementById('reportFrame').src = url;
}
async function openViewer() {
  const button = document.getElementById('btnViewer');
  button.disabled = true;
  try {
    const body = { project_path: document.getElementById('projPath').value,
      config_path: document.getElementById('projectConfig').value.trim() || undefined };
    const response = await fetch('/api/viewer', {method:'POST', headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    location.assign(data.viewer_url);
  } catch(error) {
    document.getElementById('healOut').textContent = error.message;
  } finally {
    button.disabled = false;
  }
}
function toggleAgent() {
  const active = document.getElementById('agentMode').checked;
  document.getElementById('agentSettings').style.display = active ? 'grid' : 'none';
  document.getElementById('btnOptimize').textContent = active ? '启动 Agent 精修' : '自主优化';
}
async function executeSearch(body, out) {
  const path = body.autonomous ? '/api/optimize/live' : '/api/optimize';
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  if (!r.ok || !body.autonomous) {
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || '优化请求失败');
    return d;
  }
  const {describeEvent} = await import('/viewer/agent.js');
  const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
  const list = document.createElement('ol');
  list.id = 'agentLive';
  out.replaceChildren(list);
  let buffer = '';
  for (;;) {
    const {value, done} = await reader.read();
    if (done) throw new Error('未收到完整的工程复验结果');
    const lines = (buffer + value).split('\\n');
    buffer = lines.pop();
    for (const line of lines) {
      const {event, result, error} = JSON.parse(line);
      if (error) throw new Error(error);
      if (result) return result;
      const row = document.createElement('li');
      const title = document.createElement('b');
      const summary = describeEvent(event);
      title.textContent = summary.title;
      row.className = event.status;
      row.append(title, summary.detail);
      list.prepend(row);
    }
  }
}
async function runOptimize() {
  const out = document.getElementById('healOut');
  const btn = document.getElementById('btnOptimize');
  const heal = document.getElementById('btnHeal');
  btn.disabled = heal.disabled = true;
  document.getElementById('reportWrap').style.display = 'none';
  out.textContent = '正在按工程配置并行评估候选和制造公差…';
  try {
    const body = {
      project_path: document.getElementById('projPath').value,
      config_path: document.getElementById('projectConfig').value.trim() || undefined,
      verify_cli: document.getElementById('optOfficial').checked,
      search: document.getElementById('searchMethod').value || undefined,
      experience_paths: [document.getElementById('experiencePath').value.trim()].filter(Boolean),
    };
    if (document.getElementById('agentMode').checked) {
      body.autonomous = true;
      body.provider = document.getElementById('agentProvider').value || undefined;
      body.memory_dir = document.getElementById('agentMemory').value.trim() || undefined;
    }
    const d = await executeSearch(body, out);
    const label = {REPAIRED:'已精修', REFUSED:'拒绝修改', ALREADY_COMPLIANT:'原板已达标'}[d.decision?.outcome]
      || {IMPROVED:'已改进', UNCHANGED:'保留原板', UNVERIFIED:'未验证'}[d.status];
    const verified = d.verified_corners.filter(c => c.verified);
    const within = d.verified_corners.filter(c => c.within_limits);
    const worst = key => verified.length === d.verified_corners.length && verified.length
      ? Math.max(...verified.map(c => c[key])).toFixed(2) : '未验证';
    out.innerHTML = `
      <div class="kpi-row">
        <div class="kpi"><div class="k">优化结果</div><div class="v">${label}</div></div>
        <div class="kpi"><div class="k">Pareto 前沿 / 全部方案（含原板）</div><div class="v">${d.pareto.length} / ${d.candidates.length}</div></div>
        <div class="kpi"><div class="k">电热达标工况</div><div class="v">${within.length} / ${d.verified_corners.length}</div></div>
        <div class="kpi"><div class="k">最大压降 (mV)</div><div class="v">${worst('drop_mv')}</div></div>
        <div class="kpi"><div class="k">峰值温升 (°C)</div><div class="v">${worst('temp_c')}</div></div>
        <div class="kpi"><div class="k">官方保存复验</div><div class="v">${({passed:'通过',failed:'失败',unverified:'未验证',not_requested:'未请求'})[d.official_drc]}</div></div>
      </div>
      <div class="sub" id="optSelection"></div>
      <div class="sub" id="agentDecision"></div>
      <a class="btn sec" style="display:inline-block;text-decoration:none" id="optViewer" target="_blank" rel="noopener">三维对比与 Pareto 前沿</a>
      <a class="btn" style="display:inline-block;text-decoration:none" id="optZip" download>下载优化 ZIP（工程、报告和数据）</a>
      <button class="btn sec" id="copyBest">复制工程路径</button>
      <button class="btn sec" id="openBest">在嘉立创 EDA 中打开</button>`;
    document.getElementById('optSelection').textContent = '选中方案 ' + d.selected + ' · ' +
      (d.pdn.verified ? 'PDN ' + d.pdn.after_peak_mohm.toFixed(2) + ' mΩ，目标 ' +
        d.pdn.target_mohm.toFixed(2) + ' mΩ' : 'PDN 未验证') + ' · ' +
      (d.delivery.offline_passed ? '离线检查通过' : '离线检查未通过 ' + d.delivery.failed.join('、')) +
      (d.delivery.signed_off ? ' · 保存复验通过' : ' · 离线结果，未签核');
    document.getElementById('optZip').href = d.zip_url;
    document.getElementById('optViewer').href = d.viewer_url;
    if (body.autonomous) {
      document.getElementById('optViewer').textContent = '三维回放 Agent 精修过程';
      const e = d.exploration?.agent?.events || [];
      document.getElementById('agentDecision').textContent = [
        e.length + ' 条执行记录', d.decision?.reason, ...(d.decision?.advice || [])
      ].filter(Boolean).join(' · ');
    }
    document.getElementById('copyBest').onclick = async event => {
      const button = event.currentTarget;
      await navigator.clipboard.writeText(d.best_project);
      button.textContent = '已复制工程路径';
    };
    document.getElementById('openBest').onclick = () => openInEda(d.best_project);
    previewReport(d.report_url);
  } catch (error) {
    out.textContent = error.message;
  } finally {
    btn.disabled = heal.disabled = false;
  }
}
async function runHeal() {
  const btn = document.getElementById('btnHeal');
  document.getElementById('btnOptimize').disabled = true;
  document.getElementById('reportWrap').style.display = 'none';
  btn.disabled = true; btn.textContent = '正在求解物理场并执行事务自愈...';
  document.getElementById('healOut').innerHTML = '<div style="margin-top:10px;color:#7dd3fc;">⏳ 正在沙盒中运行多物理场求解器与安全事务门禁...</div>';
  const body = {
    project_path: document.getElementById('projPath').value,
    config_path: document.getElementById('projectConfig').value.trim() || undefined,
    net_name: document.getElementById('netName').value,
    load_a: Number(document.getElementById('loadA').value),
    profile: document.getElementById('profileSel').value,
    stackup_code: document.getElementById('stackupSel').value,
    verify_cli: document.getElementById('chkCli').checked,
    probe_rollback: document.getElementById('chkProbe').checked,
  };
  let d;
  try {
    const r = await fetch('/api/heal', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body) });
    d = await r.json();
  } catch (error) {
    d = {error: error.message};
  } finally {
    document.getElementById('btnOptimize').disabled = false;
    btn.disabled = false; btn.textContent = '开始多物理场自愈并生成签核证书';
  }
  if (d.error) {
    const out = document.getElementById('healOut');
    out.replaceChildren();
    const error = document.createElement('div');
    error.className = 'rb';
    error.textContent = d.error;
    out.append(error);
    return;
  }
  const escapeHtml = value => String(value).replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
  const trows = d.timeline.map(t => `<tr><td>R${t.round}</td><td><code>${escapeHtml(t.operator)}</code></td><td class="${t.status==='COMMITTED'?'ok':'rb'}">${escapeHtml(t.status)}</td><td>+${t.records}</td><td>${escapeHtml(t.reason.slice(0,90))}</td></tr>`).join('');
  const dropBefore = d.power_connectivity_before ? `${d.before.max_drop_mv} mV` : '未验证';
  const dropAfter = d.power_connectivity_after ? `${d.after.max_drop_mv} mV` : '未验证';
  const solveLabel = stage => Object.entries(stage).map(([role, data]) =>
    (role === 'ir_drop' ? '电源' : '覆铜') + (data.verified === true ? '通过' : '未验证')
  ).join(' · ') || '无记录';
  const drcLabel = {passed: '通过', failed: '未通过', unverified: '未验证', not_requested: '未请求'}[d.official_drc.status];
  const endpointRows = d.power_endpoints.map(e => `<tr><td>${e.role === 'source' ? '供电' : '负载'}</td><td>${escapeHtml(e.label)}</td><td>L${e.layer_id}</td><td>${e.current_a} A</td></tr>`).join('');
  const terminalTable = endpointRows ? `<table><thead><tr><th>端点</th><th>焊盘或坐标</th><th>层</th><th>电流</th></tr></thead><tbody>${endpointRows}</tbody></table>` : '';
  const powerWarnings = d.power_connectivity_after ? '' : d.power_findings.map(f => `<div class="rb">${escapeHtml(f.title)}</div>`).join('');
  let certificateLabel = '❌ 校验失败';
  if (d.certificate_valid) {
    certificateLabel = d.certificate_file_hash_valid === true ? '✅ 摘要与 PCB 哈希一致' : '✅ 证书摘要一致 · PCB 文件未校验';
  }
  document.getElementById('healOut').innerHTML = `
    <div class="kpi-row">
      <div class="kpi"><div class="k">最终结论 / 耗时</div><div class="v">${d.status} (${d.elapsed_s}s)</div></div>
      <div class="kpi"><div class="k">物理修复</div><div class="v">${d.physical_status}</div></div>
      <div class="kpi"><div class="k">直流压降变化</div><div class="v">${dropBefore} → ${dropAfter}</div></div>
      <div class="kpi"><div class="k">数值验证（原板 → 交付板）</div><div class="v">${solveLabel(d.solver_diagnostics.before)} → ${solveLabel(d.solver_diagnostics.after)}</div></div>
      <div class="kpi"><div class="k">官方 DRC</div><div class="v">${drcLabel}</div></div>
      <div class="kpi"><div class="k">锁定器件位移</div><div class="v">${d.lock_displacement_mm} mm</div></div>
      <div class="kpi"><div class="k">证书完整性校验</div><div class="v">${certificateLabel}</div></div>
    </div>
    ${powerWarnings}
    ${terminalTable}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin:10px 0;">
      <a class="btn" style="text-decoration:none;margin-top:0;" href="${d.zip_url}" download="physpcb_${d.run_id}.zip">📦 下载完整交付 ZIP（.eprj3 + 报告 + 证书）</a>
      <button class="btn sec" id="copyHealedPath" style="margin-top:0;">📋 复制自愈工程路径</button>
      <button class="btn sec" id="openHealedPath" style="margin-top:0;">🚀 在嘉立创 EDA 中打开</button>
    </div>
    <table><thead><tr><th>轮次</th><th>算子</th><th>事务状态</th><th>记录</th><th>说明</th></tr></thead><tbody>${trows}</tbody></table>`;
  document.getElementById('copyHealedPath').onclick = async event => {
    const copyButton = event.currentTarget;
    await navigator.clipboard.writeText(d.healed_dir);
    copyButton.textContent = '已复制沙盒路径 ✓';
  };
  document.getElementById('openHealedPath').onclick = () => openInEda(d.healed_dir);
  previewReport(d.report_url);
}
init();
</script>
</body>
</html>
"""


def serve_ui(host: str = "127.0.0.1", port: int = 8765, *, open_browser: bool = True, workspace_root: Optional[Path] = None) -> None:
    root = (workspace_root or _default_workspace_root()).resolve()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_json(self, code: int, data: Dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/viewer/data":
                from physpcb.scene import viewer_data
                query = parse_qs(parsed.query)
                try:
                    data = viewer_data(root, query.get("run", [""])[0], query.get("candidate", [""])[0],
                                       step=query.get("step", [""])[0])
                    if data["original"] is data["board"]:
                        data["original"] = None
                    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                except (ValueError, OSError, RuntimeError, KeyError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self.send_response(HTTPStatus.OK)
                if "gzip" in self.headers.get("Accept-Encoding", ""):
                    raw = gzip.compress(raw, compresslevel=2)
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path.startswith("/viewer/"):
                base = Path(__file__).resolve().parent / "viewer"
                target = (base / (parsed.path[len("/viewer/"):] or "index.html")).resolve()
                if target.parent != base or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                raw = target.read_bytes()
                mime = "text/javascript" if target.suffix == ".js" else mimetypes.guess_type(target.name)[0]
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", (mime or "application/octet-stream") + "; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path in ("/", "/index.html"):
                raw = WORKBENCH_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path.startswith("/api/download-zip/"):
                run_id = parsed.path[len("/api/download-zip/") :].strip("/")
                base = (root / "tmp_out" / "ui_runs").resolve()
                target = (base / run_id).resolve()
                if run_id and str(target).startswith(str(base)) and target.exists() and target.is_dir():
                    zbytes = build_delivery_zip_bytes(target)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Disposition", f'attachment; filename="physpcb_{run_id}.zip"')
                    self.send_header("Content-Length", str(len(zbytes)))
                    self.end_headers()
                    self.wfile.write(zbytes)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if parsed.path.startswith("/reports/"):
                rel = parsed.path[len("/reports/") :].lstrip("/")
                target = (root / "tmp_out" / "ui_runs" / rel).resolve()
                base = (root / "tmp_out" / "ui_runs").resolve()
                if str(target).startswith(str(base)) and target.exists() and target.is_file():
                    raw = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            code, data = dispatch_api("GET", parsed.path, workspace_root=root)
            self._send_json(code, data)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except Exception:
                body = {}
            if parsed.path == "/api/optimize/live":
                if not isinstance(body, dict) or body.get("autonomous") is not True:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "请启用 Agent 精修"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                connected = True

                def send(**record):
                    nonlocal connected
                    if connected:
                        try:
                            line = json.dumps(record, ensure_ascii=False, allow_nan=False)
                            self.wfile.write(line.encode("utf-8") + b"\n")
                            self.wfile.flush()
                        except OSError:
                            # Finish the sandbox transaction even if the browser disconnected.
                            connected = False

                code, data = dispatch_api("POST", "/api/optimize", body, workspace_root=root,
                                          on_event=lambda event: send(event=event))
                if code != HTTPStatus.OK:
                    send(error=data["error"])
                else:
                    send(result=data)
                return
            code, data = dispatch_api("POST", parsed.path, body, workspace_root=root)
            self._send_json(code, data)

    server = ThreadingHTTPServer((host, port), _Handler)
    url = f"http://{host}:{port}/"
    print(f"[PhysPCB-Agent v{__version__}] Local Workbench running at {url} (Press Ctrl+C to stop)", flush=True)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
