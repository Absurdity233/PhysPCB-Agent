"""File-bound, read-only 3D workbench scenes, served on demand."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from physpcb import field_capture
from physpcb.agent.robustness import design_config, verify_design
from physpcb.copper import CopperModel, solid_components
from physpcb.models import MIL_TO_MM, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.element_limits import check_elements
from physpcb.physics.feedback import solve_rails, at_temperature
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.mech_3d import extract_component_3d_envelope
from physpcb.physics.pdn_revision import compare_pdn
from physpcb.physics.stackup import copper_depths
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file


def _mm(value):
    return round(value * MIL_TO_MM, 6)


def _ring(coords):
    return [[_mm(x), _mm(y)] for x, y in coords]


def _geometry(project, model):
    depth = copper_depths(project, model.layers).z_mm
    layers = [dict(id=lid, name=project.layers[lid].layer_name if lid in project.layers else f"L{lid}",
                   z=depth[model.layers[-1]] - depth[lid]) for lid in model.layers]
    copper = []
    for item in model.items:
        for polygon in solid_components(item.shape):
            copper.append(dict(id=item.element_id, type=item.kind, layer=item.layer_id, net=item.net_name,
                               rings=[_ring(r.coords) for r in (polygon.exterior, *polygon.interiors)]))
    devices, vias = [], []
    for comp in project.components.values():
        envelope = extract_component_3d_envelope(comp)
        if comp.layer_id in model.layers:
            devices.append(dict(id=comp.comp_id, ref=comp.designator, x=_mm(comp.x), y=_mm(comp.y),
                                layer=comp.layer_id, angle=comp.angle, w=envelope.length_mm,
                                h=envelope.width_mm, height=envelope.height_mm, source=envelope.source))
    def barrel(key, item, diameter):
        vias.append({"id": key, "net": item.net_name, "x": _mm(item.x), "y": _mm(item.y),
                     "drill": _mm(item.hole_diameter), "diameter": _mm(diameter),
                     "from": model.layers[0], "to": model.layers[-1]})
    for via in project.vias.values():
        if via.via_type.upper() == "NORMAL":
            barrel(via.via_id, via, via.via_diameter)
    for pad in project.all_pads():
        if pad.layer_id == 12 and pad.hole_diameter > 0:
            barrel(pad.pad_id, pad, min(pad.width, pad.height))
    return dict(outline=[_ring(project.board_outline)], layers=layers, copper=copper, vias=vias, devices=devices)


def _issues(ir, spec, project, model):
    loc = {i.element_id: (i.layer_id, *i.xy) for i in model.items}
    loc.update({c.designator: (c.layer_id, c.x, c.y) for c in project.components.values()})
    loc.update({t.line_id: (t.layer_id, (t.start_x+t.end_x)/2, (t.start_y+t.end_y)/2)
                for t in project.tracks.values()})
    out = []
    def mark(key, message, layer=None):
        if key in loc:
            lid, x, y = loc[key]
            out.append(dict(id=key, x=_mm(x), y=_mm(y), layer=layer or lid, message=message))
    heat = ir.diagnostics.get("thermal_3d", {}).get("layers", [])
    if heat:
        peak = max(heat, key=lambda h:h["peak_rise_c"])
        loc[spec.net_name] = peak["layer_id"], *peak["hotspot_mil"]
        if peak["peak_rise_c"] > spec.max_temp_rise_c:
            mark(spec.net_name, f"板面温升 {peak['peak_rise_c']:.2f} °C > {spec.max_temp_rise_c:g} °C")
    for item in check_elements(ir, spec):
        field = item["field"]
        msg = {"ipc_temp_rise_c": "IPC 载流筛查温升 (°C)", "temp_rise_c": "稳态温升 (°C)",
               "peak_temp_rise_c": "瞬态温升 (°C)", "current_a": "持续电流 (A)",
               "current_density_a_mm2": "电流密度 (A/mm²)", "junction_c": "结温 (°C)",
               "peak_rise_c": "峰值温升 (°C)", "max_drop_mv": "瞬态压降 (mV)"}.get(field, field)
        if item.get("layer_id"):
            msg = f"L{item['layer_id']} · {msg}"
        if None not in (item["value"], item["limit"]):
            msg += f" · {item['value']:.3g} > {item['limit']:.3g}"
        mark(item["element_id"], msg, item.get("layer_id"))
    for f in ir.findings:
        for key in f.target_ids:
            mark(key, f.title)
    return list({(item["id"], item["layer"], item["message"]): item for item in out}.values())


@lru_cache(maxsize=6)
def _solve(path, uuid, sha, spec_json):
    # The cache key includes the exact PCB content, document and all physics inputs.
    project = parse_epcb2(path, pcb_uuid=uuid)
    if project.pcb_doc_uuid != uuid or not project.board_outline:
        raise ValueError("三维工作台需要选定的 PCB 与闭合板框")
    spec = PowerSpec(**json.loads(spec_json))
    model = CopperModel(project)
    scene = _geometry(project, model)
    with field_capture.observe() as capture:
        ir = solve_rails(project, spec, solve_ir_drop, model, None)
    state = ir.diagnostics
    ok = bool(ir.connectivity_verified and state.get("verified") and "steady" in capture)
    field = field_capture.export(capture if ok else {})
    peak = None
    if ok and (spec.source_return or spec.pdn_model):
        result = compare_pdn(project, project, at_temperature(project, spec, state), reparse=False)
        if result["verified"]:
            peak = result["after_peak_mohm"]
    if sha256_file(project.epcb2_path) != sha:
        raise ValueError("计算期间 PCB 文件发生变化")
    return dict(**scene, **field, sha256=sha, drop_mv=state.get("drop_mv") if ok else None,
                rise_c=state.get("temperature_rise_c") if ok else None, peak_mohm=peak,
                issues=_issues(ir, spec, project, model), feedback=state.get("feedback"),
                warning="" if ok else state.get("reason", "三维电热未验证"))


def board_data(project_path, config, row, name):
    from dataclasses import asdict
    board = parse_epcb2(project_path, pcb_uuid=config.pcb_uuid)
    digest = sha256_file(board.epcb2_path)
    if row.get("sha256") and row["sha256"] != digest:
        raise ValueError("候选工程 SHA-256 与优化记录不一致")
    verify_design(board, row)
    spec = design_config(config, row).power_spec
    if not spec.thermal_model:
        spec = replace(spec, thermal_model={"ambient_c": 25.0})
    data = _solve(str(project_path), config.pcb_uuid, digest, json.dumps(asdict(spec), sort_keys=True))
    return dict(data, name=name)


def _select(rows, pareto):
    items = []
    for row in rows:
        if not row.get("sha256") or not row.get("corners") or row.get("fidelity", "full") != "full":
            continue
        nom = row["corners"][0]
        items.append(dict(id=row["id"], label=row["id"], drop_mv=nom.get("drop_mv"),
                          rise_c=nom.get("temp_c"), peak_mohm=row.get("objectives", {}).get("pdn_mohm"),
                          edits=row["edits"], pareto=row["id"] in pareto, ok=row["eligible"]))
    return items


def viewer_data(root: Path, run="", candidate=""):
    if not run:
        path = root / "cases/case5_official_4layer_ai_board/project"
        config = load_project_config(path, root / "docs/physpcb.transient.json")
        board = board_data(path, config, {}, "四层 AI 板")
        return dict(title="四层 AI 板", net=config.power_spec.net_name, candidate="original",
                    original=board, board=board, candidates=[])
    if not re.fullmatch(r"(opt|view)_[0-9]+", run):
        raise ValueError("无效的工作台任务")
    base = (root / "tmp_out/ui_runs").resolve()
    folder = (base / run).resolve()
    if folder.parent != base:
        raise ValueError("无效的快照目录")
    path = folder / "original"
    config = load_project_config(path, folder / "viewer-config.json")
    if run.startswith("view_"):
        meta = json.loads((folder/"viewer.json").read_text(encoding="utf-8"))
        board = board_data(path, config, meta, meta["title"])
        return dict(title=meta["title"], net=config.power_spec.net_name, candidate="original",
                    original=board, board=board, candidates=[])
    report = json.loads((folder / "optimization.json").read_text(encoding="utf-8"))
    if report["pcb_uuid"] != config.pcb_uuid:
        raise ValueError("优化与物理配置的 PCB UUID 不一致")
    rows = report["candidates"]
    options = _select(rows, report["pareto"])
    selected = candidate or report["selected"]
    row = next((r for r in rows if r["id"] == selected and r.get("sha256") and r.get("corners")), None)
    if not row or selected not in {item["id"] for item in options} or not re.fullmatch(r"[A-Za-z0-9_-]+", selected):
        raise ValueError("候选没有可复验的工程快照")
    original = board_data(path, config, {"sha256": report["original_sha256"]}, "原板")
    if selected == report["selected"] and report["delivery"]["signed_off"]:
        row = dict(row, sha256=report["best_sha256"])
        current = board_data(folder / "official_saved", config, row, selected + " · 官方保存")
    elif selected == "original":
        current = original
    else:
        target = (folder / "candidates" / selected).resolve()
        if not target.is_relative_to(folder):
            raise ValueError("无效的候选快照")
        current = board_data(target, config, row, selected)
    if not config.power_spec.thermal_model and not report.get("exploration") and len(original["layers"]) < 4:
        for board in (original, current):
            if not board["warning"]:
                board["warning"] = "三维采用 25 °C 分层模型复算，散点图沿用原优化的集总模型"
    return dict(title="多工况优化", net=config.power_spec.net_name, candidate=selected, original=original,
                board=current, candidates=options, signed_off=report["delivery"]["signed_off"])
