"""Multi-Agent Closed-Loop PCB Physics Healing Runtime (v0.9).

Orchestrates:
1. Full 9-engine physics & EM analysis:
   - 2D Track/Via Nodal IR-Drop, 4-Layer Plane Diffusion & IPC-2152 Thermal Solver
   - 2.5D Hybrid Nodal-FDM Copper Pour Bridge & Crank-Nicolson Transient Thermal PDE
   - First-Principles 2D Cross-Section Laplace FVM Electrostatic Field Solver
   - PEEC Frequency-Domain PDN Anti-Resonance Impedance & Before/After Bode Remediation
   - Odd/Even-Mode Parallel Crosstalk (NEXT/FEXT), Skin Depth & FR-4 Loss
   - 16-Preset JLCPCB Stackup Impedance (Microstrip/Stripline/CPWG) & Etch Tolerance
   - 3D Via-Stitched GND Island & Geodesic Return Path + Decoupling Loop Area
   - Shapely STRtree JLCPCB DFM/HV/FILL Kernel + 3D Mechanical Interference + .esch2 Inference
   - Onion-Skin Surgical Diff & Local Microscope Zoom
2. Feasibility Guard (rejects physically impossible constraints with 0-byte mutation)
3. Iterative Plan -> Checkpoint -> Mutate -> Multi-Gate Verify -> Commit / O(1) Rollback+Reflect
4. Evidence bundle assembly (SHA-256 hashes, before/after SVGs & official 2D PNGs, timeline)
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from physpcb.agent.providers import UnifiedLLMClient
from physpcb.copper import CopperModel
from physpcb.topology import compare_topology
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import (
    ConstraintLock,
    PcbProjectModel,
    PhysicsFinding,
    PowerSpec,
    TxActionResult,
    TxCheckpoint,
)
from physpcb.operators import (
    OperatorOutput,
    op_add_parallel_layer_shunt,
    op_add_return_stitching_via,
    op_add_via_array,
    op_bridge_pour_neck,
    op_fix_silkscreen_and_dfm,
    op_force_widen_probe,
    op_local_astar_reroute,
    op_push_shove_corridor,
    op_relocate_decoupling_cap,
    op_tune_impedance_width,
    op_widen_trace_in_corridor,
)
from physpcb.physics.crosstalk_si import CrosstalkSiReport, analyze_crosstalk_si
from physpcb.physics.dfm_geom import DfmReport, analyze_dfm_geometry
from physpcb.physics.impedance import ImpedanceReport, analyze_controlled_impedance
from physpcb.physics.ir_drop import IrDropReport, ipc_min_width_mil, solve_ir_drop
from physpcb.physics.loop_return import LoopReturnReport, analyze_loop_and_return
from physpcb.physics.pdn_peec import PdnImpedanceReport, analyze_pdn_peec
from physpcb.physics.pour_fdm import PourFdmResult, solve_pour_fdm_2d, unverified_pour_fdm
from physpcb.physics.element_limits import check_elements, element_regressions
from physpcb.physics.feedback import solve_rails
from physpcb.schematic import SchematicInferenceReport, infer_power_loads_from_project
from physpcb.tx_engine import HardwareTransactionManager, sha256_file

SYSTEM_PLANNER_PROMPT = """You are PhysPCB-Agent, a senior PCB Power-Integrity, Thermal, Impedance & DFM optimization agent for JLCEDA Pro (.eprj3).
Given deterministic physics metrics, prioritized findings, constraint locks, and any prior rollback diagnostics, perform 3-stage reasoning:
1. Diagnose the highest-priority remaining physical bottleneck and spatial constraints;
2. Weigh at least two candidate repair strategies against locks, clearance limits, and tried_ops;
3. Choose the SINGLE best next physical repair operator. Never repeat an already tried operator on the same targets.

Available operators (prefer low-perturbation Tier 1 before Tier 2/3):
- "force_widen_probe": {"track_ids": [...], "target_width_mil": float}  (use ONLY if demonstrate_rollback_probe=true and no rollback yet)
- "widen_trace_in_corridor": {"track_ids": [...], "target_width_mil": float}
- "push_shove_corridor": {"target_track_id": str, "required_width_mil": float|null, "min_edge_gap_mil": float, "blocker_track_ids": [...]}  (Tier 1.5 KiCad PNS-style 45° local shove: shoves unlocked neighbor trace(s) to clear single-layer power widening corridor, or separates parallel crosstalk/HV traces to >= 3H / IPC-2221B gap)
- "add_parallel_layer_shunt": {"track_ids": [...], "shunt_width_mil": float, "vias_per_end": int}  (use when single-layer widening/shove rolled back or neighbors are locked)
- "add_via_array": {"net_name": str, "anchor_xy": [x, y], "count": int}
- "bridge_pour_neck": {"net_name": str, "hotspot_xy": [x, y], "bridge_width_mil": float, "span_mil": float}  (use for 2D POUR_CURRENT_CROWDING to span an opposite-layer wide copper strap across a pour slot/neck)
- "tune_impedance_width": {"net_name": str, "target_width_mil": float}  (net_name like "USB_DM/USB_DP" auto-selects all unlocked tracks in that pair)
- "local_astar_reroute": {"track_id": str}  (for severe track-vs-track/via clearance < 3.5 mil, never for fine-pitch pad escape fanout)
- "fix_silkscreen_and_dfm": {}  (clears silkscreen-on-pad and board-edge violations in one batch)
- "add_return_stitching_via": {"location_mil": [x, y], "gnd_net": "GND", "count": int}
- "relocate_decoupling_cap": {"cap_id": str, "target_ic_pwr_xy": [x, y], "target_ic_gnd_xy": [x, y], "power_net": str}
- "DONE": {}  (return DONE once IR-Drop, thermal, actionable impedance, severe clearance, and silkscreen/edge defects are resolved or no safe untried operator remains)

