"""Bounded parallel design exploration with independent sandbox transactions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import threading
from time import perf_counter
from typing import Any

from physpcb import __version__
from physpcb.agent import delivery_checkpoint
from physpcb.agent.search_checkpoint import SearchJournal, SearchPool, stage
from physpcb.agent.dfm_repair import COPPER_ISSUES, apply_dfm_repair
from physpcb.agent.return_stitch import apply_shared_stitches, changed_vias, targets as stitch_targets
from physpcb.agent.signal_repair import signal_review, tune_signals
from physpcb.agent.paired_route import pair_plans, route_pair, tune_pair_sections
from physpcb.agent.pair_review import pair_review, verify_detour, verify_pair
from physpcb.agent.pair_transfer import apply_transfers
from physpcb.agent.pair_link import complete_link
from physpcb.agent.delivery_policy import evaluate_delivery, is_offline_compliant, required_return_findings
from physpcb.agent.runtime import _dispatch_operator, _new_findings, _official_drc_passed, analyze_project
from physpcb.copper import CopperModel
from physpcb.physics.incremental import RailCache
from physpcb.physics.pair_sections import check_pairs
from physpcb.physics.uncertainty import draws
from physpcb.agent.robustness import corner_pdn, design_config, verify_design
from physpcb.agent.disturbance import Reference, compliant, rank_compliant, select
from physpcb.agent.design_limits import apply_design_limits, measure_change_budgets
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
    return (
        not is_offline_compliant(row, require_file_verified=False),
        not all(c["within_limits"] and not c["element_violations"] for c in row["corners"]),
        obj.get("return_path", 0),
        obj["dfm"],
        round(max(worst, obj.get("pdn_ratio", 0)), 9),
        round(obj.get("pdn_mohm", 0), 8),
        obj["edits"],
        row["id"] != "original",
        row["id"],
    )


def _required_return_stitch_sites(snap, config, *, islands_only=False):
    """Collect deduplicated copper-stitching sites for pre-existing required return-path findings."""
    lock = config.lock
    if lock.forbid_layer_change:
        return []
    trans_by_id = {lt.via_id: lt for lt in getattr(snap.loop_return, "layer_transitions", ()) or ()}
    detour_by_id = {d.track_id: d for d in getattr(snap.loop_return, "geodesic_detours", ()) or ()}
    seen = set()
    sites = []
    for item in required_return_findings(snap.loop_return, config.optimization.required_return_checks):
        if islands_only and item["code"] != "GND_FLOATING_ISLAND":
            continue
        if item["code"] not in ("SPLIT_PLANE_CROSSING", "GND_FLOATING_ISLAND", "LAYER_TRANSITION_NO_RETURN_VIA"):
            continue
        if not item.get("location_mil"):
            continue
        loc = (round(float(item["location_mil"][0]), 1), round(float(item["location_mil"][1]), 1))
        params = {"location_mil": list(loc), "gnd_net": "GND", "count": 1}
        if item["code"] == "GND_FLOATING_ISLAND" and item.get("net_name"):
            params["gnd_net"] = item["net_name"]
        elif item["code"] == "SPLIT_PLANE_CROSSING" and item.get("target_ids"):
            det = detour_by_id.get(item["target_ids"][0])
            if det is not None and getattr(det, "ref_net", None):
                params["gnd_net"] = det.ref_net
        elif item["code"] == "LAYER_TRANSITION_NO_RETURN_VIA" and item.get("target_ids"):
            lt = trans_by_id.get(item["target_ids"][0])
            if lt is not None:
                if lt.return_kind != "stitching_via":
                    continue
                params["gnd_net"] = lt.ref_from_net
                params["target_layers"] = [lt.ref_from_layer, lt.ref_to_layer]
        if params["gnd_net"].strip().upper() in {n.strip().upper() for n in lock.locked_nets}:
            continue
        key = loc, params["gnd_net"], tuple(params.get("target_layers", []))
        if key in seen:
            continue
        seen.add(key)
        sites.append(params)
    return sites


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
        for site in _required_return_stitch_sites(snap, config)[:3]:
            plans.insert(1, ("add_return_stitching_via", site))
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
    from physpcb.agent.plane_repair import plane_plans
    return plane_plans(project, config, snap) + plans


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
    topology_ok = True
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
        ret_violations = required_return_findings(
            snap.loop_return,
            config.optimization.required_return_checks,
            ignored_unverified_nets=pending_repour_nets,
        )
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
                       impedance=len(snap.impedance.findings),
                       impedance_checks=[dict(net=i.net_name, measured_ohm=i.measured_ohm,
                                              target_ohm=i.target_ohm, error_pct=i.error_pct)
                                         for i in snap.impedance.items],
                       return_path_violations=len(ret_violations),
                       return_violations=ret_violations,
                       worst_delta_l_nh=getattr(snap.loop_return, "worst_delta_l_nh", 0.0),
                       emi_worst_margin_db=(
                           snap.loop_return.emi_spectrum.worst_margin_db
                           if getattr(snap.loop_return, "emi_spectrum", None) is not None
                           else None
                       ))
        if config.optimization.pair_constraints or config.optimization.pair_routing.get("link"):
            metrics["pair_checks"] = check_pairs(board, copper, snap.impedance, config,
                                                copper_scale=corner.copper_scale)
        if pour:
            metrics.update(pour_drop_mv=snap.pour_diagnostics.get("drop_mv"),
                           pour_temp_c=snap.pour_diagnostics.get("temperature_rise_c"),
                           peak_j_a_mm2=pour.peak_current_density_a_mm2)
        metrics["dfm_codes"] = sorted({f.code for f in snap.dfm.findings})
        row["corners"].append(metrics)
        if not verified:
            reasons.append(f"{corner.name}: " + str(d.get("reason") or "unverified copper pour"))
        if i and not compare_topology(models[0], copper).preserved:
            topology_ok = False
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
                    topology_ok = False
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
    row["topology_preserved"] = topology_ok
    row["eligible"] = not reasons
    if cache is not None:
        row["rail_cache"] = dict(cache.stats)
    if row["eligible"]:
        row["objectives"] = {k: max(s[k] for s in row["corners"]) for k in ("drop_mv", "temp_c", "dfm")}
        row["objectives"]["edits"] = row["edits"]
        row["objectives"]["overloads"] = max(len(s["element_violations"]) for s in row["corners"])
        row["objectives"]["return_path"] = max(s["return_path_violations"] for s in row["corners"])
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


def _apply_design_limits(row, config, before, after):
    result = apply_design_limits(row, config, before, after)
    if result and not result["passed"]:
        row["eligible"] = False
        for name in result["failed"]:
            reason = f"Design limit failed: {name}"
            if reason not in row["reasons"]:
                row["reasons"].append(reason)
    return result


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
    fills = sorted((f.net_name, f.layer_id, f.polygons) for f in project.fill_regions.values())
    return hashlib.sha256(json.dumps([copper, vias, devices, silk, fills]).encode()).hexdigest()


def _refinements(rows, spec):
    # Refine decisions using observed loading. Rebuild from the protected original
    # so a failed incumbent can never leak edits into the next trial.
    plans, finish = [], []
    for row in rows:
        params = row.get("parameters", {})
        corners = row.get("corners", [])
        if not corners or not all(c["verified"] for c in corners):
            continue
        op = row["strategy"]
        # Recreate a viable partial repair on a fresh copy, then diagnose the
        # remaining geometry there. A parent is evidence, never a new input PCB.
        if (row.get("eligible") and row.get("file_verified", True)
                and op not in ("dfm_repair", "decoupling", "plane_repair", "signal_repair", "pair_route")
                and any(COPPER_ISSUES.intersection(c.get("dfm_codes", ())) for c in corners)):
            finish.append(("dfm_repair", dict(parent=row["id"], operation=op, arguments=deepcopy(params))))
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
    return finish + sorted(plans, key=lambda p: p[0] != "widen_and_shunt")


def _delivery(row, pdn, require_pdn, topology):
    return evaluate_delivery(row, pdn=pdn, require_pdn=require_pdn, topology=topology)


def _aggregate_telemetry(rows, exploration, timings_s, *, independent_full_bypasses_rail_cache: bool):
    """Summarize screening counts, failed trials, cache hit/reuse stats, and phase timings."""
    cands = [r for r in rows if r.get("id") != "original"]
    rc_hits = rc_misses = 0
    geo_reused = geo_rebuilt = geo_contacts = geo_layers = 0

    def _add_rc(rc):
        nonlocal rc_hits, rc_misses
        if isinstance(rc, dict):
            rc_hits += int(rc.get("hits", 0))
            rc_misses += int(rc.get("misses", 0))

    def _add_geo(entries):
        nonlocal geo_reused, geo_rebuilt, geo_contacts, geo_layers
        for g in entries or ():
            if isinstance(g, dict):
                geo_reused += int(g.get("items_reused", 0))
                geo_rebuilt += int(g.get("items_rebuilt", 0))
                geo_contacts += int(g.get("contacts_reused", 0))
                geo_layers += int(g.get("layers_reused", 0))

    for row in rows:
        _add_rc(row.get("rail_cache"))
        _add_geo(row.get("geometry_cache"))
        adap = row.get("adaptive")
        if isinstance(adap, dict):
            _add_rc(adap.get("rail_cache"))
            _add_geo(adap.get("geometry_cache"))

    if exploration is not None:
        ft = exploration.get("failed_trials") or {}
        full_rows = [r for r in cands if r.get("fidelity") == "full"]
        counts = dict(
            attempted=int(exploration.get("attempted", len(cands))),
            edit_failed=int(ft.get("edit_failed", 0)),
            duplicates=int(ft.get("duplicates", 0)),
            coarse=int(exploration.get("coarse", 0)),
            coarse_failed=int(ft.get("coarse_failed", 0)),
            adaptive=int(exploration.get("adaptive", 0)),
            adaptive_failed=int(ft.get("adaptive_failed", 0)),
            full=int(exploration.get("full", len(full_rows))),
            full_rejected=int(ft.get("full_rejected", 0)),
            full_compliant=sum(
                1 for r in full_rows
                if is_offline_compliant(r, require_file_verified=True)
            ),
        )
        failures = dict(exploration.get("failures") or {})
    else:
        full_rows = [r for r in cands if r.get("corners")]
        duplicates = sum(1 for r in cands if r.get("duplicate_of"))
        edit_failed = sum(1 for r in cands if not r.get("sha256") and not r.get("duplicate_of"))
        full_compliant = sum(
            1 for r in full_rows
            if is_offline_compliant(r, require_file_verified=False)
        )
        counts = dict(
            attempted=len(cands),
            edit_failed=edit_failed,
            duplicates=duplicates,
            coarse=0,
            coarse_failed=0,
            adaptive=0,
            adaptive_failed=0,
            full=len(full_rows),
            full_rejected=len(full_rows) - full_compliant,
            full_compliant=full_compliant,
        )
        failures = {}

    rc_total = rc_hits + rc_misses
    geo_total = geo_reused + geo_rebuilt
    return dict(
        counts=counts,
        failures=failures,
        cache_stats=dict(
            rail_cache=dict(
                hits=rc_hits,
                misses=rc_misses,
                total=rc_total,
                hit_rate=round(rc_hits / rc_total, 4) if rc_total else None,
                independent_full_bypasses_rail_cache=independent_full_bypasses_rail_cache,
            ),
            geometry_cache=dict(
                items_reused=geo_reused,
                items_rebuilt=geo_rebuilt,
                contacts_reused=geo_contacts,
                layers_reused=geo_layers,
                reuse_rate=round(geo_reused / geo_total, 4) if geo_total else None,
            ),
        ),
        timings_s={k: round(v, 4) for k, v in timings_s.items()},
    )


def _run_search(config, profile, plans, origin, planner, evaluate, adaptive, solve, journal=None,
                publish_cache=None):
    spec, opts = config.power_spec, config.optimization
    t_plain_edit_s = t_plain_full_s = 0.0
    exp_timings: dict[str, float] = {}
    rows, seen, tried = [origin], {origin["geometry_sha256"]: "original"}, set()
    remaining, rounds = opts.max_candidates, []
    exploration = None
    with ThreadPoolExecutor(max_workers=opts.workers) as pool:
        if opts.exploration:
            from physpcb.agent.exploration import Explorer
            origin["fidelity"] = "full"
            explorer = Explorer(config, profile, plans, origin, planner=planner)
            evaluated, rounds, exploration = explorer.run(pool, evaluate, adaptive, solve, _refinements,
                                                          journal, publish_cache)
            exp_timings = dict(explorer.timings_s)
            rows.extend(evaluated)
            remaining = 0
        for generation in range(1, opts.max_rounds + 1):
            if not plans or not remaining:
                break
            if journal:
                journal.generation(generation, remaining)
            quota = math.ceil(remaining / (opts.max_rounds - generation + 1))
            batch, unique = [], []
            t_ed = perf_counter()
            while plans and len(unique) < quota:
                requests = []
                while plans and len(requests) < quota - len(unique):
                    plan = plans.pop(0)
                    key = json.dumps(plan, sort_keys=True)
                    if key not in tried:
                        tried.add(key)
                        requests.append((len(tried), plan))
                for row, project in stage(pool, journal, "edit", evaluate, requests):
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
            t_plain_edit_s += perf_counter() - t_ed
            t_fl = perf_counter()
            list(stage(pool, journal, "full", solve, unique))
            t_plain_full_s += perf_counter() - t_fl
            rows.extend(batch)
            remaining -= len(unique)
            rounds.append(dict(round=generation, attempted=len(batch), solved=len(unique),
                               rejected=sum(not r["eligible"] for r in batch)))
            feedback = _refinements(batch, spec)
            if feedback:
                # Reserve diversity in early rounds while exploiting the latest measurements.
                plans = feedback[:1] + plans + feedback[1:]
    return rows, rounds, exploration, exp_timings, t_plain_edit_s, t_plain_full_s


def optimize_project(src, out, config, *, verify_cli=True, bridge=None, experience_paths=(),
                     autonomous=False, llm_client=None, on_event=None, memory_dir=None, expected_sha256=None,
                     resume_delivery=None, expected_checkpoint_sha256=None,
                     checkpoint_search=False, resume_search=None):
    """Compare independent, bounded edits. Only publish a freshly verified snapshot."""
    from physpcb.agent.optimization_report import render_optimization
    from physpcb.agent.search_experience import export, read_experience, signature

    src, out = Path(src).resolve(), Path(out).resolve()
    if src.is_relative_to(out) or out.is_relative_to(src) or not src.is_dir():
        raise ValueError("Use a project directory and a separate output directory")
    if resume_delivery is not None and (checkpoint_search or resume_search is not None):
        raise ValueError("Cannot combine delivery recovery with search recovery")
    if expected_checkpoint_sha256 is not None and resume_delivery is None and resume_search is None:
        raise ValueError("A checkpoint hash requires a delivery checkpoint or search checkpoint")
    source_map = _hashes(src)
    requested = delivery_checkpoint.settings(config)
    solver_sha256 = delivery_checkpoint.solver_digest()
    frozen = saved_search = None
    if resume_delivery is not None:
        if not verify_cli or llm_client is not None or experience_paths or memory_dir is not None:
            raise ValueError("Resume delivery requires official verification and no new search inputs")
        frozen = delivery_checkpoint.FrozenPool.load(
            resume_delivery, expected_digest=expected_checkpoint_sha256, src=src, out=out,
            source_files=source_map, config=config, solver_sha256=solver_sha256,
        )
    if resume_search is not None:
        if experience_paths or memory_dir is not None:
            raise ValueError("Resume search cannot introduce new experience or memory")
        saved_search = SearchPool.load(
            resume_search, expected_digest=expected_checkpoint_sha256, src=src, out=out,
            source_files=source_map, config=config, solver_sha256=solver_sha256,
        )
    prior_run = frozen or saved_search
    if prior_run:
        if (autonomous or llm_client is not None) and not prior_run.data["autonomous"]:
            raise ValueError("The saved search did not use autonomous selection")
        autonomous = prior_run.data["autonomous"]
    autonomous = autonomous or llm_client is not None
    if autonomous and not config.optimization.exploration:
        config = config.with_search("hybrid")
    if experience_paths:
        search_settings = dict(config.optimization.exploration)
        search_settings["experience"] = [*search_settings.get("experience", []), *read_experience(experience_paths)]
        config = replace(config, optimization=replace(config.optimization, exploration=search_settings))

    if memory_dir is not None:
        from physpcb.agent.search_experience import load_memory, remember
        memory_dir = Path(memory_dir).resolve()
        if memory_dir.is_relative_to(src) or memory_dir.is_relative_to(out):
            raise ValueError("Keep experience outside protected projects and run outputs")
        settings = dict(config.optimization.exploration)
        prior = settings.get("experience", [])
        settings["experience"] = prior + load_memory(memory_dir, 32-len(prior))
        config = replace(config, optimization=replace(config.optimization, exploration=settings))
    t_total_start = perf_counter()
    # A previous search may contain the user's only copy of a preferred candidate.
    out.mkdir(parents=True, exist_ok=False)
    original = _sandbox(src, out / "original", config)
    checkpoint = original.begin("original")
    if expected_sha256 is not None and checkpoint.sha256_before != expected_sha256:
        raise ValueError("Upstream PCB SHA-256 mismatch")
    if _hashes(original.project_dir) != source_map:
        raise ValueError("Original snapshot does not match the source")
    if config.optimization.exploration and original.project.board_outline and not config.power_spec.thermal_model:
        config = replace(config, power_spec=replace(config.power_spec, thermal_model={"ambient_c": 25.0}))
    if prior_run:
        if checkpoint.sha256_before != prior_run.data["original_sha256"]:
            raise ValueError("Source PCB does not match the checkpoint")
        config = prior_run.restore_settings(config)
        prior_run.restore(out, config, checkpoint)
    spec, opts = config.power_spec, config.optimization
    live_bridge = None
    if verify_cli:
        from physpcb.agent import saved_optimization
        live_bridge = bridge or saved_optimization.LcedaBridge()
    repour_lock = threading.Lock()
    cache = RailCache()
    t_base_start = perf_counter()
    origin = dict(id="original", strategy="original", reasons=[], edits=0, lock_displacement_mm=0,
                  sha256=sha256_file(original.epcb2_path))
    base = _assess(original.project, config, cache, origin)
    profile = signature(original.project, spec, base)
    pdn, require_pdn = corner_pdn(original.project, original.project, config, base, base)
    _pdn_check(origin, pdn, require_pdn)
    _apply_design_limits(origin, config, original.project, original.project)
    t_baseline_s = perf_counter() - t_base_start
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
    plans = _proposals(original.project, config, base.snapshots[0]) if search and not frozen else []
    if (search and not frozen and not any(op == "plane_repair" for op, _ in plans)
            and any(COPPER_ISSUES.intersection(c["dfm_codes"]) for c in origin["corners"])):
        # Use all width corners even if nominal DFM is clean. Preserve healthy
        # supply routing when manufacture is the only outstanding constraint.
        # The baseline PDN is still in memory here. File-bound PDN evidence
        # remains mandatory in the independent full solve and delivery checks.
        screening = evaluate_delivery(origin, pdn=pdn, require_pdn=require_pdn, require_file_verified=False)
        if screening["failed"] == ["dfm"]:
            plans = []
        plans.insert(0, ("dfm_repair", {}))
    shared = bool(search and not frozen and stitch_targets(base.snapshots[0].loop_return, config)
                  and not any(op == "plane_repair" for op, _ in plans))
    if shared:
        plans = [p for p in plans if p[0] != "add_return_stitching_via"]
        plans.insert(0, ("signal_repair", {"trim": False}))
        if original.project.pours and base.snapshots[0].impedance.findings:
            plans.insert(1, ("signal_repair", {"trim": True}))
    if search and not frozen and not any(op == "plane_repair" for op, _ in plans):
        if any(not p["passed"] for c in origin["corners"] for p in c.get("pair_checks", ())):
            plans.insert(0, ("signal_repair", {"sections": True}))
        plans[:0] = pair_plans(original.project, base.snapshots[0].impedance, config)
    origin["geometry_sha256"] = _geometry_key(original.project)
    planner = None
    if autonomous:
        from physpcb.agent.planner import AutonomousPlanner
        planner = AutonomousPlanner(original.project, config, base, pdn, llm_client, on_event)
        if not frozen:
            plans = planner.prepare(plans, search)

    def evaluate(item):
        name, args = item[1]
        parent = (args["operation"], args["arguments"]) if name == "dfm_repair" and "parent" in args else item[1]
        seed = origin["sha256"] + json.dumps(parent, sort_keys=True)
        with candidate_ids(seed, (key[1] for key in original._log.records)):
            return trial(item)

    def trial(item):
        i, (op, params) = item
        cid = f"c{i:02d}"
        row = dict(id=cid, strategy=op, parameters=params, reasons=[], eligible=False)
        finish_dfm = op == "dfm_repair"
        if finish_dfm and "parent" in params:
            op, params = params["operation"], params["arguments"]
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
            if op in ("dfm_repair", "signal_repair", "pair_route"):
                edits = 0
            elif op == "plane_repair":
                from physpcb.agent.plane_repair import apply_plane_plan
                edits = apply_plane_plan(tx, config, params, base.snapshots[0])
                if not edits:
                    raise ValueError("No plane repair edit")
            elif op == "decoupling":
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
            if (op not in ("plane_repair", "fix_silkscreen_and_dfm", "dfm_repair", "signal_repair", "pair_route")
                    and base.snapshots[0].dfm.silk_on_pad_violations):
                cleanup = _dispatch_operator(tx, "fix_silkscreen_and_dfm", {
                    "min_edge_clearance_mil": config.runtime_options.get("min_edge_clearance_mil", 12.0),
                })
                edits += cleanup.records_appended
            # An isolated island has no path to the main plane yet. Join it
            # first, then measure the remaining split and transition targets.
            sites = [] if op == "plane_repair" else _required_return_stitch_sites(
                base.snapshots[0], config, islands_only=shared)
            for site in sites:
                if op == "add_return_stitching_via" and params.get("location_mil") == site["location_mil"]:
                    continue
                limit = opts.design_limits.get("max_via_changes")
                if limit is not None and changed_vias(original.project, tx.project) >= limit:
                    break
                stitched = _dispatch_operator(tx, "add_return_stitching_via", site)
                if stitched.ok and stitched.records_appended:
                    edits += stitched.records_appended
            if finish_dfm or (op in ("signal_repair", "pair_route") and any(c["dfm"] for c in origin["corners"])):
                row["dfm_repair"] = apply_dfm_repair(tx, config)
                edits += row["dfm_repair"]["edits"]
            if op == "signal_repair":
                row["signal_tuning"] = (tune_pair_sections(tx, config) if params.get("sections")
                                        else tune_signals(tx, config, trim=params["trim"]))
                edits += row["signal_tuning"].get("edits", 0)
            if op == "pair_route":
                row["pair_route"] = route_pair(tx, config, **params)
                edits += row["pair_route"]["edits"]
                if opts.pair_routing.get("link", {}).get("matching"):
                    # Settle signal transitions first. A stitch chosen for the
                    # old via can occupy the only feasible new escape.
                    from physpcb.agent.paired_route import _limits
                    n = complete_link(tx, original.project, config, row["pair_route"],
                                      _limits(tx, config)[1], signals_only=True)
                    row["pair_route"]["edits"] += n
                    edits += n
            if shared:
                row["return_stitching"] = apply_shared_stitches(tx, config, original.project)
                edits += len(row["return_stitching"]["placements"])
                if not edits:
                    raise ValueError("No shared stitching site or signal edit within budget")
            if op == "pair_route" and config.optimization.pair_routing.get("return_path"):
                sites = apply_transfers(tx, original.project, config, row["pair_route"])
                if sites:
                    row["pair_route"]["return_transfers"] = sites
                    row["pair_route"]["edits"] += len(sites)
                    edits += len(sites)
                if opts.pair_routing.get("link") or opts.pair_routing["corridor"].get("bridge_via"):
                    from physpcb.agent.paired_route import _limits
                    extra = complete_link(tx, original.project, config, row["pair_route"], _limits(tx, config)[1])
                    row["pair_route"]["edits"] += extra
                    edits += extra
                    if extra and opts.pair_routing.get("link"):
                        followup = apply_shared_stitches(tx, config, original.project)
                        row["pair_route"]["link_stitching"] = followup
                        edits += len(followup["placements"])
                        row["pair_route"]["edits"] += len(followup["placements"])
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
            stale = (_stale_foreign_pour_nets(tx.project, original.project, spec.net_name)
                     if verify_cli else frozenset())
            if not stale:
                budgets = measure_change_budgets(row, config, original.project, tx.project)
                if budgets and not budgets["passed"]:
                    raise ValueError("Design change budget exceeded: " + ", ".join(budgets["failed"]))
            if autonomous:
                if stale:
                    row["pending_repour_nets"] = sorted(stale)
                    row["disturbance"] = _advisory_disturbance(reference, tx.project, stale)
                elif "disturbance" not in row:
                    row["disturbance"] = reference.measure(tx.project)
            return row, tx.project
        except Exception as exc:
            row["reasons"].append(f"{type(exc).__name__}: {exc}")
            if (autonomous or shared or finish_dfm or row.get("design_limits", {}).get("failed")) and cp is not None:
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
            if not nominal and stale_nets and verify_cli:
                cand_dir = out / "candidates" / row["id"]
                # A desktop timeout can leave a half-written project. Retry only from
                # the exact bytes observed before handing this candidate to the editor.
                pristine = _sandbox(cand_dir, out / "repour_inputs" / row["id"], config)
                _require_locks(pristine, checkpoint)
                if _hashes(pristine.project_dir) != row["files"]:
                    raise ValueError("Candidate changed before official copper rebuild")
                row["retry_repour"] = True
                if not getattr(live_bridge, "available", False):
                    raise ValueError("Official CLI unavailable for copper rebuild")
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
                if repour_res.get("pcb_uuid"):
                    row.pop("retry_repour", None)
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
            pending = stale_nets if (nominal and verify_cli) else frozenset()
            updated = design_config(context, row)
            branch = None if independent else cache.fork()
            candidate = _assess(project, updated, branch, row, base,
                                pending_repour_nets=pending)
            if nominal:
                cache.stage(row["id"], branch)
            result, _ = corner_pdn(original.project, project, context, base, candidate, file_bound=independent,
                                   after_config=updated, require=require_pdn)
            _pdn_check(row, result, require_pdn)
            if not nominal:
                _apply_design_limits(row, config, original.project, project)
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

    def replay_for(cand, cand_best):
        cand_updated = design_config(config, cand)

        def cand_replay(project):
            verify_design(project, cand)
            if cand.get("signal_tuning", {}).get("ground_extensions"):
                from physpcb.agent.pair_ground import verify_extensions
                verify_extensions(project, cand["signal_tuning"]["ground_extensions"])
                verify_detour(cand_best.project, project, cand["signal_tuning"].get("reference_detour"))
            if cand.get("pair_route"):
                verify_pair(cand_best.project, project, cand["pair_route"])
            checked = _assess(project, cand_updated, None, dict(reasons=[], edits=cand["edits"]),
                              base if cand is not origin or project is not cand_best.project else None)
            result, _ = corner_pdn(original.project, project, config, base, checked, file_bound=True,
                                   after_config=cand_updated, require=require_pdn)
            _pdn_check(checked.data, result, require_pdn)
            _apply_design_limits(checked.data, config, original.project, project)
            if autonomous:
                checked.data["disturbance"] = reference.measure(project)
                if "objectives" in checked.data:
                    checked.data["objectives"]["disturbance"] = checked.data["disturbance"]["cost"]
            return checked, result

        return cand_replay

    journal = None
    if checkpoint_search or saved_search:
        journal = SearchJournal(out, saved_search, origin, verify_cli, llm_client,
                                source_files=source_map, original_sha256=origin["sha256"],
                                requested_config=requested, config=config, autonomous=autonomous,
                                solver_sha256=solver_sha256)
    if frozen:
        # Re-rank the identical pool from independently reopened files. No prompts,
        # plan generation, edit operators, evolutionary search or memory writes.
        t_search_s = t_plain_edit_s = t_plain_full_s = 0.
        exp_timings = {}
        rows = deepcopy(frozen.data["candidates"])
        delivery_checkpoint.check_replay(rows[0], origin)
        rows[0] = origin
        rounds = frozen.data["search_rounds"]
        exploration = frozen.data["exploration"]
        if planner:
            planner.report = exploration["agent"]
            planner.generation = len(rounds)
        for row in rows[1:]:
            if not (row.get("eligible") or row.get("retry_repour")):
                continue
            tx = Tx(out / "candidates" / row["id"], lock=config.lock, pcb_uuid=config.pcb_uuid)
            if row.pop("retry_repour", False):
                row["reasons"] = []
                row.pop("official_repour", None)
                solve((row, tx.project))
                continue
            checked, _ = replay_for(row, tx)(tx.project)
            delivery_checkpoint.check_replay(row, checked.data)
            # Restore native types, e.g. tuples in thermal evidence.
            row.update(checked.data)
        frozen.verify_files()
    else:
        t_search_start = perf_counter()
        rows, rounds, exploration, exp_timings, t_plain_edit_s, t_plain_full_s = _run_search(
            config, profile, plans, origin, planner, evaluate, adaptive, solve, journal, cache.publish,
        )
        if journal:
            search_receipt = journal.finish()
        t_search_s = perf_counter() - t_search_start
    receipt = delivery_checkpoint.save(
        out, source_files=source_map, original_sha256=origin["sha256"], requested_config=requested,
        config=config, autonomous=autonomous, solver_sha256=solver_sha256,
        rows=rows, rounds=rounds, exploration=exploration, resumed_from=frozen.digest if frozen else None,
    )
    t_final_start = perf_counter()
    decision = None
    if autonomous:
        chosen, decision = select(rows, origin, spec)
        if decision["outcome"] == "REFUSED" and (review := signal_review(rows, config)):
            decision["signal_review"] = review
            worst = review["worst"]
            decision["advice"].insert(0, (
                f'候选 {review["candidate"]} 仅供复查。过孔变化 {review["via_changes"]} 个，'
                f'全部工况 DFM 与必检回流均通过，仍有阻抗超限。{worst["corner"]} 工况下 '
                f'{worst["net"]} 估算 {worst["measured_ohm"]:.2f} Ω，目标 {worst["target_ohm"]:g} Ω '
                f'±{review["tolerance_pct"]:g}%。建议复核线距和叠层。'))
        front = pareto_front([r for r in rows if compliant(r)])
        planner.emit("selection", "failed" if decision["outcome"] == "REFUSED" else "passed",
                     decision["reason"], candidate=chosen["id"], sha256=chosen["sha256"])
    else:
        pool = rows
        if opts.pair_constraints:
            pool = [r for r in rows if is_offline_compliant(r, require_file_verified=bool(opts.exploration))]
        front = pareto_front(pool)
        chosen = min(front, key=lambda r: _rank(r, spec)) if front else origin
    primary_chosen = chosen

    def _prepare_candidate(cand, dest_dir):
        folder = original.project_dir if cand is origin else out / "candidates" / cand["id"]
        if _hashes(src) != source_map or _hashes(original.project_dir) != source_map:
            raise ValueError("Source or original snapshot changed during search")
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        cand_best = _sandbox(folder, dest_dir, config)
        _require_locks(cand_best, checkpoint)
        cand_files = cand.get("files", source_map)
        if (_hashes(cand_best.project_dir) != cand_files or sha256_file(cand_best.epcb2_path) != cand["sha256"]
                or cand_best.project.pcb_doc_uuid != config.pcb_uuid):
            raise ValueError("Candidate snapshot mismatch")
        cand_replay = replay_for(cand, cand_best)
        cand_final, cand_pdn = cand_replay(cand_best.project)
        if saved_search and cand is not origin:
            delivery_checkpoint.check_replay(json.loads(json.dumps(cand)), cand_final.data)
            # Preserve original per-stage telemetry. Only restore native tuple types.
            for key in ("corners", "disturbance", "objectives", "design_limits"):
                if key in cand_final.data:
                    cand[key] = cand_final.data[key]
        if autonomous and cand["disturbance"] != cand_final.data["disturbance"]:
            raise ValueError("File replay changed copper disturbance")
        if (cand["eligible"] != cand_final.data["eligible"] or cand["corners"] != cand_final.data["corners"]
                or cand.get("objectives") != cand_final.data.get("objectives")):
            raise ValueError("Final independent analysis differs from candidate, no result certified")
        if cand.get("design_limits") != cand_final.data.get("design_limits"):
            raise ValueError("Final independent design-limit verification differs from candidate")
        if (_hashes(src) != source_map or _hashes(original.project_dir) != source_map
                or _hashes(cand_best.project_dir) != cand_files):
            raise ValueError("A protected snapshot changed during final verification")
        return cand_best, cand_final, cand_pdn, cand_replay

    best, final, pdn, replay = _prepare_candidate(chosen, out / "best")
    official = dict(status="not_requested", requested=False)
    if verify_cli and not front:
        official.update(
            requested=True,
            status="unverified",
            failure_kind="no_compliant_candidate",
            retryable=False,
            hard_stop=False,
            attempts=[],
            reason="No compliant design to submit",
        )
    elif verify_cli:
        from physpcb.agent.saved_optimization import verify_optimization

        if autonomous:
            compliant_pool = sorted(
                [r for r in rows if compliant(r)],
                key=lambda r: rank_compliant(r, spec),
            )
        else:
            compliant_pool = sorted(
                [r for r in rows if is_offline_compliant(r, require_file_verified=bool(opts.exploration))],
                key=lambda r: _rank(r, spec),
            )
        queue = [chosen]
        primary_compliant = is_offline_compliant(
            chosen, require_file_verified=bool(autonomous or opts.exploration),
        )
        if primary_compliant and opts.official_verify_budget > 1:
            seen_ids = {chosen["id"]}
            seen_geom = {chosen.get("geometry_sha256"), chosen.get("sha256")}
            for alt in compliant_pool:
                if len(queue) >= opts.official_verify_budget:
                    break
                if alt["id"] in seen_ids:
                    continue
                if alt.get("geometry_sha256") in seen_geom or alt.get("sha256") in seen_geom:
                    continue
                seen_ids.add(alt["id"])
                seen_geom.update({alt.get("geometry_sha256"), alt.get("sha256")})
                queue.append(alt)

        attempts = []
        for attempt_idx, cand in enumerate(queue, 1):
            role = "primary" if attempt_idx == 1 else "fallback"
            if attempt_idx == 1:
                cand_best, cand_final, cand_pdn, cand_replay = best, final, pdn, replay
            else:
                try:
                    cand_best, cand_final, cand_pdn, cand_replay = _prepare_candidate(
                        cand, out / "official_candidates" / cand["id"],
                    )
                except (OSError, ValueError) as exc:
                    attempt_proof = dict(
                        status="failed",
                        requested=True,
                        pcb_uuid=config.pcb_uuid,
                        post_save_verified=False,
                        original_candidate_sha256=cand.get("sha256"),
                        failure_kind="integrity_error",
                        retryable=False,
                        hard_stop=True,
                        reason=str(exc),
                    )
                    attempts.append(dict(attempt_proof, attempt=attempt_idx, role=role,
                                         candidate=cand["id"], strategy=cand["strategy"]))
                    official = dict(
                        attempt_proof,
                        candidate=cand["id"],
                        primary_candidate=primary_chosen["id"],
                        delivered_candidate=None,
                        fallback_used=True,
                        budget=opts.official_verify_budget,
                        stopped_early=(attempt_idx < len(queue)),
                        attempts=attempts,
                    )
                    break

            stage_dir = out / "official_attempts" / f"{attempt_idx:02d}_{cand['id']}"
            attempt_proof, attempt_saved = verify_optimization(
                cand_best, checkpoint, config, live_bridge, cand_replay, base, cand_final, stage_dir=stage_dir,
            )
            attempts.append(dict(
                attempt_proof,
                attempt=attempt_idx,
                role=role,
                candidate=cand["id"],
                strategy=cand["strategy"],
            ))
            if attempt_proof["status"] == "passed" and attempt_saved is not None:
                delivered = _sandbox(attempt_saved[2].project_dir, out / "official_saved", config)
                if (_hashes(delivered.project_dir) != _hashes(attempt_saved[2].project_dir)
                        or sha256_file(delivered.epcb2_path) != attempt_proof["verified_epcb2_sha256"]
                        or delivered.project.pcb_doc_uuid != config.pcb_uuid):
                    raise ValueError("Delivered official snapshot differs from verified project")
                chosen = cand
                final, pdn, best = attempt_saved[0], attempt_saved[1], delivered
                official = dict(
                    attempt_proof,
                    candidate=cand["id"],
                    primary_candidate=primary_chosen["id"],
                    delivered_candidate=cand["id"],
                    fallback_used=(attempt_idx > 1),
                    budget=opts.official_verify_budget,
                    stopped_early=False,
                    attempts=attempts,
                )
                if attempt_idx > 1 and planner:
                    planner.emit(
                        "official", "passed",
                        f"备选 {cand['id']} 通过官方重铺与重开复验",
                        candidate=cand["id"], sha256=attempt_proof["verified_epcb2_sha256"],
                    )
                break
            if attempt_proof.get("hard_stop") or not attempt_proof.get("retryable"):
                stopped_early = attempt_idx < len(queue)
                official = dict(
                    attempt_proof,
                    candidate=cand["id"],
                    primary_candidate=primary_chosen["id"],
                    delivered_candidate=None,
                    fallback_used=(attempt_idx > 1),
                    budget=opts.official_verify_budget,
                    stopped_early=stopped_early,
                    attempts=attempts,
                )
                if planner:
                    planner.emit(
                        "official", "failed",
                        f"官方复验因 {attempt_proof.get('failure_kind')} 立即停止放行",
                        candidate=cand["id"], failure_kind=attempt_proof.get("failure_kind"),
                    )
                break
            official = dict(
                attempt_proof,
                candidate=cand["id"],
                primary_candidate=primary_chosen["id"],
                delivered_candidate=None,
                fallback_used=(attempt_idx > 1),
                budget=opts.official_verify_budget,
                stopped_early=False,
                attempts=attempts,
            )
            if attempt_idx < len(queue) and planner:
                planner.emit(
                    "official", "failed",
                    f"首选 {cand['id']} 因候选自身官方 DRC 未通过，按预算复验备选 {queue[attempt_idx]['id']}",
                    candidate=cand["id"], next_candidate=queue[attempt_idx]["id"],
                )
    if _hashes(src) != source_map or _hashes(original.project_dir) != source_map:
        raise ValueError("Source files changed during official verification")
    if prior_run:
        prior_run.verify_files()
    for row in rows:
        row.pop("files", None)
    topology = compare_topology(base.models[0], final.models[0]).summary()
    delivery = _delivery(final.data, pdn, require_pdn, topology)
    delivery.update(official_drc=official["status"], signed_off=bool(
        delivery["offline_passed"] and official["status"] == "passed" and front))
    if decision:
        decision["primary_candidate"] = primary_chosen["id"]
        decision["delivered_candidate"] = chosen["id"] if (not verify_cli or delivery["signed_off"]) else None
        decision["fallback_used"] = bool(official.get("fallback_used"))
        if chosen is not primary_chosen:
            previous, current = origin.get("objectives", {}), chosen.get("objectives", {})
            decision["disturbance"] = chosen["disturbance"]
            decision["benefit"] = {
                k: previous[k] - current[k]
                for k in ("drop_mv", "temp_c", "pdn_ratio")
                if k in previous and k in current
            }
            decision["reason"] = (
                f"首选 {primary_chosen['id']} 因候选自身官方 DRC 未通过，"
                f"按预算复验离线达标备选 {chosen['id']} 并通过官方签核"
            )
        decision["delivered_disturbance"] = final.data["disturbance"]
        planner.emit("delivery", "passed" if delivery["signed_off"] or
                     (not verify_cli and delivery["offline_passed"]) else "failed",
                     "已通过官方复验" if delivery["signed_off"] else
                     decision["reason"] if not front else "官方复验未通过" if verify_cli else "离线验证通过，未签核",
                     candidate=chosen["id"], sha256=sha256_file(best.epcb2_path))
    emi_before = getattr(base.snapshots[0].loop_return, "emi_spectrum", None)
    emi_after = getattr(final.snapshots[0].loop_return, "emi_spectrum", None)
    emi_payload = (
        {
            "before": emi_before.to_dict() if emi_before is not None else None,
            "after": emi_after.to_dict() if emi_after is not None else None,
        }
        if (emi_before is not None or emi_after is not None)
        else None
    )
    t_final_verify_s = perf_counter() - t_final_start
    timings_s = dict(
        baseline_s=t_baseline_s,
        search_s=t_search_s,
        trial_edit_s=exp_timings.get("trial_edit_s", t_plain_edit_s),
        coarse_s=exp_timings.get("coarse_s", 0.0),
        adaptive_s=exp_timings.get("adaptive_s", 0.0),
        full_s=exp_timings.get("full_s", t_plain_full_s),
        final_verify_s=t_final_verify_s,
        total_s=perf_counter() - t_total_start,
    )
    telemetry = _aggregate_telemetry(
        rows,
        exploration,
        timings_s,
        independent_full_bypasses_rail_cache=bool(opts.exploration),
    )
    data = dict(version=__version__, pcb_uuid=config.pcb_uuid, delivery_checkpoint=receipt,
                status="UNVERIFIED" if not front else "UNCHANGED" if chosen is origin else "IMPROVED",
                original_sha256=origin["sha256"], best_sha256=sha256_file(best.epcb2_path),
                original_files=source_map, best_files=_hashes(best.project_dir),
                settings=asdict(opts), selected=chosen["id"], candidates=rows,
                limits=dict(max_drop_mv=spec.max_drop_mv, max_temp_rise_c=spec.max_temp_rise_c,
                            element_limits=spec.element_limits),
                design_limits=final.data.get("design_limits"),
                pareto=[r["id"] for r in front], pdn=pdn,
                adjoint=base.snapshots[0].ir_drop.diagnostics.get("adjoint", {}),
                topology=topology, delivery=delivery, search_rounds=rounds,
                verified_corners=final.data["corners"], official_drc=official["status"], official=official,
                uncertainty=final.data["uncertainty"], sampling_draws=[asdict(c) for c in draws(opts)],
                all_corners_within_limits=bool(front) and all(s["within_limits"] for s in final.data["corners"]),
                telemetry=telemetry,
                report_path=str(out / "optimization.html"), best_project=str(best.project_dir))
    if chosen.get("pair_route"):
        data["pair_review"] = pair_review(best.project, chosen["pair_route"], config)
    if journal:
        data["search_checkpoint"] = search_receipt
    if emi_payload is not None:
        data["emi_spectrum"] = emi_payload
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
