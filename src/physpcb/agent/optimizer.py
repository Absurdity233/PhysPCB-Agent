"""Bounded parallel design exploration with independent sandbox transactions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import threading
from typing import Any

from physpcb import __version__
from physpcb.agent.runtime import _dispatch_operator, _new_findings, _official_drc_passed, analyze_project
from physpcb.copper import CopperModel
from physpcb.physics.incremental import RailCache
from physpcb.physics.uncertainty import draws
from physpcb.agent.robustness import corner_pdn, design_config, verify_design
from physpcb.agent.disturbance import Reference, compliant, select
from physpcb.physics.element_limits import element_regressions
from physpcb.physics.ir_drop import ipc_min_width_mil
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager as Tx, candidate_ids, sha256_file


def pareto_front(rows):
    """Minimize every dimension, ignoring rejected or incomplete evaluations."""
    valid = [r for r in rows if r["eligible"] and r.get("objectives") and r.get("fidelity", "full") == "full"
             and r.get("file_verified", True) is True]
    if not valid:
        return []
    axes = valid[0]["objectives"].keys()
    valid = [r for r in valid if r["objectives"].keys() == axes
             and all(math.isfinite(x) for x in r["objectives"].values())]

    def dominates(a, b):
        return all(a[k] <= b[k] for k in axes) and any(a[k] < b[k] for k in axes)

    keep = {}
    for row in valid:
        key = row.get("geometry_sha256") or row.get("sha256") or row["id"]
        if key not in keep or row["objectives"].get("edits", 0) < keep[key]["objectives"].get("edits", 0):
            keep[key] = row
    return [r for r in keep.values() if not any(dominates(o["objectives"], r["objectives"]) for o in keep.values())]


def _rank(row, spec):
    obj = row["objectives"]
    worst = max(obj["drop_mv"] / spec.max_drop_mv, obj["temp_c"] / spec.max_temp_rise_c)
    return (not all(c["within_limits"] and not c["element_violations"] for c in row["corners"]), obj["dfm"],
            round(max(worst, obj.get("pdn_ratio", 0)), 9), round(obj.get("pdn_mohm", 0), 8),
            obj["edits"], row["id"] != "original", row["id"])


def _proposals(project, config, snap):
    spec, lock = config.power_spec, config.lock
    adj = snap.ir_drop.diagnostics.get("adjoint", {})
    active = [r["element_id"] for r in adj.get("tracks", []) if adj.get("verified")
              and r["d_drop_mv_per_mil"] < -1e-9 and r["element_id"] in project.tracks
              and not project.tracks[r["element_id"]].locked]
    if spec.net_name in lock.locked_nets:
        return []
    plans = []
    if active:
        width = max(ipc_min_width_mil(snap.ir_drop.total_load_a * c.current_scale,
                                     spec.max_temp_rise_c, snap.ir_drop.copper_oz * c.copper_scale)
                    - c.width_delta_mil for c in config.optimization.corners)
        width = max(width, project.tracks[active[0]].width + 2)
        ids = active[:8]
        for factor in (1.05, 1.40, 2.0):
            target = round(width * factor, 2)
            if not lock.forbid_trace_widening and factor != 1.40:
                plans.append(("widen_trace_in_corridor", {"track_ids": ids, "target_width_mil": target}))
            if not lock.forbid_layer_change:
                plans.append(("add_parallel_layer_shunt", {"track_ids": ids, "shunt_width_mil": target,
                                                           "vias_per_end": 2 if factor <= 1.1 else 3}))
        if not lock.forbid_trace_widening and not lock.forbid_layer_change:
            for factor in (1.4, 1.0):
                plans.insert(2, ("widen_and_shunt", dict(track_ids=ids, target_width_mil=round(width, 2),
                                                        shunt_width_mil=round(width * factor, 2), vias_per_end=4,
                                                        tie_width_mil=24)))
        if len(active) > 8:
            full_ids = active[:32]
            if not lock.forbid_trace_widening:
                plans.insert(0, ("widen_trace_in_corridor", {"track_ids": full_ids,
                                                             "target_width_mil": round(width * 1.4, 2)}))
                plans.append(("widen_trace_in_corridor", {"track_ids": full_ids,
                                                          "target_width_mil": round(width * 2.0, 2)}))
            if not lock.forbid_trace_widening and not lock.forbid_layer_change:
                plans.insert(1, ("widen_and_shunt", dict(track_ids=full_ids, shunt_track_ids=full_ids[:16],
                                                         target_width_mil=round(width, 2),
                                                         shunt_width_mil=round(width * 1.15, 2),
                                                         vias_per_end=3, tie_width_mil=24)))
                plans.insert(2, ("widen_and_shunt", dict(track_ids=full_ids, shunt_track_ids=full_ids[:16],
                                                         target_width_mil=round(width * 1.25, 2),
                                                         shunt_width_mil=round(width * 1.2, 2),
                                                         vias_per_end=3, tie_width_mil=24)))
                plans.insert(3, ("widen_and_shunt", dict(track_ids=full_ids, shunt_track_ids=full_ids[:8],
                                                         target_width_mil=round(width, 2),
                                                         shunt_width_mil=round(width, 2),
                                                         vias_per_end=3, tie_width_mil=24)))
        if not lock.forbid_trace_widening:
            plans.append(("push_shove_corridor", {"target_track_id": ids[0], "required_width_mil": width * 1.1}))
            if len(ids) > 1:
                plans.append(("widen_trace_in_corridor", {"track_ids": ids[:1], "target_width_mil": width * 1.1}))
    if not lock.forbid_layer_change:
        for br in sorted(snap.ir_drop.branch_metrics, key=lambda x: -x.voltage_drop_mv):
            if br.kind == "VIA" and br.current_a > 0:
                plans.insert(1, ("add_via_array", {"net_name": spec.net_name, "anchor_xy": br.start_xy, "count": 2}))
                break
        for f in snap.pour_fdm.findings if snap.pour_fdm else []:
            if f.code == "POUR_CURRENT_CROWDING" and f.net_name not in lock.locked_nets:
                plans.insert(1, ("bridge_pour_neck", dict(net_name=f.net_name, hotspot_xy=f.location_mil,
                                                        pour_layer_id=snap.pour_fdm.layer_id)))
                break
    for loop in sorted(snap.loop_return.decoupling_loops, key=lambda m: m.cap_id):
        cap = project.components.get(loop.cap_id)
        if (loop.power_net == spec.net_name and cap and not cap.locked
                and cap.designator not in lock.locked_designators):
            plans.insert(2, ("relocate_decoupling_cap", dict(cap_id=loop.cap_id, power_net=loop.power_net,
                          target_ic_pwr_xy=loop.ic_power_pad_xy, target_ic_gnd_xy=loop.ic_gnd_pad_xy)))
            break
    if len(active) > 1 and not lock.forbid_trace_widening:
        for tid in reversed(active[:2]):
            target = round(project.tracks[tid].width * 1.5, 2)
            plans.insert(0, ("widen_trace_in_corridor", {"track_ids": [tid], "target_width_mil": target}))
    if config.optimization.decoupling:
        from physpcb.agent.decoupling import plans as decap_plans
        variants = decap_plans(project, config, snap)
        plans = [("decoupling", p) for p in variants] + plans
    return plans


@dataclass
class Evaluation:
    data: dict[str, Any]
    models: list
    snapshots: list


def _stale_foreign_pour_nets(project, base_project, spec_net):
    """Foreign dynamic pours verified on the original board that now await an editor repour."""
    nets = set()
    for pid, base_pour in base_project.pours.items():
        if base_pour.net_name == spec_net or not base_pour.connectivity_polygons:
            continue
        cur = project.pours.get(pid)
        if cur is not None and cur.filled_polygons and cur.connectivity_polygons == []:
            nets.add(cur.net_name)
    return frozenset(nets)


def _advisory_disturbance(reference, after, stale_nets):
    """Pre-repour disturbance estimate excluding stale foreign pours until official repour finishes."""
    from physpcb.agent.disturbance import _coverage
    from physpcb.models import MIL_TO_MM

    measured = reference.measure(after)
    if not stale_nets:
        return measured
    old = {k: s for k, s in reference.coverage.items() if k[0] not in stale_nets}
    new = {k: s for k, s in _coverage(after).items() if k[0] not in stale_nets}
    def delta(a, b):
        areas = [shape.difference(b[k]).area if k in b else shape.area for k, shape in a.items()
                 if shape is not b.get(k)]
        return math.fsum(areas) * MIL_TO_MM ** 2
    added, removed = delta(new, old), delta(old, new)
    cost = (added + 2 * removed + measured["via_changes"] + 5 * measured["moved_components"]
            + measured["displacement_mm"] + 2 * measured["assembly_changes"] + 0.1 * measured["silk_changes"])
    area = measured["original_copper_mm2"]
    return dict(measured, cost=round(cost, 8), changed_copper_mm2=round(added + removed, 8),
                removed_copper_mm2=round(removed, 8), added_copper_mm2=round(added, 8),
                retained_pct=round(100 * max(0, 1 - removed / area), 7) if area else None)


def _assess(project, config, cache, row, baseline=None, *, pending_repour_nets=frozenset()):
    spec = config.power_spec
    row.update(corners=[], geometry_cache=[])
    models, snaps = [], []
    reasons = row["reasons"]
    for i, corner in enumerate(config.optimization.corners + draws(config.optimization)):
        board, demand, options = corner.apply(project, spec, config.runtime_options)
        copper = baseline.models[i].updated(board) if baseline and cache is not None else CopperModel(board)
        row["geometry_cache"].append(copper.cache_stats)
        snap = analyze_project(board, demand, lock=config.lock, copper=copper, rail_cache=cache, **options)
        models.append(copper)
        snaps.append(snap)
        d = snap.ir_drop.diagnostics
        verified = bool(d.get("verified") and snap.ir_drop.connectivity_verified)
        pour = snap.pour_fdm
        if pour:
            verified &= bool(pour.verified and snap.pour_diagnostics.get("verified"))
        within = (verified and d["drop_mv"] <= spec.max_drop_mv and d["temperature_rise_c"] <= spec.max_temp_rise_c
                  and (pour is None or not pour.findings))
        metrics = dict(name=corner.name, verified=verified, within_limits=within, dfm=snap.dfm.total_violations,
                       feedback=d.get("feedback"), thermal_convergence=d.get("thermal_convergence"),
                       drop_mv=d.get("drop_mv"), temp_c=d.get("temperature_rise_c"),
                       element_violations=d.get("element_violations", []), ipc_peak_c=d.get("ipc_peak_rise_c"),
                       failure_code=d.get("code"),
                       thermal_layers=d.get("thermal_3d", {}).get("layers", []),
                       devices=d.get("thermal_3d", {}).get("devices", []),
                       transient={k:v for k,v in d.get("transient", {}).items() if k != "steps"},
                       crowding={k:d.get("crowding", {}).get(k) for k in ("verified","peak_a_mm2","reason")},
                       pour_findings=[f.code for f in pour.findings] if pour else [],
                       impedance=len(snap.impedance.findings))
        if pour:
            metrics.update(pour_drop_mv=snap.pour_diagnostics.get("drop_mv"),
                           pour_temp_c=snap.pour_diagnostics.get("temperature_rise_c"),
                           peak_j_a_mm2=pour.peak_current_density_a_mm2)
        row["corners"].append(metrics)
        if not verified:
            reasons.append(f"{corner.name}: " + str(d.get("reason") or "unverified copper pour"))
        if i and not compare_topology(models[0], copper).preserved:
            reasons.append(f"{corner.name}: manufacturing excursion broke topology")
        if baseline:
            diff = compare_topology(baseline.models[i], copper)
            if not diff.preserved:
                only_stale = (
                    bool(pending_repour_nets)
                    and not diff.new_shorts
                    and all(item["net"] in pending_repour_nets for item in diff.lost)
                    and all(
                        u.split(" ", 1)[0] in pending_repour_nets and " POUR " in u
                        for u in (set(diff.unverified_after) - set(diff.unverified_before))
                    )
                )
                if not only_stale:
                    reasons.append(f"{corner.name}: topology changed")
            prev = baseline.snapshots[i]
            ref = baseline.data["corners"][i]
            if verified:
                for item in element_regressions(ref["element_violations"], metrics["element_violations"]):
                    reasons.append(f"{corner.name}: overload {item['element_id']} L{item['layer_id']} {item['field']}")
            for old, new in ((prev.dfm, snap.dfm), (prev.impedance, snap.impedance),
                             (prev.loop_return, snap.loop_return), (prev.pour_fdm, pour)):
                added = _new_findings(old.findings if old else [], new.findings if new else [])
                if pending_repour_nets and old is prev.loop_return:
                    added = [f for f in added
                             if not (f.code == "GND_GEOMETRY_UNVERIFIED" and f.net_name in pending_repour_nets)]
                if added:
                    reasons.append(f"{corner.name}: new {added[0].code} {added[0].target_ids}")
            if verified:
                for field, limit in (("drop_mv", spec.max_drop_mv), ("temp_c", spec.max_temp_rise_c),
                                     ("pour_drop_mv", spec.max_drop_mv), ("pour_temp_c", spec.max_temp_rise_c),
                                     ("peak_j_a_mm2", options.get("pour_max_j_a_mm2", 35.0))):
                    if ref.get(field) is not None and metrics[field] > max(limit, ref[field]) + 1e-8:
                        reasons.append(f"{corner.name}: regression in {field}")
    row["eligible"] = not reasons
    if cache is not None:
        row["rail_cache"] = dict(cache.stats)
    if row["eligible"]:
        row["objectives"] = {k: max(s[k] for s in row["corners"]) for k in ("drop_mv", "temp_c", "dfm")}
        row["objectives"]["edits"] = row["edits"]
        row["objectives"]["overloads"] = max(len(s["element_violations"]) for s in row["corners"])
        if snaps[0].pour_fdm:
            for key in ("pour_drop_mv", "pour_temp_c", "peak_j_a_mm2"):
                row["objectives"][key] = max(c[key] for c in row["corners"])
    return Evaluation(row, models, snaps)


def _hashes(folder):
    files = {}
    for p in folder.rglob("*"):
        if p.is_symlink() or not p.resolve().is_relative_to(folder):
            raise ValueError("Project snapshots cannot contain links outside their directory")
        if p.is_file():
            name = p.relative_to(folder).as_posix()
            if p.parent == folder and p.suffix == ".eprj3":
                name = "@manifest.eprj3"
            if name in files:
                raise ValueError("Ambiguous project manifest")
            files[name] = sha256_file(p)
    return files


def _sandbox(src, dest, config):
    if dest.exists():
        raise FileExistsError(dest)
    return Tx.create_sandbox(src, dest, lock=config.lock, pcb_uuid=config.pcb_uuid)


def _require_locks(tx, checkpoint):
    ok, movement, violations = tx.verify_lock_integrity(checkpoint)
    if not ok or movement or tx._capture_lock_snapshot(tx.project) != checkpoint.locked_snapshot:
        raise ValueError("Lock integrity failure: " + ", ".join(violations))


def _pdn_check(row, result, required):
    row["pdn_required"] = required
    row["pdn_verified"] = result["verified"]
    if required:
        if not result["verified"] or result.get("regressed"):
            row["eligible"] = False
            row["reasons"].append("PDN peak increased" if result.get("regressed") else
                                  result.get("reason") or "Missing PDN evidence")
        elif row["eligible"]:
            row["objectives"]["pdn_mohm"] = result["after_peak_mohm"]
            row["objectives"]["pdn_ratio"] = result["worst_ratio"]


def _geometry_key(project):
    """Fingerprint geometry affected by the search operators, excluding IDs of new routes."""
    from physpcb.physics.normalization import normalize_tracks
    from shapely import normalize, union_all
    from physpcb.copper import track_shape

    tracks = {}
    for t in normalize_tracks(project).tracks.values():
        key = (t.net_name, t.layer_id)
        tracks.setdefault(key, []).append(track_shape(t))
    copper = [(key, normalize(union_all(shapes)).wkb_hex) for key, shapes in sorted(tracks.items())]
    vias = sorted((v.net_name, v.x, v.y, v.hole_diameter, v.via_diameter, v.via_type,
                   sorted(map(str, v.raw.get("unusedInnerLayers") or []))) for v in project.vias.values())
    devices = sorted((k, c.x, c.y, c.angle) for k, c in project.components.items())
    silk = sorted((k, s.x, s.y, s.angle) for k, s in project.silk_texts.items())
    return hashlib.sha256(json.dumps([copper, vias, devices, silk]).encode()).hexdigest()


def _refinements(rows, spec):
    # Refine decisions using observed loading. Rebuild from the protected original
    # so a failed incumbent can never leak edits into the next trial.
    plans = []
    for row in rows:
        params = row.get("parameters", {})
        corners = row.get("corners", [])
        if not corners or not all(c["verified"] for c in corners):
            continue
        op = row["strategy"]
        overloaded = [v for c in corners for v in c["element_violations"]]
        if op == "widen_and_shunt":
            if any(v["kind"] == "VIA" for v in overloaded):
                # A lower shunt conductance moves some current back to the widened main line.
                factor = 0.8
            elif overloaded:
                factor = 1.2
            else:
                factor = 1.1
            plans.append((op, dict(params, shunt_width_mil=round(params["shunt_width_mil"] * factor, 2))))
        elif op == "widen_trace_in_corridor":
            peak = max(max(c["drop_mv"] / spec.max_drop_mv, c["temp_c"] / spec.max_temp_rise_c)
                       for c in corners)
            factor = min(1.5, max(1.12, peak)) if row["eligible"] else 0.85
            plans.append((op, dict(params, target_width_mil=round(params["target_width_mil"] * factor, 2))))
    return sorted(plans, key=lambda p: p[0] != "widen_and_shunt")


def _delivery(row, pdn, require_pdn, topology):
    corners = row["corners"]
    checks = dict(
        analysis=bool(row["eligible"] and corners and all(c["verified"] for c in corners)
                      and row.get("fidelity", "full") == "full" and row.get("file_verified", True) is True),
        electrical=all(c["within_limits"] for c in corners),
        elements=all(not c["element_violations"] for c in corners),
        dfm=all(c["dfm"] == 0 for c in corners),
        impedance=all(c["impedance"] == 0 for c in corners),
        topology=topology["preserved"],
        pdn=bool(pdn.get("meets_target") and pdn["verified"] and pdn.get("file_bound")
                 and pdn.get("frequency_converged")) if require_pdn else None,
    )
    return {"offline_passed": all(x is not False for x in checks.values()), "checks": checks,
            "failed": [k for k, v in checks.items() if v is False], "official_drc": "not_requested"}


def optimize_project(src, out, config, *, verify_cli=True, bridge=None, experience_paths=(),
                     autonomous=False, llm_client=None, on_event=None, memory_dir=None, expected_sha256=None):
    """Compare independent, bounded edits. Only publish a freshly verified snapshot."""
    from physpcb.agent.optimization_report import render_optimization
    from physpcb.agent.search_experience import export, read_experience, signature

    autonomous = autonomous or llm_client is not None
    if autonomous and not config.optimization.exploration:
        config = config.with_search("hybrid")
    if experience_paths:
        search_settings = dict(config.optimization.exploration)
        search_settings["experience"] = [*search_settings.get("experience", []), *read_experience(experience_paths)]
        config = replace(config, optimization=replace(config.optimization, exploration=search_settings))

    src, out = Path(src).resolve(), Path(out).resolve()
    if src.is_relative_to(out) or out.is_relative_to(src) or not src.is_dir():
        raise ValueError("Use a project directory and a separate output directory")
    if memory_dir is not None:
        from physpcb.agent.search_experience import load_memory, remember
        memory_dir = Path(memory_dir).resolve()
        if memory_dir.is_relative_to(src) or memory_dir.is_relative_to(out):
            raise ValueError("Keep experience outside protected projects and run outputs")
        settings = dict(config.optimization.exploration)
        prior = settings.get("experience", [])
        settings["experience"] = prior + load_memory(memory_dir, 32-len(prior))
        config = replace(config, optimization=replace(config.optimization, exploration=settings))
    # A previous search may contain the user's only copy of a preferred candidate.
    source_map = _hashes(src)
    out.mkdir(parents=True, exist_ok=False)
    original = _sandbox(src, out / "original", config)
    checkpoint = original.begin("original")
    if expected_sha256 is not None and checkpoint.sha256_before != expected_sha256:
        raise ValueError("Upstream PCB SHA-256 mismatch")
    if _hashes(original.project_dir) != source_map:
        raise ValueError("Original snapshot does not match the source")
    if config.optimization.exploration and original.project.board_outline and not config.power_spec.thermal_model:
        config = replace(config, power_spec=replace(config.power_spec, thermal_model={"ambient_c": 25.0}))
    spec, opts = config.power_spec, config.optimization
    live_bridge = None
    if verify_cli:
        from physpcb.agent import saved_optimization
        live_bridge = bridge or saved_optimization.LcedaBridge()
    repour_lock = threading.Lock()
    cache = RailCache()
    origin = dict(id="original", strategy="original", reasons=[], edits=0, lock_displacement_mm=0,
                  sha256=sha256_file(original.epcb2_path))
    base = _assess(original.project, config, cache, origin)
    profile = signature(original.project, spec, base)
    pdn, require_pdn = corner_pdn(original.project, original.project, config, base, base)
    _pdn_check(origin, pdn, require_pdn)
    if autonomous:
        reference = Reference(original.project)
        origin.update(fidelity="full", file_verified=True, disturbance=reference.measure(original.project))
        if "objectives" in origin:
            origin["objectives"]["disturbance"] = 0.
    # A sound nominal rail permits recovery from an open under etch tolerance.
    # Missing ports or required PDN evidence must never be inferred by the search.
    recoverable = origin["corners"][0]["verified"] and all(
        c["verified"] or c["failure_code"] in {"POWER_LOAD_DISCONNECTED", "POWER_LOAD_UNRESOLVED",
                                               "POWER_SOURCE_UNRESOLVED"}
        for c in origin["corners"][1:])
    search = recoverable and (not require_pdn or pdn["verified"])
    if autonomous and compliant(origin):
        search = False
    plans = _proposals(original.project, config, base.snapshots[0]) if search else []
    origin["geometry_sha256"] = _geometry_key(original.project)
    planner = None
    if autonomous:
        from physpcb.agent.planner import AutonomousPlanner
        planner = AutonomousPlanner(original.project, config, base, pdn, llm_client, on_event)
        plans = planner.prepare(plans, search)

    def evaluate(item):
        seed = origin["sha256"] + json.dumps(item[1], sort_keys=True)
        with candidate_ids(seed, (key[1] for key in original._log.records)):
            return trial(item)

    def trial(item):
        i, (op, params) = item
        cid = f"c{i:02d}"
        row = dict(id=cid, strategy=op, parameters=params, reasons=[], eligible=False)
        cp = None
        try:
            tx = _sandbox(original.project_dir, out / "candidates" / cid, config)
            cp = tx.begin(op)
            if sha256_file(tx.epcb2_path) != origin["sha256"]:
                raise ValueError("Candidate baseline mismatch")
            extra = 0
            if op == "widen_reroute_tune":
                power = _dispatch_operator(tx, "widen_trace_in_corridor", params["power"])
                if not power.ok:
                    raise ValueError(power.summary)
                extra = power.records_appended
                op = "reroute_and_tune"
            if op in ("widen_and_shunt", "widen_and_bridge", "reroute_and_tune"):
                first_op, second_op = {
                    "widen_and_shunt": ("widen_trace_in_corridor", "add_parallel_layer_shunt"),
                    "widen_and_bridge": ("widen_trace_in_corridor", "bridge_pour_neck"),
                    "reroute_and_tune": ("local_astar_reroute", "tune_impedance_width"),
                }[op]
                first = _dispatch_operator(tx, first_op, params)
                if not first.ok:
                    raise ValueError(first.summary)
                extra += first.records_appended
                op = second_op
            if op == "decoupling":
                from physpcb.agent.decoupling import apply_plan
                edits = apply_plan(tx, params)
                if not edits:
                    raise ValueError("No decoupling edit")
            else:
                op_params = (
                    dict(params, track_ids=params["shunt_track_ids"])
                    if op == "add_parallel_layer_shunt" and "shunt_track_ids" in params
                    else params
                )
                result = _dispatch_operator(tx, op, op_params)
                if not result.ok or not result.records_appended:
                    if autonomous:
                        raise ValueError(result.summary)
                    row["reasons"].append(result.summary)
                    return row, None
                edits = result.records_appended + extra
            if extra and op == "add_parallel_layer_shunt":
                ties = [tid for tid, track in tx.project.tracks.items()
                        if tid not in original.project.tracks and track.net_name == spec.net_name
                        and track.width < params["tie_width_mil"]]
                if ties:
                    follow = _dispatch_operator(tx, "widen_trace_in_corridor",
                                                dict(track_ids=ties, target_width_mil=params["tie_width_mil"]))
                    edits += follow.records_appended
            if op != "fix_silkscreen_and_dfm" and base.snapshots[0].dfm.silk_on_pad_violations:
                cleanup = _dispatch_operator(tx, "fix_silkscreen_and_dfm", {
                    "min_edge_clearance_mil": config.runtime_options.get("min_edge_clearance_mil", 12.0),
                })
                edits += cleanup.records_appended
            tx.refresh()
            _require_locks(tx, cp)
            row.update(sha256=sha256_file(tx.epcb2_path), edits=edits, lock_displacement_mm=0,
                       files=_hashes(tx.project_dir))
            row["geometry_sha256"] = _geometry_key(tx.project)
            if op == "decoupling":
                verify_design(tx.project, row)
                bom = design_config(config, row).power_spec.pdn_model
                row["geometry_sha256"] = hashlib.sha256((row["geometry_sha256"] +
                    json.dumps(bom, sort_keys=True)).encode()).hexdigest()
            if autonomous:
                stale = _stale_foreign_pour_nets(tx.project, original.project, spec.net_name)
                if stale and live_bridge is not None and live_bridge.available:
                    row["pending_repour_nets"] = sorted(stale)
                    row["disturbance"] = _advisory_disturbance(reference, tx.project, stale)
                else:
                    row["disturbance"] = reference.measure(tx.project)
            return row, tx.project
        except Exception as exc:
            row["reasons"].append(f"{type(exc).__name__}: {exc}")
            if autonomous and cp is not None:
                tx.rollback(cp)
                _require_locks(tx, cp)
                if sha256_file(tx.epcb2_path) != cp.sha256_before:
                    raise ValueError("Incomplete candidate rollback") from exc
                row.update(rolled_back=True)
                for key in ("sha256", "files", "geometry_sha256"):
                    row.pop(key, None)
        return row, None

    def solve(item, *, nominal=False):
        row, project = item
        try:
            context = config
            if nominal:
                from physpcb.agent.exploration import adaptive_config
                context = adaptive_config(config)
            independent = bool(opts.exploration) and not nominal
            if independent:
                row.update(fidelity="full", file_verified=False)
                reopened = Tx(out / "candidates" / row["id"], lock=config.lock, pcb_uuid=config.pcb_uuid)
                _require_locks(reopened, checkpoint)
                if (sha256_file(reopened.epcb2_path) != row["sha256"] or
                        _hashes(reopened.project_dir) != row["files"]):
                    raise ValueError("Candidate changed before independent analysis")
                project = reopened.project
                verify_design(project, row)
            stale_nets = _stale_foreign_pour_nets(project, original.project, spec.net_name)
            if not nominal and stale_nets and live_bridge is not None and live_bridge.available:
                cand_dir = out / "candidates" / row["id"]
                with repour_lock:
                    repour_res = live_bridge.verify_and_render_with_cli(
                        cand_dir, expected_pcb_uuid=config.pcb_uuid,
                        rebuild_pour=True, save_after_rebuild=True, headless=True,
                    )
                row["official_repour"] = {
                    k: repour_res.get(k) for k in (
                        "pcb_uuid", "cli_connected", "passed_all", "drc_state",
                        "total_drc_errors", "failed_items", "physical_drc_errors",
                        "poured_groups", "reason",
                    )
                }
                if (repour_res.get("cli_connected") is not True
                        or repour_res.get("pcb_uuid") != config.pcb_uuid
                        or type(repour_res.get("poured_groups")) is not int
                        or repour_res["poured_groups"] < 0):
                    raise ValueError(repour_res.get("reason") or "Official copper rebuild failed")
                reopened = Tx(cand_dir, lock=config.lock, pcb_uuid=config.pcb_uuid)
                _require_locks(reopened, checkpoint)
                if not live_bridge.validate_file(reopened.epcb2_path, lenient=True).ok:
                    raise ValueError("Repoured PCB failed official format validation")
                row["sha256"] = sha256_file(reopened.epcb2_path)
                row["files"] = _hashes(reopened.project_dir)
                row["geometry_sha256"] = _geometry_key(reopened.project)
                if autonomous:
                    row["disturbance"] = reference.measure(reopened.project)
                project = reopened.project
                verify_design(project, row)
                if not _official_drc_passed(repour_res, config.pcb_uuid):
                    row["reasons"].append(
                        f"Official repour DRC failed ({repour_res.get('total_drc_errors')} errors)"
                    )
                stale_nets = frozenset()
            pending = stale_nets if (nominal and live_bridge is not None and live_bridge.available) else frozenset()
            updated = design_config(context, row)
            candidate = _assess(project, updated, None if independent else cache.fork(), row, base,
                                pending_repour_nets=pending)
            result, _ = corner_pdn(original.project, project, context, base, candidate, file_bound=independent,
                                   after_config=updated, require=require_pdn)
            _pdn_check(row, result, require_pdn)
            if autonomous and "objectives" in row:
                row["objectives"]["disturbance"] = row["disturbance"]["cost"]
            if independent:
                if _hashes(reopened.project_dir) != row["files"]:
                    raise ValueError("Candidate changed during independent analysis")
                row["file_verified"] = True
        except Exception as exc:
            # One bad candidate must not discard other verified snapshots.
            row["eligible"] = False
            row["reasons"].append(f"{type(exc).__name__}: {exc}")
        return row

    def adaptive(item):
        row, board = item
        interim = dict(row, reasons=[], fidelity="adaptive")
        return row, board, solve((interim, board), nominal=True)

    rows, seen, tried = [origin], {origin["geometry_sha256"]: "original"}, set()
    remaining, rounds = opts.max_candidates, []
    exploration = None
    with ThreadPoolExecutor(max_workers=opts.workers) as pool:
        if opts.exploration:
            from physpcb.agent.exploration import Explorer
            origin["fidelity"] = "full"
            explorer = Explorer(config, profile, plans, origin, planner=planner)
            evaluated, rounds, exploration = explorer.run(pool, evaluate, adaptive, solve, _refinements)
            rows.extend(evaluated)
            remaining = 0
        for generation in range(1, opts.max_rounds + 1):
            if not plans or not remaining:
                break
            quota = math.ceil(remaining / (opts.max_rounds - generation + 1))
            batch, unique = [], []
            while plans and len(unique) < quota:
                requests = []
                while plans and len(requests) < quota - len(unique):
                    plan = plans.pop(0)
                    key = json.dumps(plan, sort_keys=True)
                    if key not in tried:
                        tried.add(key)
                        requests.append((len(tried), plan))
                for row, project in pool.map(evaluate, requests):
                    row["round"] = generation
                    batch.append(row)
                    if project is None:
                        continue
                    key = row["geometry_sha256"]
                    if key in seen:
                        row["duplicate_of"] = seen[key]
                        row["reasons"].append(f"Equivalent geometry to {seen[key]}")
                        continue
                    seen[key] = row["id"]
                    unique.append((row, project))
            list(pool.map(solve, unique))
            rows.extend(batch)
            remaining -= len(unique)
            rounds.append(dict(round=generation, attempted=len(batch), solved=len(unique),
                               rejected=sum(not r["eligible"] for r in batch)))
            feedback = _refinements(batch, spec)
            if feedback:
                # Reserve diversity in early rounds while exploiting the latest measurements.
                plans = feedback[:1] + plans + feedback[1:]
    decision = None
    if autonomous:
        chosen, decision = select(rows, origin, spec)
        front = pareto_front([r for r in rows if compliant(r)])
        planner.emit("selection", "failed" if decision["outcome"] == "REFUSED" else "passed",
                     decision["reason"], candidate=chosen["id"], sha256=chosen["sha256"])
    else:
        front = pareto_front(rows)
        chosen = min(front, key=lambda r: _rank(r, spec)) if front else origin
    folder = original.project_dir if chosen is origin else out / "candidates" / chosen["id"]
    if _hashes(src) != source_map or _hashes(original.project_dir) != source_map:
        raise ValueError("Source or original snapshot changed during search")
    best = _sandbox(folder, out / "best", config)
    _require_locks(best, checkpoint)
    selected_files = chosen.get("files", source_map)
    if (_hashes(best.project_dir) != selected_files or sha256_file(best.epcb2_path) != chosen["sha256"]
            or best.project.pcb_doc_uuid != config.pcb_uuid):
        raise ValueError("Candidate snapshot mismatch")
    updated = design_config(config, chosen)

    def replay(project):
        verify_design(project, chosen)
        checked = _assess(project, updated, None, dict(reasons=[], edits=chosen["edits"]),
                          base if chosen is not origin or project is not best.project else None)
        result, _ = corner_pdn(original.project, project, config, base, checked, file_bound=True,
                               after_config=updated, require=require_pdn)
        _pdn_check(checked.data, result, require_pdn)
        if autonomous:
            checked.data["disturbance"] = reference.measure(project)
            if "objectives" in checked.data:
                checked.data["objectives"]["disturbance"] = checked.data["disturbance"]["cost"]
        return checked, result

    final, pdn = replay(best.project)
    if autonomous and chosen["disturbance"] != final.data["disturbance"]:
        raise ValueError("File replay changed copper disturbance")
    if (chosen["eligible"] != final.data["eligible"] or chosen["corners"] != final.data["corners"]
            or chosen.get("objectives") != final.data.get("objectives")):
        raise ValueError("Final independent analysis differs from candidate, no result certified")
    if (_hashes(src) != source_map or _hashes(original.project_dir) != source_map
            or _hashes(best.project_dir) != selected_files):
        raise ValueError("A protected snapshot changed during final verification")
    official = dict(status="not_requested", requested=False)
    if verify_cli and autonomous and not front:
        official.update(requested=True, status="unverified", reason="No compliant design to submit")
    elif verify_cli:
        from physpcb.agent.saved_optimization import verify_optimization
        official, saved = verify_optimization(best, checkpoint, config, live_bridge, replay, base, final)
        if saved is not None:
            final, pdn, best = saved
    if _hashes(src) != source_map or _hashes(original.project_dir) != source_map:
        raise ValueError("Source files changed during official verification")
    for row in rows:
        row.pop("files", None)
    topology = compare_topology(base.models[0], final.models[0]).summary()
    delivery = _delivery(final.data, pdn, require_pdn, topology)
    delivery.update(official_drc=official["status"], signed_off=bool(
        delivery["offline_passed"] and official["status"] == "passed" and front))
    if decision:
        decision["delivered_disturbance"] = final.data["disturbance"]
        planner.emit("delivery", "passed" if delivery["signed_off"] or
                     (not verify_cli and delivery["offline_passed"]) else "failed",
                     "已通过官方复验" if delivery["signed_off"] else
                     decision["reason"] if not front else "官方复验未通过" if verify_cli else "离线验证通过，未签核",
                     candidate=chosen["id"], sha256=sha256_file(best.epcb2_path))
    data = dict(version=__version__, pcb_uuid=config.pcb_uuid,
                status="UNVERIFIED" if not front else "UNCHANGED" if chosen is origin else "IMPROVED",
                original_sha256=origin["sha256"], best_sha256=sha256_file(best.epcb2_path),
                original_files=source_map, best_files=_hashes(best.project_dir),
                settings=asdict(opts), selected=chosen["id"], candidates=rows,
                limits=dict(max_drop_mv=spec.max_drop_mv, max_temp_rise_c=spec.max_temp_rise_c,
                            element_limits=spec.element_limits),
                pareto=[r["id"] for r in front], pdn=pdn,
                adjoint=base.snapshots[0].ir_drop.diagnostics.get("adjoint", {}),
                topology=topology, delivery=delivery, search_rounds=rounds,
                verified_corners=final.data["corners"], official_drc=official["status"], official=official,
                uncertainty=final.data["uncertainty"], sampling_draws=[asdict(c) for c in draws(opts)],
                all_corners_within_limits=bool(front) and all(s["within_limits"] for s in final.data["corners"]),
                report_path=str(out / "optimization.html"), best_project=str(best.project_dir))
    if exploration is not None:
        data["exploration"] = exploration
    if decision:
        data["decision"] = decision
    experience = export(profile, chosen, delivery)
    if memory_dir is not None:
        data["memory"] = dict(loaded=len(settings["experience"])-len(prior),
                              stored=remember(memory_dir, experience))
    (out / "experience.json").write_text(json.dumps(experience, allow_nan=False, indent=2), encoding="utf-8")
    (out / "optimization.html").write_text(render_optimization(data), encoding="utf-8")
    (out / "optimization.json").write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2),
                                           encoding="utf-8")
    return data