Return STRICT JSON ONLY:
{
  "diagnostics_summary": "<concise root-cause diagnosis in Chinese>",
  "alternatives_considered": ["<strategy A>", "<strategy B>"],
  "operator": "<name>",
  "params": {...},
  "rationale": "<one concise Chinese sentence explaining why this operator wins>"
}."""


@dataclass
class FullAnalysisSnapshot:
    ir_drop: IrDropReport
    loop_return: LoopReturnReport
    dfm: DfmReport
    impedance: ImpedanceReport
    pour_fdm: Optional[PourFdmResult] = None
    schematic_info: Optional[SchematicInferenceReport] = None
    crosstalk: Optional[CrosstalkSiReport] = None
    pdn: Optional[PdnImpedanceReport] = None
    all_findings: List[PhysicsFinding] = field(default_factory=list)
    pour_diagnostics: Dict[str, Any] = field(default_factory=dict)

    def summary_metrics(self) -> Dict[str, Optional[float]]:
        max_imp_err = max((abs(i.error_pct) for i in self.impedance.items), default=0.0)
        return {
            "max_drop_mv": self.ir_drop.max_drop_mv,
            "max_temp_rise_c": self.ir_drop.max_temp_rise_c,
            "pour_peak_j_a_mm2": self.pour_fdm.peak_current_density_a_mm2 if self.pour_fdm else None,
            "pour_peak_dt_c": self.pour_fdm.peak_temp_rise_c if self.pour_fdm else None,
            "avg_loop_area_mm2": self.loop_return.avg_loop_area_mm2,
            "split_crossings": float(self.loop_return.split_crossing_count),
            "impedance_max_err_pct": round(max_imp_err, 2),
            "impedance_violations": float(len(self.impedance.findings)),
            "worst_next_db": self.crosstalk.worst_next_db if self.crosstalk else -99.0,
            "pdn_max_z_mohm": round(self.pdn.max_z_in_band_ohm * 1000.0, 2) if self.pdn else 0.0,
            "dfm_violations": float(self.dfm.total_violations),
            "clearance_violations": float(self.dfm.clearance_violations),
            "silk_violations": float(self.dfm.silk_on_pad_violations),
            "edge_violations": float(self.dfm.edge_violations),
            "total_findings": float(len(self.all_findings)),
        }


@dataclass
class HealingRunResult:
    status: str  # "HEALED" | "PARTIAL" | "REJECTED_INFEASIBLE"
    project_name: str
    sandbox_dir: str
    decision_source: str  # "llm:<vendor>/<model>" or "deterministic_planner"
    elapsed_s: float
    sha256_before: str
    sha256_after: str
    lock_displacement_mm: float
    cli_drc_verified: bool
    cli_drc_errors: Optional[int]
    before: FullAnalysisSnapshot
    after: FullAnalysisSnapshot
    timeline: List[TxActionResult] = field(default_factory=list)
    feasibility_notes: List[str] = field(default_factory=list)
    cli_before: Optional[Dict[str, Any]] = None
    cli_after: Optional[Dict[str, Any]] = None
    source_project_dir: str = ""
    pcb_uuid: str = ""
    epcb2_path: str = ""
    physical_status: str = ""
    effective_limits: Dict[str, float] = field(default_factory=dict)
    planning_sources: List[str] = field(default_factory=list)
    topology: Dict[str, Any] = field(default_factory=dict)


def _official_drc_passed(result: Dict[str, Any], expected_uuid: str) -> bool:
    errors = result.get("total_drc_errors")
    failed_items = result.get("failed_items")
    return (
        bool(expected_uuid)
        and result.get("pcb_uuid") == expected_uuid
        and result.get("cli_connected") is True
        and result.get("passed_all") is True
        and result.get("drc_state") == "passed"
        and type(errors) is int
        and errors == 0
        and type(failed_items) is int
        and failed_items == 0
    )


def _project_file_hashes(project_dir: Path) -> Dict[Path, str]:
    return {p.relative_to(project_dir): sha256_file(p) for p in project_dir.rglob("*") if p.is_file()}


def _verify_saved_project(
    tx: HardwareTransactionManager,
    bridge: LcedaBridge,
    expected_uuid: str,
    initial_lock_checkpoint: TxCheckpoint,
    analyze_saved: Callable[[PcbProjectModel], FullAnalysisSnapshot],
    render_path: Path,
    expected_copper: CopperModel,
    initial_copper: CopperModel,
) -> Tuple[Dict[str, Any], Optional[FullAnalysisSnapshot]]:
    result: Dict[str, Any] = {
        "requested": True, "expected_pcb_uuid": expected_uuid, "post_save_verified": False,
    }
    if not bridge.available or not expected_uuid:
        result["reason"] = "Official CLI unavailable" if not bridge.available else "Missing PCB document UUID"
        return result, None

    # The editor may rewrite existing bytes during save. Run it on a second
    # sandbox so a failed save or verification cannot corrupt the repair candidate.
    with tempfile.TemporaryDirectory(prefix=".physpcb-verify-", dir=tx.project_dir.parent) as temp_dir:
        stage_path = Path(temp_dir) / tx.project_dir.name
        original_path = tx.epcb2_path.relative_to(tx.project_dir)
        try:
            stage = HardwareTransactionManager.create_sandbox(tx.project_dir, stage_path, lock=tx.lock, pcb_uuid=expected_uuid)
            result.update(bridge.verify_and_render_with_cli(
                stage.project_dir, expected_pcb_uuid=expected_uuid,
                rebuild_pour=True, save_after_rebuild=True, headless=True,
            ))
            if not _official_drc_passed(result, expected_uuid):
                result.setdefault("reason", "Official DRC after copper rebuild did not pass")
                return result, None

            rebuild_result = result.copy()
            saved = stage.refresh(force=True)
            if saved.pcb_doc_uuid != expected_uuid or Path(saved.epcb2_path).relative_to(stage.project_dir) != original_path:
                raise ValueError("Saved PCB identity differs from the analyzed PCB")
            lock_ok, _, violations = stage.verify_lock_integrity(initial_lock_checkpoint)
            if not lock_ok:
                raise ValueError("Saved project violates locks: " + "; ".join(violations))
            if not bridge.validate_file(stage.epcb2_path, lenient=True).ok:
                raise ValueError("Saved PCB failed official format validation")
            saved_hashes = _project_file_hashes(stage.project_dir)
            saved_copper = CopperModel(saved)
            for reference in (expected_copper, initial_copper):
                diff = compare_topology(reference, saved_copper)
                if not diff.preserved:
                    result["rejected_topology"] = diff.summary()
                    raise ValueError("Saved PCB failed topology verification")
            saved_snapshot = analyze_saved(saved)
            staged_render = Path(temp_dir) / "after.png"
            reopened = bridge.verify_and_render_with_cli(
                stage.project_dir, expected_pcb_uuid=expected_uuid,
                rebuild_pour=False, save_after_rebuild=False, headless=True,
                render_png_path=staged_render,
            )
            reopened_render = reopened.pop("render_png", None)
            reopened_image = reopened.pop("render_b64", None)
            result.update(reopened)
            result["poured_groups"] = rebuild_result.get("poured_groups")
            if not _official_drc_passed(reopened, expected_uuid):
                result.setdefault("reason", "Official DRC did not pass after reopening the saved PCB")
                return result, None
            if saved_hashes != _project_file_hashes(stage.project_dir):
                raise ValueError("Project files changed during saved PCB verification")
            if not saved_snapshot.ir_drop.connectivity_verified:
                raise ValueError("Saved PCB power connectivity could not be verified")
        except (OSError, ValueError, RuntimeError) as exc:
            result["reason"] = str(exc)
            return result, None

        # Stage the full directory because a desktop save can write multiple files.
        # Both directory moves are on the same volume. Restore the previous directory
        # if installing the verified copy fails.
        # Keep editor-owned directories out of the directory swap. On Windows,
        # the desktop process may retain directory handles after closing a session.
        delivery_path = Path(temp_dir) / "delivery" / tx.project_dir.name
        delivery_path.parent.mkdir()
        try:
            HardwareTransactionManager.create_sandbox(stage.project_dir, delivery_path, lock=tx.lock, pcb_uuid=expected_uuid)
            if saved_hashes != _project_file_hashes(delivery_path):
                raise ValueError("Delivery copy differs from the verified project")
        except (OSError, ValueError) as exc:
            result["reason"] = str(exc)
            return result, None

        previous = Path(temp_dir).with_name(Path(temp_dir).name + "-previous")
        try:
            tx.project_dir.rename(previous)
            try:
                delivery_path.rename(tx.project_dir)
            except OSError:
                previous.rename(tx.project_dir)
                raise
        except OSError as exc:
            if not tx.project_dir.exists():
                raise RuntimeError(f"Could not restore the repair candidate from {previous}") from exc
            result["reason"] = f"Could not install the verified project: {exc}"
            return result, None
        # A cleanup failure should not invalidate the verified output.
        shutil.rmtree(previous, ignore_errors=True)
        tx.refresh(force=True)
        if reopened_render and staged_render.is_file():
            try:
                staged_render.replace(render_path)
            except OSError as exc:
                result["render_error"] = str(exc)
            else:
                result.update(render_png=str(render_path), render_b64=reopened_image)
        result.update(post_save_verified=True, verified_epcb2_sha256=saved_hashes[original_path])
        return result, saved_snapshot


def analyze_project(
    project: PcbProjectModel,
    power_spec: PowerSpec,
    lock: Optional[ConstraintLock] = None,
    *,
    stackup_code: str = "JLC04161H-7628",
    pour_net: Optional[str] = None,
    pour_source_xy: Optional[tuple[float, float]] = None,
    pour_loads: Optional[List[Dict[str, Any]]] = None,
    min_clearance_mil: float = 5.0,
    min_edge_clearance_mil: float = 12.0,
    impedance_tolerance_pct: float = 10.0,
    pour_max_j_a_mm2: float = 35.0,
    include_schematic: bool = False,
    include_crosstalk: bool = False,
    include_pdn: bool = False,
    copper: Optional[CopperModel] = None,
    rail_cache=None,
) -> FullAnalysisSnapshot:
    copper = copper or CopperModel(project)
    solve = rail_cache.solve if rail_cache is not None else solve_ir_drop
    ir = solve_rails(project, power_spec, solve, copper, lock)
    ir.diagnostics["element_violations"] = check_elements(ir, power_spec)
    for rail in ir.diagnostics.get("feedback", {}).get("rails", []):
        if rail["net_name"] != power_spec.net_name:
            ir.diagnostics["element_violations"].extend(rail["violations"])
        if not rail["within_limits"]:
            ir.diagnostics["element_violations"].append(dict(element_id=rail["net_name"], kind="RAIL",
                layer_id=None, field="rail_limits", value=rail["loop_bound_mv"], limit=None))
    lr = analyze_loop_and_return(project, copper=copper)
    dfm = analyze_dfm_geometry(
        project, min_clearance_mil=min_clearance_mil, min_edge_clearance_mil=min_edge_clearance_mil, copper=copper,
    )
    imp = analyze_controlled_impedance(project, stackup_code=stackup_code, tolerance_pct=impedance_tolerance_pct)

    p_fdm: Optional[PourFdmResult] = None
    target_pour_net = pour_net or (
        power_spec.net_name
        if (pour_source_xy is not None or pour_loads is not None)
        else None
    )
    if target_pour_net:
        copper_oz = power_spec.copper_oz or project.copper_oz
        endpoints = None
        if target_pour_net == power_spec.net_name and pour_source_xy is None and pour_loads is None:
            endpoints = ir.endpoints
            if not ir.connectivity_verified:
                p_fdm = unverified_pour_fdm(
                    target_pour_net, "供电端或负载连通性未验证", copper_oz=copper_oz, endpoints=endpoints,
                )
        if p_fdm is None:
            p_fdm = solve_pour_fdm_2d(
                project, net_name=target_pour_net, endpoints=endpoints, copper=copper,
                source_xy=pour_source_xy, loads=pour_loads, copper_oz=copper_oz,
                max_j_a_mm2=pour_max_j_a_mm2, max_drop_mv=power_spec.max_drop_mv,
                max_temp_rise_c=power_spec.max_temp_rise_c,
            )

    pour_diagnostics = {}
    if target_pour_net and p_fdm and p_fdm.verified:
        if target_pour_net == power_spec.net_name and pour_source_xy is None and pour_loads is None:
            pour_diagnostics = ir.diagnostics
        else:
            secondary = PowerSpec(net_name=target_pour_net, source_xy=pour_source_xy,
                                  source_layer_id=p_fdm.layer_id, copper_oz=copper_oz,
                                  loads=[{"layer_id": p_fdm.layer_id, **load} for load in pour_loads or []])
            pour_diagnostics = solve(project, secondary, copper=copper).diagnostics
        if not pour_diagnostics.get("verified"):
            p_fdm = unverified_pour_fdm(target_pour_net, pour_diagnostics.get("reason", "覆铜网格未收敛"),
                                       layer_id=p_fdm.layer_id, copper_oz=copper_oz, endpoints=p_fdm.endpoints)
        else:
            # Keep a single finding for the same limit when both solvers flag it.
            for field, limit, suffix, unit in (
                ("drop_mv", power_spec.max_drop_mv, "VOLTAGE_DROP", "mV"),
                ("temperature_rise_c", power_spec.max_temp_rise_c, "TEMPERATURE_RISE", "°C"),
            ):
                measured = pour_diagnostics[field]
                if measured > limit and not any(f.code == f"POUR_FDM_{suffix}" for f in p_fdm.findings):
                    p_fdm.findings.append(PhysicsFinding(
                        finding_id=f"FVM_{target_pour_net}_{suffix}", engine="IR_DROP",
                        code=f"POUR_FVM_{suffix}", severity="HIGH", net_name=target_pour_net,
                        title=f"覆铜 {target_pour_net} FVM {'压降' if unit == 'mV' else '温升'}超限",
                        measured_value=measured, limit_value=limit, unit=unit,
                        evidence=f"FVM {measured:.4g} {unit} > {limit:g} {unit}",
                    ))
    sch_info = infer_power_loads_from_project(project, nominal_voltage_v=power_spec.nominal_voltage_v) if include_schematic else None
    xtalk = analyze_crosstalk_si(project, stackup_code=stackup_code) if include_crosstalk else None
    pdn = (
        analyze_pdn_peec(
            project,
            net_name=power_spec.net_name,
            nominal_voltage_v=power_spec.nominal_voltage_v,
            transient_current_a=max(ir.total_load_a * 0.5, 0.5),
        )
        if include_pdn
        else None
    )

    all_f = (
        list(ir.findings)
        + (list(p_fdm.findings) if p_fdm else [])
        + list(lr.findings)
        + list(imp.findings)
        + (list(xtalk.findings) if xtalk else [])
        + (list(pdn.findings) if pdn else [])
        + list(dfm.findings)
    )
    return FullAnalysisSnapshot(
        ir_drop=ir,
        loop_return=lr,
        dfm=dfm,
        impedance=imp,
        pour_fdm=p_fdm,
        schematic_info=sch_info,
        crosstalk=xtalk,
        pdn=pdn,
        all_findings=all_f,
        pour_diagnostics=pour_diagnostics,
    )


def _deterministic_choose_next(
    snap: FullAnalysisSnapshot,
    project: PcbProjectModel,
    power_spec: PowerSpec,
    lock: ConstraintLock,
    tried_ops: List[str],
    last_rollback: Optional[TxActionResult],
    allow_probe_rollback: bool = False,
    impedance_tolerance_pct: float = 10.0,
) -> Dict[str, Any]:
    """Deterministic multi-objective policy (also serves as offline CI & reflection baseline)."""
    req_w = max(
        35.0,
        round(ipc_min_width_mil(snap.ir_drop.total_load_a, power_spec.max_temp_rise_c, snap.ir_drop.copper_oz), 1),
    )

    # Reflection branch: if single-layer widening just rolled back due to narrow corridor / clearance DRC, switch to Tier 2 opposite-layer shunt!
    if last_rollback and last_rollback.status == "ROLLED_BACK" and last_rollback.operator in ("force_widen_probe", "widen_trace_in_corridor"):
        tids = last_rollback.params.get("track_ids") or []
        if tids and not lock.forbid_layer_change:
            return {
                "operator": "add_parallel_layer_shunt",
                "params": {"track_ids": tids, "shunt_width_mil": min(max(req_w * 1.15, 65.0), 100.0), "vias_per_end": 4},
                "rationale": "单层安全走廊不足触发 DRC 回滚，切换 Tier 2 异层并联分流铜带 + 过孔阵列以绕开同层死锁信号线。",
            }

    # 1. Hard clearance collisions (< 3.5 mil, excluding fine-pitch pad escape fanouts) -> 45-degree A* reroute
    clr_findings = [
        f for f in snap.dfm.findings
        if f.code == "CLEARANCE_VIOLATION"
        and f.measured_value < 3.5
        and not any(":" in tid for tid in f.target_ids)
    ]
    for cf in clr_findings:
        for tid in cf.target_ids:
            key = f"astar:{tid}"
            if tid in project.tracks and not project.tracks[tid].locked and key not in tried_ops:
                return {
                    "diagnostics_summary": f"检出真实异网短路碰撞：{cf.title}",
                    "alternatives_considered": ["45° 局部 A* 障碍感知重布", "换层绕避"],
                    "operator": "local_astar_reroute",
                    "params": {"track_id": tid},
                    "rationale": f"检测到异网间距冲突（{cf.title}），调用 45° 局部 A* 避障微布线器重布 {tid}。",
                }

    # 1.5. High-voltage creepage (IPC-2221B) or parallel crosstalk -> KiCad PNS 45-deg push-and-shove separation
    sep_findings = [
        f for f in snap.all_findings
        if f.code in ("HV_CREEPAGE_VIOLATION", "CROSSTALK_EXCEEDED") and len(f.target_ids) >= 2
    ]
    for sf in sep_findings:
        t0_id, t1_id = sf.target_ids[0], sf.target_ids[1]
        if t0_id in project.tracks and t1_id in project.tracks:
            # Prefer shoving whichever track is unlocked
            tr0, tr1 = project.tracks[t0_id], project.tracks[t1_id]
            target_id, victim_id = (t0_id, t1_id) if not tr1.locked else ((t1_id, t0_id) if not tr0.locked else ("", ""))
            if victim_id:
                skey = f"shove_sep:{victim_id}"
                if skey not in tried_ops:
                    req_gap = max(20.0, float(sf.limit_value) + 1.0) if sf.code == "HV_CREEPAGE_VIOLATION" else 21.0
                    return {
                        "diagnostics_summary": f"检出 {sf.code}：{sf.title}",
                        "alternatives_considered": ["Tier 1.5 PNS 45° 局部推挤拉大平行间距", "45° A* 绕避重布"],
                        "operator": "push_shove_corridor",
                        "params": {
                            "target_track_id": target_id,
                            "required_width_mil": None,
                            "min_edge_gap_mil": req_gap,
                            "blocker_track_ids": [victim_id],
                        },
                        "rationale": f"检测到 {sf.title}，采用 KiCad PNS 风格 45° 局部推挤将 {victim_id} 推离至 {req_gap:.1f} mil 安全间距。",
                    }

    # 2. Address IR-Drop / thermal hotspots (per-track dedup enables multi-segment power bus healing)
    ir_findings = [f for f in snap.ir_drop.findings if f.code in ("IR_DROP_EXCEEDED", "TRACE_THERMAL_HOTSPOT")]
    if ir_findings:
        cand_tids: List[str] = []
        for f in ir_findings:
            for tid in f.target_ids:
                if tid in project.tracks and not project.tracks[tid].locked and tid not in cand_tids:
                    cand_tids.append(tid)
        # Also include top high-drop/hot track segments from nodal metrics so long multi-bend buses heal completely
        hot_branches = sorted(
            [b for b in snap.ir_drop.branch_metrics if b.kind == "TRACK" and (b.voltage_drop_mv >= 3.0 or b.temp_rise_c > power_spec.max_temp_rise_c)],
            key=lambda b: (b.temp_rise_c > power_spec.max_temp_rise_c, b.voltage_drop_mv),
            reverse=True,
        )
        for b in hot_branches:
            if b.element_id in project.tracks and not project.tracks[b.element_id].locked and b.element_id not in cand_tids:
                cand_tids.append(b.element_id)

        if allow_probe_rollback and "force_widen_probe" not in tried_ops and cand_tids:
            return {
                "diagnostics_summary": f"电源网 {power_spec.net_name} 压降 {snap.ir_drop.max_drop_mv:.1f}mV / 温升 +{snap.ir_drop.max_temp_rise_c:.1f}°C 超标",
                "alternatives_considered": ["单层直接加宽探针（触发 DRC 门禁检验）", "直接切 Tier 2 异层并联分流"],
                "operator": "force_widen_probe",
                "params": {"track_ids": cand_tids[:3], "target_width_mil": min(req_w, 55.0)},
                "rationale": f"首轮尝试直接加宽主功率瓶颈走线 {cand_tids[:3]} 至 {min(req_w, 55.0):.1f} mil 以降低压降与温升。",
            }
        widen_tids = [tid for tid in cand_tids if f"widen:{tid}" not in tried_ops][:6]
        if widen_tids and not lock.forbid_trace_widening:
            return {
                "diagnostics_summary": f"电源网 {power_spec.net_name} 存在 {len(widen_tids)} 段待加宽瓶颈走线",
                "alternatives_considered": ["Tier 1 安全走廊加宽", "Tier 1.5 PNS 局部推挤", "Tier 2 异层并联分流"],
                "operator": "widen_trace_in_corridor",
                "params": {"track_ids": widen_tids, "target_width_mil": min(req_w, 60.0)},
                "rationale": f"沿无碰撞安全走廊加宽主功率走线 {widen_tids} 至 {min(req_w, 60.0):.1f} mil。",
            }
        # Tier 1.5: If single-layer widening could not finish (e.g. single-layer board or unlocked neighbor), try PNS shove
        shove_tids = [tid for tid in cand_tids if f"shove:{tid}" not in tried_ops]
        if shove_tids and not lock.forbid_trace_widening and lock.forbid_layer_change:
            return {
                "diagnostics_summary": f"禁止换层且单层走廊受限，尝试 PNS 局部推挤让出 {shove_tids[0]} 加宽通道",
                "alternatives_considered": ["Tier 1.5 PNS 45° 推挤未锁定邻线", "维持原状"],
                "operator": "push_shove_corridor",
                "params": {"target_track_id": shove_tids[0], "required_width_mil": min(req_w, 60.0), "min_edge_gap_mil": 7.0},
                "rationale": f"受单层约束限制，采用 PNS 45° 局部推挤未锁定邻近信号线以在同层加宽 {shove_tids[0]}。",
            }
        shunt_tids = [tid for tid in cand_tids if f"shunt:{tid}" not in tried_ops][:4]
        if shunt_tids and not lock.forbid_layer_change:
            return {
                "diagnostics_summary": f"单层走廊受限，{power_spec.net_name} 仍有 {len(shunt_tids)} 段超标瓶颈需异层分流",
                "alternatives_considered": ["Tier 2 异层并联分流铜带 + 过孔阵列", "增大铜厚至 2oz"],
                "operator": "add_parallel_layer_shunt",
                "params": {"track_ids": shunt_tids, "shunt_width_mil": min(max(req_w * 1.15, 65.0), 100.0), "vias_per_end": 4},
                "rationale": f"单层宽度仍不足以满足压降/温升上限，对 {shunt_tids} 增加异层并联分流与载流过孔阵列。",
            }

    # 3. 2D pour necking current crowding -> opposite-layer copper bridge; Via overload -> parallel tied via array
    pour = snap.pour_fdm
    pour_findings = [f for f in pour.findings if f.code == "POUR_CURRENT_CROWDING"] if pour and pour.verified else []
    if pour and pour_findings and not lock.forbid_layer_change:
        pf = pour_findings[0]
        bkey = f"bridge:{pf.net_name}"
        if bkey not in tried_ops:
            return {
                "diagnostics_summary": f"2D 覆铜 {pf.net_name} 在 {pf.location_mil} 出现缩颈电流拥挤（{pf.measured_value} A/mm²）",
                "alternatives_considered": ["Tier 2 异层宽幅跨桥铜带 + 对称过孔阵列", "仅在热点打散点过孔"],
                "operator": "bridge_pour_neck",
                "params": {
                    "net_name": pf.net_name, "pour_layer_id": pour.layer_id,
                    "hotspot_xy": list(pf.location_mil), "bridge_width_mil": 120.0, "span_mil": 190.0,
                },
                "rationale": f"检测到覆铜缩颈电流拥挤（{pf.title}），跨槽铺设异层宽幅并联跨桥铜带与过孔阵列解除缩颈。",
            }

    via_findings = [f for f in snap.all_findings if f.code == "VIA_CURRENT_OVERLOAD"]
    if via_findings and not lock.forbid_layer_change:
        for vf in via_findings:
            gx, gy = round(vf.location_mil[0] / 30.0) * 30, round(vf.location_mil[1] / 30.0) * 30
            vkey = f"via_array:{gx},{gy}"
            if vkey not in tried_ops:
                return {
                    "diagnostics_summary": f"过孔 {vf.target_ids} 载流温升超标（+{vf.measured_value}°C）",
                    "alternatives_considered": ["就近补打 4 颗带短粗 tie-stub 并联过孔阵列", "仅加宽走线"],
                    "operator": "add_via_array",
                    "params": {"net_name": vf.net_name, "anchor_xy": list(vf.location_mil), "count": 4},
                    "rationale": f"过孔温升超标（{vf.title}），在 {vf.location_mil} 补打 4 颗带顶/底层短线并联的载流过孔阵列分流。",
                }

    # 4. Controlled impedance tuning (JLCPCB real stackup) — skip fully locked pairs
    for item in snap.impedance.items:
        key = f"imp:{item.net_name}"
        unlocked_tids = [tid for tid in item.track_ids if tid in project.tracks and not project.tracks[tid].locked]
        if abs(item.error_pct) > impedance_tolerance_pct and unlocked_tids and key not in tried_ops:
            return {
                "operator": "tune_impedance_width",
                "params": {"track_ids": unlocked_tids, "target_width_mil": item.recommended_width_mil},
                "rationale": f"{item.net_name} 阻抗偏差 {item.error_pct:+.1f}%（叠层 {item.stackup_code}），精确调整线宽至 {item.recommended_width_mil} mil。",
            }

    # 5. Tier 1 Silkscreen & board-edge DFM cleanup (low-perturbation before relocating components)
    if (snap.dfm.silk_on_pad_violations > 0 or snap.dfm.edge_violations > 0) and _dfm_cleanup_key(snap) not in tried_ops:
        return {
            "diagnostics_summary": f"存在 {snap.dfm.silk_on_pad_violations} 处丝印压焊盘与 {snap.dfm.edge_violations} 处板边越界",
            "alternatives_considered": ["Tier 1 丝印八向自动避让 + 板边内移", "人工隐藏丝印"],
            "operator": "fix_silkscreen_and_dfm",
            "params": {},
            "rationale": "清理丝印压焊盘并内移越界板边走线以满足嘉立创量产 DFM 规范。",
        }

    # 6. Split-plane & layer-transition return vias (Tier 1 stitching before Tier 3 component relocation)
    trans_by_id = {lt.via_id: lt for lt in getattr(snap.loop_return, "layer_transitions", ()) or ()}
    detour_by_id = {d.track_id: d for d in getattr(snap.loop_return, "geodesic_detours", ()) or ()}
    ret_via_findings = [
        f for f in snap.loop_return.findings
        if f.code in ("SPLIT_PLANE_CROSSING", "LAYER_TRANSITION_NO_RETURN_VIA")
    ]
    for sf in ret_via_findings:
        key = f"return_via:{round(sf.location_mil[0])},{round(sf.location_mil[1])}"
        if key in tried_ops:
            continue
        params: Dict[str, Any] = {"location_mil": list(sf.location_mil), "gnd_net": "GND", "count": 2}
        if sf.code == "SPLIT_PLANE_CROSSING" and sf.target_ids:
            det = detour_by_id.get(sf.target_ids[0])
            if det is not None and getattr(det, "ref_net", None):
                params["gnd_net"] = det.ref_net
        elif sf.code == "LAYER_TRANSITION_NO_RETURN_VIA" and sf.target_ids:
            lt = trans_by_id.get(sf.target_ids[0])
            if lt is not None:
                if lt.return_kind != "stitching_via":
                    continue
                params["gnd_net"] = lt.ref_from_net
                params["target_layers"] = [lt.ref_from_layer, lt.ref_to_layer]
        return {
            "diagnostics_summary": sf.title,
            "alternatives_considered": ["铜面实证就近补打回流缝合过孔（最小化 ΔL）", "整段改层重布"],
            "operator": "add_return_stitching_via",
            "params": params,
            "rationale": f"关键信号 {sf.net_name} 回流不连续，在 {sf.location_mil} 附近验证目标参考双层铜皮并补打 {params['gnd_net']} 回流缝合过孔。",
        }

    # 7. Tier 3 Decoupling cap relocation (skip locked caps)
    locked_des = {d.strip().upper() for d in lock.locked_designators}
    loop_findings = [f for f in snap.loop_return.findings if f.code == "DECOUPLING_LOOP_TOO_LARGE"]
    for lf in loop_findings:
        key = f"relocate:{lf.target_ids[0]}"
        if key in tried_ops:
            continue
        comp_obj = project.components.get(lf.target_ids[0])
        if comp_obj and (comp_obj.locked or comp_obj.designator.strip().upper() in locked_des):
            continue
        metric = next((m for m in snap.loop_return.decoupling_loops if m.cap_id == lf.target_ids[0]), None)
        if metric:
            return {
                "diagnostics_summary": f"去耦电容 {metric.cap_designator} 距 {metric.ic_designator} 环路面积达 {metric.loop_area_mm2} mm²",
                "alternatives_considered": ["Tier 3 挪近去耦电容并 45° A* 重连", "仅增补局部过孔"],
                "operator": "relocate_decoupling_cap",
                "params": {
                    "cap_id": metric.cap_id,
                    "target_ic_pwr_xy": list(metric.ic_power_pad_xy),
                    "target_ic_gnd_xy": list(metric.ic_gnd_pad_xy),
                    "power_net": metric.power_net,
                },
                "rationale": f"将远置去耦电容 {metric.cap_designator} 贴近 {metric.ic_designator} 电源/地焊盘并通过 45° A* 重连以缩减环路电感。",
            }

    return {"operator": "DONE", "params": {}, "rationale": "所有物理指标、受控阻抗与 DFM 违例均已收敛达标。"}


def _dfm_cleanup_key(snapshot: FullAnalysisSnapshot) -> str:
    findings = sorted(
        (finding.code, tuple(finding.target_ids), finding.location_mil)
        for finding in snapshot.dfm.findings
        if finding.code in ("SILKSCREEN_ON_PAD", "BOARD_EDGE_VIOLATION")
    )
    return f"fix_silkscreen_and_dfm:{findings!r}"


def _new_findings(before: List[PhysicsFinding], after: List[PhysicsFinding]) -> List[PhysicsFinding]:
    def identity(finding: PhysicsFinding) -> tuple[str, tuple[str, ...]]:
        return finding.code, tuple(sorted(finding.target_ids))

    existing = Counter(identity(finding) for finding in before)
    added = []
    for finding in after:
        key = identity(finding)
        if existing[key]:
            existing[key] -= 1
        else:
            added.append(finding)
    return added


def _resolve_track_id(project: PcbProjectModel, raw_id: Any) -> str:
    """Resolve an exact track ID, or unambiguously recover from LLM long-zero-run / prefix slips."""
    tid = str(raw_id or "").strip()
    if not tid or tid in project.tracks:
        return tid
    # 1. Unique prefix match (e.g. 8-char truncated hex ID from summary text)
    if len(tid) >= 6:
        pref = [k for k in project.tracks if k.startswith(tid)]
        if len(pref) == 1:
            return pref[0]
    # 2. Unique zero-run-collapsed match (e.g. c201000000005 -> c201000000000005)
    norm = re.sub(r"0{2,}", "0", tid)
    if norm != tid:
        zmatch = [k for k in project.tracks if re.sub(r"0{2,}", "0", k) == norm]
        if len(zmatch) == 1:
            return zmatch[0]
    return tid


def _resolve_track_ids(project: PcbProjectModel, raw_ids: Any) -> List[str]:
    if not raw_ids:
        return []
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    out: List[str] = []
    for item in raw_ids:
        r = _resolve_track_id(project, item)
        if r and r not in out:
            out.append(r)
    return out


def _dispatch_operator(tx: HardwareTransactionManager, op_name: str, params: Dict[str, Any]) -> OperatorOutput:
    if op_name == "widen_trace_in_corridor":
        return op_widen_trace_in_corridor(
            tx,
            track_ids=_resolve_track_ids(tx.project, params.get("track_ids") or params.get("track_id")),
            target_width_mil=float(params.get("target_width_mil", 40.0)),
        )
    if op_name == "force_widen_probe":
        return op_force_widen_probe(
            tx,
            track_ids=_resolve_track_ids(tx.project, params.get("track_ids") or params.get("track_id")),
            target_width_mil=float(params.get("target_width_mil", 50.0)),
        )
    if op_name == "add_parallel_layer_shunt":
        return op_add_parallel_layer_shunt(
            tx,
            track_ids=_resolve_track_ids(tx.project, params.get("track_ids") or params.get("track_id")),
            shunt_width_mil=float(params.get("shunt_width_mil", 40.0)),
            vias_per_end=int(params.get("vias_per_end", 3)),
        )
    if op_name == "add_via_array":
        axy = params.get("anchor_xy", [0.0, 0.0])
        return op_add_via_array(
            tx,
            net_name=str(params.get("net_name", "")),
            anchor_xy=(float(axy[0]), float(axy[1])),
            count=int(params.get("count", 4)),
        )
    if op_name == "bridge_pour_neck":
        hxy = params.get("hotspot_xy", [0.0, 0.0])
        layer_id = params.get("pour_layer_id")
        if layer_id is None:
            return OperatorOutput(False, op_name, 0, [], "缺少覆铜求解验证的目标层", {})
        return op_bridge_pour_neck(
            tx,
            net_name=str(params.get("net_name", "")),
            hotspot_xy=(float(hxy[0]), float(hxy[1])),
            pour_layer_id=layer_id,
            bridge_width_mil=float(params.get("bridge_width_mil", 120.0)),
            span_mil=float(params.get("span_mil", 190.0)),
            vias_per_end=int(params.get("vias_per_end", 6)),
        )
    if op_name == "add_return_stitching_via":
        lxy = params.get("location_mil", [0.0, 0.0])
        kwargs: Dict[str, Any] = {
            "location_mil": (float(lxy[0]), float(lxy[1])),
            "gnd_net": str(params.get("gnd_net", "GND")),
            "count": int(params.get("count", 2)),
        }
        if params.get("target_layers"):
            kwargs["target_layers"] = [int(lid) for lid in params["target_layers"]]
        if params.get("hole_mil") is not None:
            kwargs["hole_mil"] = float(params["hole_mil"])
        if params.get("via_diam_mil") is not None:
            kwargs["via_diam_mil"] = float(params["via_diam_mil"])
        if params.get("search_radius_mil") is not None:
            kwargs["search_radius_mil"] = float(params["search_radius_mil"])
        return op_add_return_stitching_via(tx, **kwargs)
    if op_name == "tune_impedance_width":
        tids = _resolve_track_ids(tx.project, params.get("track_ids"))
        net_label = str(params.get("net_name") or "").strip()
        if not tids and net_label:
            parts = [p.strip() for p in net_label.split("/") if p.strip()]
            tids = [tr.line_id for tr in tx.project.tracks.values() if tr.net_name in parts and not tr.locked]
        return op_tune_impedance_width(
            tx,
            track_ids=tids,
            target_width_mil=float(params.get("target_width_mil", 8.0)),
        )
    if op_name == "local_astar_reroute":
        raw_tid = params.get("track_id")
        if not raw_tid and params.get("track_ids"):
            raw_tid = list(params["track_ids"])[0]
        return op_local_astar_reroute(
            tx,
            track_id=_resolve_track_id(tx.project, raw_tid),
        )
    if op_name == "push_shove_corridor":
        rw = params.get("required_width_mil")
        bids = params.get("blocker_track_ids")
        return op_push_shove_corridor(
            tx,
            target_track_id=_resolve_track_id(tx.project, params.get("target_track_id") or params.get("track_id")),
            required_width_mil=float(rw) if rw is not None else None,
            min_edge_gap_mil=float(params.get("min_edge_gap_mil", 7.0)),
            blocker_track_ids=_resolve_track_ids(tx.project, bids) if bids else None,
        )
    if op_name == "fix_silkscreen_and_dfm":
        return op_fix_silkscreen_and_dfm(
            tx,
            min_edge_clearance_mil=float(params.get("min_edge_clearance_mil", 15.0)),
        )
    if op_name == "relocate_decoupling_cap":
        pxy = params.get("target_ic_pwr_xy", [0.0, 0.0])
        gxy = params.get("target_ic_gnd_xy", [0.0, 0.0])
        return op_relocate_decoupling_cap(
            tx,
            cap_id=str(params.get("cap_id", "")),
            target_ic_pwr_xy=(float(pxy[0]), float(pxy[1])),
            target_ic_gnd_xy=(float(gxy[0]), float(gxy[1])),
            power_net=str(params.get("power_net", "VCC")),
        )
    return OperatorOutput(False, op_name, 0, [], f"Unknown operator: {op_name}", {})


def run_healing_loop(
    src_project_dir: str | Path,
    sandbox_dir: str | Path,
    power_spec: PowerSpec,
    lock: Optional[ConstraintLock] = None,
    *,
    llm_client: Optional[UnifiedLLMClient] = None,
    bridge: Optional[LcedaBridge] = None,
    stackup_code: str = "JLC04161H-7628",
    pour_net: Optional[str] = None,
    pour_source_xy: Optional[tuple[float, float]] = None,
    pour_loads: Optional[List[Dict[str, Any]]] = None,
    expected_pcb_uuid: Optional[str] = None,
    min_clearance_mil: float = 5.0,
    min_edge_clearance_mil: float = 12.0,
    impedance_tolerance_pct: float = 10.0,
    pour_max_j_a_mm2: float = 35.0,
    verify_with_cli_drc: bool = False,
    validate_v3_format: bool = True,
    max_rounds: int = 10,
    demonstrate_rollback_probe: bool = False,
) -> HealingRunResult:
    """Execute full closed-loop Diagnose -> Plan -> Mutate -> Verify -> Rollback/Reflect cycle."""
    t0 = time.perf_counter()
    active_lock = lock or ConstraintLock()
    tx = HardwareTransactionManager.create_sandbox(src_project_dir, sandbox_dir, lock=active_lock, pcb_uuid=expected_pcb_uuid)
    eda_bridge = bridge or LcedaBridge()
    pcb_uuid = tx.project.pcb_doc_uuid
    initial_lock_checkpoint = tx.begin(label="initial_locks") if verify_with_cli_drc else None

    sha_before = sha256_file(tx.epcb2_path)
    effective_limits = {
        "min_clearance_mil": min_clearance_mil,
        "min_edge_clearance_mil": min_edge_clearance_mil,
        "impedance_tolerance_pct": impedance_tolerance_pct,
        "pour_max_j_a_mm2": pour_max_j_a_mm2,
    }

    def analyze_board(project: PcbProjectModel, *, include_schematic: bool = False,
                      copper: Optional[CopperModel] = None) -> FullAnalysisSnapshot:
        return analyze_project(
            project, power_spec, lock=active_lock, stackup_code=stackup_code, pour_net=pour_net,
            pour_source_xy=pour_source_xy, pour_loads=pour_loads, include_schematic=include_schematic,
            copper=copper, **effective_limits,
        )

    effective_power_limits = {**effective_limits, "max_drop_mv": power_spec.max_drop_mv,
                              "max_temp_rise_c": power_spec.max_temp_rise_c}
    initial_copper = current_copper = CopperModel(tx.project)
    before_snap = analyze_board(tx.project, include_schematic=True, copper=initial_copper)

    cli_before_info: Optional[Dict[str, Any]] = None
    cli_after_info: Optional[Dict[str, Any]] = None
    artifacts_dir = Path(sandbox_dir).resolve().parent
    if verify_with_cli_drc and eda_bridge.available and pcb_uuid:
        with tempfile.TemporaryDirectory(prefix=".physpcb-before-", dir=artifacts_dir, ignore_cleanup_errors=True) as temp_dir:
            before_copy = HardwareTransactionManager.create_sandbox(
                tx.project_dir, Path(temp_dir) / tx.project_dir.name, lock=active_lock, pcb_uuid=pcb_uuid,
            )
            cli_before_info = eda_bridge.verify_and_render_with_cli(
                before_copy.project_dir,
                expected_pcb_uuid=pcb_uuid,
                rebuild_pour=False,
                save_after_rebuild=False,
                render_png_path=artifacts_dir / "cli_before_render.png",
                headless=True,
            )

    use_llm = llm_client is not None and llm_client.configured
    decision_source = (
        f"llm:{llm_client.spec.vendor}/{llm_client.spec.model}" if use_llm and llm_client else "deterministic_planner"
    )

    if not before_snap.ir_drop.feasible:
        elapsed = round(time.perf_counter() - t0, 3)
        timeline = [
            TxActionResult(
                round_index=1,
                tx_id="feasibility_guard_001",
                operator="FEASIBILITY_GUARD",
                params={"net": power_spec.net_name, "load_a": before_snap.ir_drop.total_load_a},
                status="REJECTED_INFEASIBLE",
                records_appended=0,
                format_valid=True,
                cli_drc_errors=None,
                lock_displacement_mm=0.0,
                reason="; ".join(before_snap.ir_drop.feasibility_notes),
                metrics_before=before_snap.summary_metrics(),
                metrics_after=before_snap.summary_metrics(),
            )
        ]
        return HealingRunResult(
            status="REJECTED_INFEASIBLE",
            project_name=Path(src_project_dir).name,
            sandbox_dir=str(Path(sandbox_dir).resolve()),
            decision_source=decision_source,
            elapsed_s=elapsed,
            sha256_before=sha_before,
            sha256_after=sha256_file(tx.epcb2_path),
            lock_displacement_mm=0.0,
            cli_drc_verified=False,
            cli_drc_errors=None,
            before=before_snap,
            after=before_snap,
            timeline=timeline,
            feasibility_notes=before_snap.ir_drop.feasibility_notes,
            cli_before=cli_before_info,
            cli_after={
                "requested": True,
                "expected_pcb_uuid": pcb_uuid,
                "post_save_verified": False,
                "reason": "Final official DRC was skipped because the feasibility guard rejected the repair",
            } if verify_with_cli_drc else None,
            source_project_dir=str(Path(src_project_dir).resolve()),
            pcb_uuid=pcb_uuid,
            epcb2_path=str(tx.epcb2_path),
            physical_status="REJECTED_INFEASIBLE",
            topology=compare_topology(initial_copper, initial_copper).summary(),
            effective_limits=effective_power_limits,
        )

    current_snap = before_snap
    planning_sources = []
    timeline: List[TxActionResult] = []
    tried_ops: List[str] = []
    last_rollback: Optional[TxActionResult] = None
    max_lock_disp_mm = 0.0
    cli_drc_verified = False
    cli_drc_errors: Optional[int] = None

    for round_idx in range(1, max_rounds + 1):
        decision: Optional[Dict[str, Any]] = None
        step_source = decision_source
        if use_llm and llm_client is not None:
            req_w = round(
                max(35.0, ipc_min_width_mil(current_snap.ir_drop.total_load_a, power_spec.max_temp_rise_c, current_snap.ir_drop.copper_oz)),
                1,
            )
            imp_actionable = [
                {
                    "net_name": it.net_name,
                    "mode": it.mode,
                    "measured_ohm": it.measured_ohm,
                    "target_ohm": it.target_ohm,
                    "error_pct": it.error_pct,
                    "recommended_width_mil": it.recommended_width_mil,
                    "unlocked_track_count": sum(1 for tid in it.track_ids if tid in tx.project.tracks and not tx.project.tracks[tid].locked),
                }
                for it in current_snap.impedance.items
                if abs(it.error_pct) > impedance_tolerance_pct
                and any(tid in tx.project.tracks and not tx.project.tracks[tid].locked for tid in it.track_ids)
            ]
            severe_clr = [
                {
                    "finding_id": f.finding_id,
                    "title": f.title,
                    "measured_mil": f.measured_value,
                    "unlocked_track_ids": [tid for tid in f.target_ids if tid in tx.project.tracks and not tx.project.tracks[tid].locked],
                }
                for f in current_snap.dfm.findings
                if f.code == "CLEARANCE_VIOLATION" and f.measured_value < 3.5 and not any(":" in tid for tid in f.target_ids)
            ][:4]
            ir_summary = [
                {
                    "code": f.code,
                    "title": f.title,
                    "net_name": f.net_name,
                    "target_ids": [tid for tid in f.target_ids if tid in tx.project.tracks and not tx.project.tracks[tid].locked][:5],
                    "location_mil": list(f.location_mil) if f.location_mil else None,
                }
                for f in (list(current_snap.ir_drop.findings) + (list(current_snap.pour_fdm.findings) if current_snap.pour_fdm else []))
            ][:5]
            split_summary = [
                {"code": f.code, "net_name": f.net_name, "location_mil": list(f.location_mil)}
                for f in current_snap.loop_return.findings
                if f.code in ("SPLIT_PLANE_CROSSING", "LAYER_TRANSITION_NO_RETURN_VIA")
            ][:5]
            ctx = {
                "round": round_idx,
                "power_net": power_spec.net_name,
                "limits": {"max_drop_mv": power_spec.max_drop_mv, "max_temp_rise_c": power_spec.max_temp_rise_c, "recommended_ipc_width_mil": req_w},
                "demonstrate_rollback_probe": demonstrate_rollback_probe,
                "metrics": current_snap.summary_metrics(),
                "ir_and_pour_findings": ir_summary,
                "actionable_impedance_mismatches": imp_actionable,
                "severe_track_clearances": severe_clr,
                "silk_and_edge_counts": {"silk_on_pad": current_snap.dfm.silk_on_pad_violations, "board_edge": current_snap.dfm.edge_violations},
                "split_plane_crossings": split_summary,
                "lock": asdict(active_lock),
                "tried_ops": tried_ops[-12:],
                "last_rollback": (
                    {"operator": last_rollback.operator, "params": last_rollback.params, "reason": last_rollback.reason}
                    if last_rollback
                    else None
                ),
            }
            try:
                decision = llm_client.complete_json(SYSTEM_PLANNER_PROMPT, json.dumps(ctx, ensure_ascii=False))
                step_source = f"llm:{llm_client.spec.vendor}/{llm_client.spec.model}"
            except Exception as exc:
                decision = None
                step_source = f"fallback:deterministic_planner (llm_err={type(exc).__name__})"

        if decision is None:
            decision = _deterministic_choose_next(
                current_snap,
                tx.project,
                power_spec,
                active_lock,
                tried_ops,
                last_rollback,
                allow_probe_rollback=demonstrate_rollback_probe,
                impedance_tolerance_pct=impedance_tolerance_pct,
            )
            if not step_source.startswith("fallback:"):
                step_source = "deterministic_planner"

        planning_sources.append(step_source)
        op_name = str(decision.get("operator", "DONE"))
        params = dict(decision.get("params") or {})
        rationale = str(decision.get("rationale") or "")
        reasoning_trace = {
            "diagnostics_summary": str(decision.get("diagnostics_summary") or rationale),
            "alternatives_considered": list(decision.get("alternatives_considered") or []),
            "source": step_source,
        }

        if op_name == "DONE":
            break

        if op_name == "relocate_decoupling_cap":
            tried_ops.append(f"relocate:{params.get('cap_id')}")
        elif op_name == "add_return_stitching_via":
            loc = params.get("location_mil") or [0.0, 0.0]
            tried_ops.append(f"return_via:{round(float(loc[0]))},{round(float(loc[1]))}")
        elif op_name == "local_astar_reroute":
            tried_ops.append(f"astar:{params.get('track_id')}")
        elif op_name == "tune_impedance_width":
            if params.get("net_name"):
                tried_ops.append(f"imp:{params.get('net_name')}")
            tids_key = ",".join(sorted(str(x) for x in params.get("track_ids", [])))
            if tids_key:
                tried_ops.append(f"imp:{tids_key}")
            for it in current_snap.impedance.items:
                if set(it.track_ids) & set(params.get("track_ids", [])):
                    tried_ops.append(f"imp:{it.net_name}")
        elif op_name == "widen_trace_in_corridor":
            for tid in params.get("track_ids", []):
                tried_ops.append(f"widen:{tid}")
        elif op_name == "add_parallel_layer_shunt":
            for tid in params.get("track_ids", []):
                tried_ops.append(f"shunt:{tid}")
        elif op_name == "add_via_array":
            axy = params.get("anchor_xy") or [0.0, 0.0]
            gx, gy = round(float(axy[0]) / 30.0) * 30, round(float(axy[1]) / 30.0) * 30
            tried_ops.append(f"via_array:{gx},{gy}")
        elif op_name == "bridge_pour_neck":
            pour = current_snap.pour_fdm
            params["pour_layer_id"] = (
                pour.layer_id if pour and pour.verified and params.get("net_name") == pour.net_name else None
            )
            tried_ops.append(f"bridge:{params.get('net_name', '')}")
        elif op_name == "push_shove_corridor":
            if params.get("required_width_mil") is not None:
                tried_ops.append(f"shove:{params.get('target_track_id', '')}")
            else:
                for bid in params.get("blocker_track_ids") or []:
                    tried_ops.append(f"shove_sep:{bid}")
        elif op_name == "fix_silkscreen_and_dfm":
            tried_ops.append(_dfm_cleanup_key(current_snap))
        else:
            tried_ops.append(op_name)

        metrics_before = current_snap.summary_metrics()
        cp = tx.begin(label=op_name)
        op_res = _dispatch_operator(tx, op_name, params)

        if not op_res.ok or op_res.records_appended == 0:
            tx.rollback(cp)
            rb = TxActionResult(
                round_index=round_idx,
                tx_id=cp.tx_id,
                operator=op_name,
                params=params,
                status="ROLLED_BACK",
                records_appended=0,
                format_valid=True,
                cli_drc_errors=None,
                lock_displacement_mm=0.0,
                reason=f"{rationale} -> 算子受限未执行: {op_res.summary}",
                reasoning_trace=reasoning_trace,
                metrics_before=metrics_before,
                metrics_after=metrics_before,
            )
            timeline.append(rb)
            last_rollback = rb
            continue

        fmt_ok = True
        fmt_msg = ""
        if validate_v3_format and eda_bridge.available:
            val_res = eda_bridge.validate_file(tx.epcb2_path, lenient=True)
            fmt_ok = val_res.ok
            if not fmt_ok:
                fmt_msg = f"format validate failed: {str(val_res.data)[:200]}"

        lock_ok, disp_mm, lock_viols = tx.verify_lock_integrity(cp)
        max_lock_disp_mm = max(max_lock_disp_mm, disp_mm)

        candidate_copper = current_copper.updated(tx.project)
        diff = compare_topology(current_copper, candidate_copper)
        reasoning_trace["topology"] = diff.summary()
        after_snap = analyze_board(tx.project, copper=candidate_copper)
        new_findings = _new_findings(current_snap.dfm.findings, after_snap.dfm.findings)
        new_pour_findings = _new_findings(
            current_snap.pour_fdm.findings if current_snap.pour_fdm else [],
            after_snap.pour_fdm.findings if after_snap.pour_fdm else [],
        )
        regressions = element_regressions(
            getattr(current_snap.ir_drop, "diagnostics", {}).get("element_violations", []),
            getattr(after_snap.ir_drop, "diagnostics", {}).get("element_violations", []),
        )
        drc_ok = not new_findings and not new_pour_findings and not regressions
        connectivity_ok = not current_snap.ir_drop.connectivity_verified or after_snap.ir_drop.connectivity_verified
        if current_snap.pour_fdm and current_snap.pour_fdm.verified:
            connectivity_ok = connectivity_ok and bool(after_snap.pour_fdm and after_snap.pour_fdm.verified)
        round_drc_errs: Optional[int] = after_snap.dfm.clearance_violations
        drc_detail = ""
        if new_findings:
            drc_detail = f"New DFM violation (+{len(new_findings)}): " + new_findings[0].evidence
        if regressions:
            drc_detail += f" 新增或加重元件过载 {regressions[0]}"
        pour_detail = " | ".join(f"新增覆铜检查问题 {f.code} · {f.title}" for f in new_pour_findings)

        if not (fmt_ok and lock_ok and drc_ok and connectivity_ok and diff.preserved):
            tx.rollback(cp)
            connectivity_detail = "" if connectivity_ok else "修复后电源路径无法验证"
            topology_detail = ""
            if not diff.preserved:
                topology_detail = "拓扑保护拦截 " + ", ".join(
                    [issue["net"] for issue in diff.lost]
                    + [f"L{lid} {a} ↔ {b}" for lid, a, b in diff.new_shorts]
                    + sorted(set(diff.unverified_after) - set(diff.unverified_before))
                )
            fail_reason = " | ".join(x for x in [fmt_msg, "; ".join(lock_viols), drc_detail, pour_detail, connectivity_detail, topology_detail] if x)
            rb = TxActionResult(
                round_index=round_idx,
                tx_id=cp.tx_id,
                operator=op_name,
                params=params,
                status="ROLLED_BACK",
                records_appended=op_res.records_appended,
                format_valid=fmt_ok,
                cli_drc_errors=round_drc_errs,
                lock_displacement_mm=disp_mm,
                reason=f"{rationale} -> 门禁拦截并 O(1) 事务回滚: {fail_reason}",
                metrics_before=metrics_before,
                metrics_after=metrics_before,
                appended_lines=op_res.appended_lines,
                reasoning_trace=reasoning_trace,
            )
            timeline.append(rb)
            last_rollback = rb
            continue

        current_snap = after_snap
        current_copper = candidate_copper
        last_rollback = None
        timeline.append(
            TxActionResult(
                round_index=round_idx,
                tx_id=cp.tx_id,
                operator=op_name,
                params=params,
                status="COMMITTED",
                records_appended=op_res.records_appended,
                format_valid=fmt_ok,
                cli_drc_errors=round_drc_errs,
                lock_displacement_mm=disp_mm,
                reason=f"{rationale} -> {op_res.summary}",
                metrics_before=metrics_before,
                metrics_after=current_snap.summary_metrics(),
                appended_lines=op_res.appended_lines,
                reasoning_trace=reasoning_trace,
            )
        )

    if initial_lock_checkpoint is not None:
        cli_after_info, saved_snapshot = _verify_saved_project(
            tx, eda_bridge, pcb_uuid, initial_lock_checkpoint,
            analyze_board,
            artifacts_dir / "cli_after_render.png",
            current_copper, initial_copper,
        )
        cli_drc_errors = cli_after_info.get("total_drc_errors")
        if saved_snapshot is not None:
            current_snap = saved_snapshot
            current_copper = CopperModel(tx.project)
            cli_drc_verified = True

    topology = compare_topology(initial_copper, current_copper)
    actionable_imp_viols = [
        f for f in current_snap.impedance.findings
        if any(tid in tx.project.tracks and not tx.project.tracks[tid].locked for tid in f.target_ids)
    ]
    pour = getattr(current_snap, "pour_fdm", None)
    pour_ok = pour is None or (pour.verified and not pour.findings)
    primary = current_snap.ir_drop
    solved = getattr(primary, "diagnostics", {})
    physical_status = "HEALED" if (
        primary.connectivity_verified
        and solved.get("verified", True)
        and not solved.get("element_violations")
        and solved.get("drop_mv", primary.max_drop_mv) <= power_spec.max_drop_mv
        and solved.get("temperature_rise_c", primary.max_temp_rise_c) <= power_spec.max_temp_rise_c
        and current_snap.dfm.total_violations == 0
        and len(actionable_imp_viols) == 0
        and pour_ok
        and topology.preserved
    ) else "PARTIAL"
    final_status = "PARTIAL" if verify_with_cli_drc and not cli_drc_verified else physical_status

    return HealingRunResult(
        status=final_status,
        project_name=Path(src_project_dir).name,
        sandbox_dir=str(Path(sandbox_dir).resolve()),
        decision_source=decision_source,
        elapsed_s=round(time.perf_counter() - t0, 3),
        sha256_before=sha_before,
        sha256_after=sha256_file(tx.epcb2_path),
        lock_displacement_mm=round(max_lock_disp_mm, 5),
        cli_drc_verified=cli_drc_verified,
        cli_drc_errors=cli_drc_errors,
        before=before_snap,
        after=current_snap,
        planning_sources=planning_sources,
        timeline=timeline,
        cli_before=cli_before_info,
        cli_after=cli_after_info,
        source_project_dir=str(Path(src_project_dir).resolve()),
        pcb_uuid=pcb_uuid,
        epcb2_path=str(tx.epcb2_path),
        physical_status=physical_status,
        topology=topology.summary(),
        effective_limits=effective_power_limits,
    )
