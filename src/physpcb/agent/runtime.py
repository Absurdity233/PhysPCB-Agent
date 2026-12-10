"""Multi-Agent Closed-Loop PCB Physics Healing Runtime.

Orchestrates:
1. Full 3-engine physics analysis (IR-Drop/Thermal + Loop/Return + DFM Geometry)
2. Feasibility Guard (rejects physically impossible constraints with 0-byte mutation)
3. Iterative Plan -> Checkpoint -> Mutate -> Multi-Gate Verify -> Commit / Rollback+Reflect
4. Evidence bundle assembly (SHA-256 hashes, before/after SVGs, auditable timeline)
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from physpcb.agent.providers import UnifiedLLMClient
from physpcb.lceda_bridge import LcedaBridge
from physpcb.models import (
    ConstraintLock,
    PcbProjectModel,
    PhysicsFinding,
    PowerSpec,
    TxActionResult,
)
from physpcb.operators import (
    OperatorOutput,
    op_add_parallel_layer_shunt,
    op_add_return_stitching_via,
    op_add_via_array,
    op_fix_silkscreen_and_dfm,
    op_force_widen_probe,
    op_relocate_decoupling_cap,
    op_widen_trace_in_corridor,
)
from physpcb.physics.dfm_geom import DfmReport, analyze_dfm_geometry
from physpcb.physics.ir_drop import IrDropReport, ipc_min_width_mil, solve_ir_drop
from physpcb.physics.loop_return import LoopReturnReport, analyze_loop_and_return
from physpcb.tx_engine import HardwareTransactionManager, sha256_file

SYSTEM_PLANNER_PROMPT = """You are PhysPCB-Agent, a senior PCB Power-Integrity, Thermal & DFM optimization agent for JLCEDA Pro (.eprj3).
Given deterministic physics findings, constraint locks, and any prior rollback diagnostics, choose the SINGLE best next physical repair operator.
Available operators:
- "widen_trace_in_corridor": {"track_ids": [...], "target_width_mil": float}
- "add_parallel_layer_shunt": {"track_ids": [...], "shunt_width_mil": float, "vias_per_end": int}
- "add_via_array": {"net_name": str, "anchor_xy": [x, y], "count": int}
- "add_return_stitching_via": {"location_mil": [x, y], "gnd_net": "GND", "count": int}
- "fix_silkscreen_and_dfm": {}
- "relocate_decoupling_cap": {"cap_id": str, "target_ic_pwr_xy": [x, y], "target_ic_gnd_xy": [x, y], "power_net": str}
- "DONE": {}
Return STRICT JSON: {"operator": "<name>", "params": {...}, "rationale": "<one concise Chinese sentence>"}."""


@dataclass
class FullAnalysisSnapshot:
    ir_drop: IrDropReport
    loop_return: LoopReturnReport
    dfm: DfmReport
    all_findings: List[PhysicsFinding] = field(default_factory=list)

    def summary_metrics(self) -> Dict[str, float]:
        return {
            "max_drop_mv": self.ir_drop.max_drop_mv,
            "max_temp_rise_c": self.ir_drop.max_temp_rise_c,
            "avg_loop_area_mm2": self.loop_return.avg_loop_area_mm2,
            "split_crossings": float(self.loop_return.split_crossing_count),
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


def analyze_project(
    project: PcbProjectModel,
    power_spec: PowerSpec,
    lock: Optional[ConstraintLock] = None,
) -> FullAnalysisSnapshot:
    ir = solve_ir_drop(project, power_spec, lock=lock)
    lr = analyze_loop_and_return(project)
    dfm = analyze_dfm_geometry(project)
    all_f = list(ir.findings) + list(lr.findings) + list(dfm.findings)
    return FullAnalysisSnapshot(ir_drop=ir, loop_return=lr, dfm=dfm, all_findings=all_f)


def _deterministic_choose_next(
    snap: FullAnalysisSnapshot,
    power_spec: PowerSpec,
    lock: ConstraintLock,
    tried_ops: List[str],
    last_rollback: Optional[TxActionResult],
    allow_probe_rollback: bool = False,
) -> Dict[str, Any]:
    """Deterministic multi-objective policy (also serves as offline CI & reflection baseline)."""
    req_w = max(
        35.0,
        round(ipc_min_width_mil(power_spec.total_load_a if hasattr(power_spec, "total_load_a") else snap.ir_drop.total_load_a, power_spec.max_temp_rise_c, snap.ir_drop.copper_oz), 1),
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

    # 1. Address IR-Drop / thermal hotspots
    ir_findings = [f for f in snap.ir_drop.findings if f.code in ("IR_DROP_EXCEEDED", "TRACE_THERMAL_HOTSPOT")]
    if ir_findings:
        tids = ir_findings[0].target_ids
        if allow_probe_rollback and "force_widen_probe" not in tried_ops:
            return {
                "operator": "force_widen_probe",
                "params": {"track_ids": tids, "target_width_mil": min(req_w, 55.0)},
                "rationale": f"首轮尝试直接加宽主功率瓶颈走线 {tids} 至 {min(req_w, 55.0):.1f} mil 以降低压降与温升。",
            }
        if "widen_trace_in_corridor" not in tried_ops and not lock.forbid_trace_widening:
            return {
                "operator": "widen_trace_in_corridor",
                "params": {"track_ids": tids, "target_width_mil": min(req_w, 60.0)},
                "rationale": f"沿无碰撞安全走廊加宽主功率走线 {tids} 至 {min(req_w, 60.0):.1f} mil。",
            }
        if "add_parallel_layer_shunt" not in tried_ops and not lock.forbid_layer_change:
            return {
                "operator": "add_parallel_layer_shunt",
                "params": {"track_ids": tids, "shunt_width_mil": min(req_w, 50.0), "vias_per_end": 3},
                "rationale": f"单层宽度仍不足以满足压降/温升上限，对 {tids} 增加异层并联分流与载流过孔阵列。",
            }

    # 2. Via overload
    via_findings = [f for f in snap.ir_drop.findings if f.code == "VIA_CURRENT_OVERLOAD"]
    if via_findings and "add_via_array" not in tried_ops:
        vf = via_findings[0]
        return {
            "operator": "add_via_array",
            "params": {"net_name": vf.net_name, "anchor_xy": list(vf.location_mil), "count": 4},
            "rationale": f"单过孔载流超限，在 {vf.location_mil} 周围补打 4 颗并联载流过孔分担电流。",
        }

    # 3. Decoupling cap relocation
    loop_findings = [f for f in snap.loop_return.findings if f.code == "DECOUPLING_LOOP_TOO_LARGE"]
    for lf in loop_findings:
        key = f"relocate:{lf.target_ids[0]}"
        if key in tried_ops:
            continue
        metric = next((m for m in snap.loop_return.decoupling_loops if m.cap_id == lf.target_ids[0]), None)
        if metric:
            return {
                "operator": "relocate_decoupling_cap",
                "params": {
                    "cap_id": metric.cap_id,
                    "target_ic_pwr_xy": list(metric.ic_power_pad_xy),
                    "target_ic_gnd_xy": list(metric.ic_gnd_pad_xy),
                    "power_net": metric.power_net,
                },
                "rationale": f"将远置去耦电容 {metric.cap_designator} 贴近 {metric.ic_designator} 电源/地焊盘以缩减环路电感。",
            }

    # 4. Split-plane return vias
    split_findings = [f for f in snap.loop_return.findings if f.code == "SPLIT_PLANE_CROSSING"]
    for sf in split_findings:
        key = f"return_via:{sf.finding_id}"
        if key in tried_ops:
            continue
        return {
            "operator": "add_return_stitching_via",
            "params": {"location_mil": list(sf.location_mil), "gnd_net": "GND", "count": 2},
            "rationale": f"关键信号 {sf.net_name} 跨参考地分割，在 {sf.location_mil} 就近补打 GND 回流过孔。",
        }

    # 5. Silkscreen & board-edge DFM cleanup
    if (snap.dfm.silk_on_pad_violations > 0 or snap.dfm.edge_violations > 0) and "fix_silkscreen_and_dfm" not in tried_ops:
        return {
            "operator": "fix_silkscreen_and_dfm",
            "params": {},
            "rationale": "清理丝印压焊盘并内移越界板边走线以满足嘉立创量产 DFM 规范。",
        }

    return {"operator": "DONE", "params": {}, "rationale": "所有物理指标与 DFM 违例均已收敛达标。"}


def _dispatch_operator(tx: HardwareTransactionManager, op_name: str, params: Dict[str, Any]) -> OperatorOutput:
    if op_name == "widen_trace_in_corridor":
        return op_widen_trace_in_corridor(
            tx,
            track_ids=list(params.get("track_ids", [])),
            target_width_mil=float(params.get("target_width_mil", 40.0)),
        )
    if op_name == "force_widen_probe":
        return op_force_widen_probe(
            tx,
            track_ids=list(params.get("track_ids", [])),
            target_width_mil=float(params.get("target_width_mil", 50.0)),
        )
    if op_name == "add_parallel_layer_shunt":
        return op_add_parallel_layer_shunt(
            tx,
            track_ids=list(params.get("track_ids", [])),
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
    if op_name == "add_return_stitching_via":
        lxy = params.get("location_mil", [0.0, 0.0])
        return op_add_return_stitching_via(
            tx,
            location_mil=(float(lxy[0]), float(lxy[1])),
            gnd_net=str(params.get("gnd_net", "GND")),
            count=int(params.get("count", 2)),
        )
    if op_name == "fix_silkscreen_and_dfm":
        return op_fix_silkscreen_and_dfm(tx)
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
    verify_with_cli_drc: bool = False,
    validate_v3_format: bool = True,
    max_rounds: int = 8,
    demonstrate_rollback_probe: bool = False,
) -> HealingRunResult:
    """Execute full closed-loop Diagnose -> Plan -> Mutate -> Verify -> Rollback/Reflect cycle."""
    t0 = time.perf_counter()
    active_lock = lock or ConstraintLock()
    tx = HardwareTransactionManager.create_sandbox(src_project_dir, sandbox_dir, lock=active_lock)
    eda_bridge = bridge or LcedaBridge()

    sha_before = sha256_file(tx.epcb2_path)
    before_snap = analyze_project(tx.project, power_spec, lock=active_lock)

    # Optional live JLCEDA Pro CLI baseline DRC & 2D canvas capture before mutations
    cli_before_info: Optional[Dict[str, Any]] = None
    cli_after_info: Optional[Dict[str, Any]] = None
    artifacts_dir = Path(sandbox_dir).resolve().parent
    if verify_with_cli_drc and eda_bridge.available:
        cli_before_info = eda_bridge.verify_and_render_with_cli(
            tx.project_dir,
            rebuild_pour=False,
            save_after_rebuild=False,
            render_png_path=artifacts_dir / "cli_before_render.png",
            headless=True,
        )

    use_llm = llm_client is not None and llm_client.configured
    decision_source = (
        f"llm:{llm_client.spec.vendor}/{llm_client.spec.model}" if use_llm and llm_client else "deterministic_planner"
    )

    # Hard Feasibility Gate (Case 5: refuse impossible physical constraints with 0-byte mutation)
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
        )

    current_snap = before_snap
    timeline: List[TxActionResult] = []
    tried_ops: List[str] = []
    last_rollback: Optional[TxActionResult] = None
    max_lock_disp_mm = 0.0
    cli_drc_verified = False
    cli_drc_errors: Optional[int] = None

    for round_idx in range(1, max_rounds + 1):
        # Choose next repair action (LLM if configured, else deterministic policy)
        decision: Optional[Dict[str, Any]] = None
        if use_llm and llm_client is not None:
            ctx = {
                "metrics": current_snap.summary_metrics(),
                "findings": [asdict(f) for f in current_snap.all_findings[:8]],
                "lock": asdict(active_lock),
                "tried_ops": tried_ops,
                "last_rollback": asdict(last_rollback) if last_rollback else None,
            }
            try:
                decision = llm_client.complete_json(SYSTEM_PLANNER_PROMPT, json.dumps(ctx, ensure_ascii=False))
            except Exception:
                decision = None

        if decision is None:
            decision = _deterministic_choose_next(
                current_snap,
                power_spec,
                active_lock,
                tried_ops,
                last_rollback,
                allow_probe_rollback=demonstrate_rollback_probe,
            )

        op_name = str(decision.get("operator", "DONE"))
        params = dict(decision.get("params") or {})
        rationale = str(decision.get("rationale") or "")

        if op_name == "DONE":
            break

        # Track op key so we don't spin infinitely
        if op_name == "relocate_decoupling_cap":
            tried_ops.append(f"relocate:{params.get('cap_id')}")
        elif op_name == "add_return_stitching_via":
            tried_ops.append(f"return_via:{round_idx}")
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
                metrics_before=metrics_before,
                metrics_after=metrics_before,
            )
            timeline.append(rb)
            last_rollback = rb
            continue

        # Gate 1: Official lceda-pro format validate (when available)
        fmt_ok = True
        fmt_msg = ""
        if validate_v3_format and eda_bridge.available:
            val_res = eda_bridge.validate_file(tx.epcb2_path, lenient=True)
            fmt_ok = val_res.ok
            if not fmt_ok:
                fmt_msg = f"format validate failed: {str(val_res.data)[:200]}"

        # Gate 2: Mechanical Constraint Lock check (0.00 mm displacement)
        lock_ok, disp_mm, lock_viols = tx.verify_lock_integrity(cp)
        max_lock_disp_mm = max(max_lock_disp_mm, disp_mm)

        # Gate 3: Physics & Geometric Clearance check (+ optional official CLI DRC)
        after_snap = analyze_project(tx.project, power_spec, lock=active_lock)
        new_clearance_viols = after_snap.dfm.clearance_violations - current_snap.dfm.clearance_violations

        drc_ok = new_clearance_viols <= 0
        round_drc_errs: Optional[int] = after_snap.dfm.clearance_violations
        drc_detail = ""
        if not drc_ok:
            clr_f = [f for f in after_snap.dfm.findings if f.code == "CLEARANCE_VIOLATION"]
            drc_detail = f"Clearance DRC violation (+{new_clearance_viols}): " + (clr_f[0].evidence if clr_f else "spacing breach")

        if drc_ok and verify_with_cli_drc and eda_bridge.available:
            cli_res = eda_bridge.verify_and_render_with_cli(
                tx.project_dir,
                rebuild_pour=True,
                save_after_rebuild=True,
                render_png_path=None,
                headless=True,
            )
            if cli_res.get("cli_connected"):
                cli_drc_verified = True
                round_drc_errs = cli_res.get("physical_drc_errors")
                cli_drc_errors = round_drc_errs
                if not cli_res.get("passed_physical"):
                    drc_ok = False
                    drc_detail = f"Official JLCEDA CLI physical DRC reported {round_drc_errs} error(s)"

        if not (fmt_ok and lock_ok and drc_ok):
            tx.rollback(cp)
            fail_reason = " | ".join(x for x in [fmt_msg, "; ".join(lock_viols), drc_detail] if x)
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
            )
            timeline.append(rb)
            last_rollback = rb
            continue

        # Commit!
        current_snap = after_snap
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
            )
        )

    # Final live JLCEDA Pro CLI copper-pour rebuild, save, checkDetailed DRC & After PNG capture
    if verify_with_cli_drc and eda_bridge.available:
        cli_after_info = eda_bridge.verify_and_render_with_cli(
            tx.project_dir,
            rebuild_pour=True,
            save_after_rebuild=True,
            render_png_path=artifacts_dir / "cli_after_render.png",
            headless=True,
        )
        if cli_after_info.get("cli_connected"):
            cli_drc_verified = True
            cli_drc_errors = cli_after_info.get("physical_drc_errors")

    final_status = "HEALED" if (
        current_snap.ir_drop.max_drop_mv <= power_spec.max_drop_mv
        and current_snap.ir_drop.max_temp_rise_c <= power_spec.max_temp_rise_c
        and current_snap.dfm.total_violations == 0
        and (not cli_drc_verified or cli_drc_errors == 0)
    ) else "PARTIAL"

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
        timeline=timeline,
        cli_before=cli_before_info,
        cli_after=cli_after_info,
    )
