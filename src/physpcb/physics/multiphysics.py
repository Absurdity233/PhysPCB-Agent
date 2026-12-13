"""Mixed-dimensional DC network with finite-volume sheets and thermal feedback."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import numpy as np
from scipy.sparse import coo_matrix, diags
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import factorized, spsolve
from shapely.geometry import Polygon

from physpcb.copper import CopperModel
from physpcb.models import PcbProjectModel, PowerSpec
from physpcb.physics.adjoint import drop_sensitivity
from physpcb.physics.fvm_mesh import build_mesh
from physpcb.physics.ir_drop import (
    ALPHA_CU, MIL_TO_M, OZ_TO_M, RHO_CU_20C, track_resistance_ohm, via_resistance_ohm,
)

K_CU = 385.0
K_FR4 = 0.30
H_FACE = 14.0
AMBIENT_C = 25.0
LIMITS = {"kcl_relative": 1e-6, "electrical_energy_relative": 0.005, "thermal_energy_relative": 0.01,
          "mesh_drop_relative": 0.02, "mesh_temperature_relative": 0.03, "iteration_delta_c": 0.1}


@dataclass
class MultiphysicsResult:
    verified: bool
    max_drop_mv: float | None
    max_temp_rise_c: float | None
    diagnostics: dict[str, Any]


def solve_multiphysics(project: PcbProjectModel, spec: PowerSpec, *, isothermal_c: float | None = None,
                       step_mil: float | None = None, max_levels: int = 3, copper: CopperModel | None = None,
                       max_iterations: int = 40, max_cells: int = 60000) -> MultiphysicsResult:
    """Use the production terminal resolver. Isothermal mode is for calibration coupons."""
    from physpcb.physics.ir_drop import solve_ir_drop

    result = solve_ir_drop(project, spec, copper=copper, solver_options={
        "isothermal_c": isothermal_c, "step_mil": step_mil, "max_levels": max_levels,
        "max_iterations": max_iterations, "max_cells": max_cells,
    })
    d = result.diagnostics
    return MultiphysicsResult(bool(result.connectivity_verified and d.get("verified")),
                              d.get("drop_mv"), d.get("temperature_rise_c"), d)


def _laplacian(n, a, b, weight):
    return coo_matrix((np.r_[weight, weight, -weight, -weight],
                       (np.r_[a, b, a, b], np.r_[a, b, b, a])), shape=(n, n)).tocsc()


def _assemble(project, sheets, branches, node_count, oz, step, max_cells, focus):
    # One physical nodal network per connected rail. A via segment is stamped
    # exactly once, between its two physical copper midplanes.
    resistances = []
    paths = []
    exposed = np.zeros(node_count)
    depth = 0.5e-3 * project.board_thickness_mm
    if not math.isfinite(depth) or depth <= 0:
        raise ValueError("Invalid board thickness")
    for br in branches:
        if br["kind"] == "TRACK":
            resistance = track_resistance_ohm(br["length_mil"], br["width_mil"], oz, 20)
            # Integrate dz/(k L (width+2z)) through the half-board, assuming
            # 45-degree lateral spreading. Store the equivalent area at depth.
            width = br["width_mil"] * MIL_TO_M
            area = br["length_mil"] * MIL_TO_M * 2 * depth / math.log1p(2 * depth / width)
            exposed[br["u"]] += 0.5 * area
            exposed[br["v"]] += 0.5 * area
        elif br["kind"] == "VIA":
            resistance = via_resistance_ohm(br["width_mil"], br["length_mil"] * 0.0254, 20)
            # Cylindrical FR4 spreading from the barrel to one half-thickness
            # away. Splitting the barrel conserves total sidewall conductance.
            diameter = br["width_mil"] * MIL_TO_M
            area = 2 * math.pi * br["length_mil"] * MIL_TO_M * depth / math.log1p(2 * depth / diameter)
            exposed[br["u"]] += area / 2
            exposed[br["v"]] += area / 2
        else:
            resistance = 1e-4
        resistances.append(resistance)
        paths.append((br["u"], br["v"]))
    chunks = [np.asarray(paths, dtype=int).reshape(-1, 2)]
    r = [np.array(resistances)]
    areas = [exposed]
    offset = node_count
    sheet_counts = []
    mesh_data = []
    for index, (layer, geom, contacts) in enumerate(sheets):
        mesh = build_mesh(geom, [shape for _, shape in contacts], step_mil=step,
                          refinement=1, max_cells=max_cells - (offset - node_count),
                          focus_points=focus[index] if index < len(focus) else ())
        mesh_data.append((layer, mesh, contacts, geom))
        count = len(mesh.areas)
        sheet_counts.append({"layer": layer, "cells": count, "area_mil2": float(mesh.areas.sum())})
        areas.append(mesh.areas * MIL_TO_M**2)
        chunks.append(mesh.edges[:, :2].astype(int) + offset)
        r.append(RHO_CU_20C / (oz * OZ_TO_M) * mesh.edges[:, 3] / mesh.edges[:, 2])
        # Each landing is an equipotential electrode, with a small positive
        # contact resistance distributed in proportion to actual overlap.
        for port, shape in contacts:
            weights = mesh.contact_weights(shape)
            if not weights:
                raise ValueError("Contact has no positive overlap with its sheet")
            cells = np.array(list(weights))
            area = np.array(list(weights.values()))
            chunks.append(np.column_stack((np.full(len(cells), port), cells + offset)))
            r.append(1e-7 * area.sum() / area)
        offset += count
    a, b = np.concatenate(chunks).T
    resistance = np.concatenate(r)
    area = np.concatenate(areas)
    if not len(a) or np.any(resistance <= 0) or not np.all(np.isfinite(resistance)):
        raise ValueError("Invalid electrical network")
    if connected_components(_laplacian(offset, a, b, 1 / resistance), directed=False, return_labels=False) != 1:
        raise ValueError("Mesh disconnected a required terminal")
    return a, b, resistance, area, sheet_counts, mesh_data


def _level(project, sheets, branches, node_count, oz, step, source, loads, heat,
           isothermal_c, max_iterations, max_cells, locations, layered, focus, operating):
    a, b, r20, area, counts, mesh_data = _assemble(project, sheets, branches, node_count, oz, step, max_cells, focus)
    n = len(area)
    injected = np.zeros(n)
    extra_heat = np.zeros(n)
    for node, value in loads.items():
        injected[node] -= value
    for node, value in heat.items():
        extra_heat[node] += value
    injected[source] = -injected.sum()
    if not injected[source] > 0 or not np.isfinite(injected).all():
        raise ValueError("No valid load")
    keep = np.arange(n) != source
    temp = np.zeros(n)
    # Lumped FR4 spreading node with two convecting faces. For a coupon
    # with no board boundary, use a fixed-temperature source terminal.
    board = Polygon(project.board_outline) if len(project.board_outline) >= 4 else None
    estimate = board is None or not board.is_valid or board.area <= 0
    board_area = 0 if estimate else board.area * MIL_TO_M**2
    h_board = 2 * H_FACE * board_area
    if layered:
        from physpcb.physics.thermal_3d import CoupledField
        import physpcb.field_capture as capture
        field = CoupledField(layered, locations, branches, mesh_data, a, b, extra_heat)
        if operating is not None:
            operating.bind(field, locations, branches, mesh_data, extra_heat)
        if not operating or not operating.index:
            capture.bind(field, branches, locations, mesh_data)
        result = field.steady(r20, injected, source, max_iterations)
        v, temp, r, currents, power, G, it, delta, thermal_error, rejection = result
        capture.steady(field, currents)
    elif isothermal_c is None:
        to_board = np.zeros(n) if estimate else area * K_FR4 / (0.5e-3 * project.board_thickness_mm)
        # Solve temperatures relative to the single board node. Absolute
        # board rise follows from the sum of all applied and dissipated heat.
        thermal = _laplacian(n, a, b, K_CU * RHO_CU_20C / r20) + diags(to_board)
        solve_heat = factorized(thermal[keep][:, keep].tocsc() if estimate else thermal.tocsc())
    for iteration in range(1, max_iterations + 1):
        if layered:
            break
        it = iteration
        absolute = (AMBIENT_C + (temp[a] + temp[b]) / 2) if isothermal_c is None else isothermal_c
        r = r20 * (1 + ALPHA_CU * (absolute - 20.0))
        if not np.isfinite(r).all() or r.min() <= 0:
            raise ValueError("Copper resistance outside the model domain")
        G = _laplacian(n, a, b, 1 / r)
        v = np.zeros(n)
        v[keep] = spsolve(G[keep][:, keep], injected[keep])
        currents = (v[a] - v[b]) / r
        power = currents**2 * r
        if not np.isfinite(power).all():
            raise ValueError("Nonfinite power")
        rhs = extra_heat + 0.5 * (np.bincount(a, power, minlength=n) + np.bincount(b, power, minlength=n))
        thermal_error = delta = 0.0
        if isothermal_c is None:
            if estimate:
                local = np.zeros(n)
                local[keep] = solve_heat(rhs[keep])
                rejection = float(rhs[source] - (thermal @ local)[source])
                residual = (thermal @ local - rhs)[keep]
                update = local
            else:
                local = solve_heat(rhs)
                rejection = float(to_board @ local)
                residual = thermal @ local - rhs
                update = local + rejection / h_board
            if not np.isfinite(local).all() or local.min() < -1e-6:
                raise ValueError("Invalid thermal field")
            thermal_error = float(max(abs(rejection - rhs.sum()), np.max(np.abs(residual)))
                                  / max(rhs.sum(), 1e-12))
            delta = float(np.max(np.abs(update - temp)))
            if delta >= LIMITS["iteration_delta_c"]:
                temp += 0.8 * (update - temp)
                continue
            temp = update
        break
    else:
        raise ValueError("Electrothermal feedback did not converge within the iteration budget")
    kcl = float(np.max(np.abs(G @ v - injected)) / injected[source])
    electrical = float(abs(power.sum() - injected @ v) / max(power.sum(), 1e-15))
    stats = dict(step_mil=step if sheets else None, cells=n-node_count, sheets=counts,
                 iterations=it, iteration_delta_c=delta, kcl_relative=kcl,
                 electrical_energy_relative=electrical, thermal_energy_relative=thermal_error,
                 joule_w=float(power.sum()), applied_heat_w=float(extra_heat.sum()),
                 drop_mv=float(-min(v[i] for i in loads) * 1000), temperature_rise_c=float(temp.max()),
                 thermal_boundary="isothermal" if isothermal_c is not None else (
                     "fixed_source" if estimate else "lumped_substrate"),
                 board_area_estimated=estimate, board_area_mm2=None if estimate else board_area*1e6,
                 spreading_model=None if estimate or isothermal_c is not None else "45deg_trace_radial_via")
    if isothermal_c is None:
        stats["heat_rejected_w"] = rejection
    if layered:
        stats.update(field.summary())
    from physpcb.physics.crowding import evaluate_crowding
    stats["crowding"] = evaluate_crowding(project, mesh_data, branches, currents, oz, step)
    for key in ("kcl_relative", "electrical_energy_relative", "thermal_energy_relative"):
        if not stats[key] <= LIMITS[key]:
            raise ValueError(f"{key} residual exceeds tolerance: {stats[key]:g}")
    for i, br in enumerate(branches):
        br.update(current_a=float(abs(currents[i])), dv_mv=float(abs(currents[i]*r[i])*1000),
                  dt_c=float(max(temp[a[i]], temp[b[i]])), r_ohm=float(r[i]))
    return v, stats, G, (field if layered else None)


def _series_reduction(branches, protected, n):
    """Collapse a degree-two uniform run before distributing its Joule heat."""
    incidence = [[] for _ in range(n)]
    for i, br in enumerate(branches):
        incidence[br["u"]].append(i)
        incidence[br["v"]].append(i)
    internal = set()
    for node, ids in enumerate(incidence):
        if len(ids) != 2 or node in protected:
            continue
        a, b = (branches[j] for j in ids)
        if (a["kind"] == b["kind"] == "TRACK" and a["layer_id"] == b["layer_id"]
                and a["width_mil"] == b["width_mil"]):
            internal.add(node)
    nodes = sorted(set(range(n)) - internal)
    remap = {old: new for new, old in enumerate(nodes)}
    runs, visited = [], set()
    for start in nodes:
        for idx in incidence[start]:
            if idx in visited:
                continue
            parts = []
            u = start
            while True:
                visited.add(idx)
                part = branches[idx]
                v = part["v"] if u == part["u"] else part["u"]
                parts.append((part, v))
                if v not in internal:
                    break
                idx = next(i for i in incidence[v] if i != idx)
                u = v
            run = dict(part, u=remap[start], v=remap[v], length_mil=sum(p["length_mil"] for p, _ in parts))
            runs.append((run, parts))
    if len(visited) != len(branches):
        raise ValueError("Unanchored routing loop")
    return nodes, remap, runs


def _thermal_refine(project, copper, oz, thermal_model, diagnostics, result, reevaluate,
                    max_rise_c, max_drop_mv):
    """Hold electrical faces fixed while refining localized thermal control volumes."""
    from physpcb.physics.thermal_3d import LayeredBoard

    mesh = thermal_model.get("mesh", {})
    absolute_c = mesh.get("absolute_c", 0.1)
    relative = mesh.get("relative", 0.03)
    margin = mesh.get("near_limit_fraction", 0.05)
    levels = []
    proof = dict(converged=False, levels=levels, relative=relative, absolute_c=absolute_c,
                 near_limit_fraction=margin, fixed_electrical_cells=result[1]["cells"])
    diagnostics["thermal_convergence"] = proof
    focus = []
    last = {}
    for level in range(mesh.get("max_levels", 7)):
        if level:
            board = LayeredBoard(project, copper, oz, thermal_model, refinement=level, hotspots=focus,
                                 operating_heat=field.operating.focus if field.operating else ())
            result = reevaluate(board)
        _, stats, _, field = result
        spatial = stats["thermal_3d"]
        if not level:
            focus = [sheet["hotspot_mil"] for sheet in spatial["layers"]]
        rise = {f"layer_{s['layer_id']}": s["peak_rise_c"] for s in spatial["layers"]}
        rise.update({d["designator"]: d["junction_c"]-field.board.ambient for d in spatial["devices"]})
        targets = [(stats["drop_mv"], max_drop_mv), (stats["temperature_rise_c"], max_rise_c)]
        targets.extend((d["junction_c"],d.get("max_junction_c")) for d in spatial["devices"])
        close = any(limit and abs(value-limit) <= margin * limit for value, limit in targets)
        required = field.board.required_pitch()
        # Both in-plane axes must resolve each designated thermal landing.
        resolved = required is None or max(spatial["pitch_mm"]) / 2**level <= required + 1e-12
        entry = dict(cells_per_layer=spatial["cells_per_layer"], min_pitch_mm=spatial["min_pitch_mm"],
                     required_pitch_mm=required, sources_resolved=resolved, near_limit=close,
                     rises_c=rise, drop_mv=stats["drop_mv"])
        if level:
            diffs = {k:abs(v-last[k]) for k,v in rise.items()}
            entry["max_delta_c"] = max(diffs.values())
            entry["drop_relative"] = abs(stats["drop_mv"]-levels[-1]["drop_mv"])/max(1e-9,stats["drop_mv"])
            # Recheck with a smaller error allowance when a measured change
            # could flip either the electrical or thermal pass/fail decision.
            margin_crossing = any(
                limit is not None and abs(value-limit) <=
                (abs(stats["drop_mv"] - levels[-1]["drop_mv"]) if i == 0 else max(diffs.values()))
                for i, (value, limit) in enumerate(targets)
            )
            close = close or margin_crossing
            entry["near_limit"] = close
            tol_scale = 0.5 if close else 1.0
            ready = (resolved and (not close or level >= 2) and not margin_crossing and
                     entry["cells_per_layer"] > levels[-1]["cells_per_layer"] and
                     entry["drop_relative"] <= 0.02*tol_scale and
                     all(diffs[k] <= tol_scale * max(absolute_c, relative*abs(v)) for k,v in rise.items()))
            if ready:
                levels.append(entry)
                proof.update(converged=True, near_limit_refined=any(e["near_limit"] for e in levels))
                spatial.update(field.board.temperatures(field.temp))
                dissipation = field.mapping.T @ field.dc_powers
                board = field.board
                diagnostics["dc_heat"] = [
                    dict(layer_id=board.layers[j//board.n], xy=board.centers[j%board.n].tolist(),
                         power_w=float(dissipation[j]))
                    for j in np.flatnonzero(dissipation > 0)
                ]
                return result
        levels.append(entry)
        last = rise
    raise ValueError("Thermal spatial convergence not demonstrated within mesh budget")


def solve_network(project, sheets, branches, node_count, oz, source, loads, heat, diagnostics,
                  *, locations, copper, thermal_model, step_mil=None, max_levels=3, max_cells=60000,
                  max_iterations=40, isothermal_c=None, element_limits=None, max_rise_c=None, max_drop_mv=None,
                  operating=None):
    if any(type(value) is not int or value < 1 for value in (max_levels, max_iterations, max_cells)):
        raise ValueError("Solver budgets must be positive integers")
    for value in (step_mil, isothermal_c):
        if value is not None and (not isinstance(value, (float, int)) or not math.isfinite(value)):
            raise ValueError("Temperature and mesh pitch must be finite numbers")
    if step_mil is not None and step_mil <= 0:
        raise ValueError("Mesh pitch must be positive")
    protected = {source, *loads, *heat} | {node for _, _, ports in sheets for node, _ in ports}
    nodes, remap, runs = _series_reduction(branches, protected, node_count)
    source = remap[source]
    loads = {remap[k]: value for k, value in loads.items()}
    heat = {remap[k]: value for k, value in heat.items()}
    sheets = [(lid, geom, [(remap[node], shape) for node, shape in ports]) for lid, geom, ports in sheets]
    reduced = [run for run, _ in runs]
    for run, parts in runs:
        run["segments"] = [(br["start_xy"], br["end_xy"]) for br, _ in parts]
        run["flow_segments"] = [(br["element_id"], br["start_xy"], br["end_xy"]) if br["v"] == end else
                                (br["element_id"], br["end_xy"], br["start_xy"]) for br, end in parts]
    layered = None
    if isothermal_c is None and (operating or thermal_model or (len(copper.layers) >= 4 and project.board_outline)):
        from physpcb.physics.thermal_3d import LayeredBoard
        layered = LayeredBoard(project, copper, oz, thermal_model)
    if step_mil is None:
        area = sum(geom.area for _, geom, _ in sheets)
        step_mil = max(1.0, math.sqrt(area / 1750))
    diagnostics.update(model="1D + 2D FVM", isothermal_c=isothermal_c, ambient_c=AMBIENT_C,
                       convection_w_m2k=H_FACE, substrate_k_w_mk=K_FR4, limits=LIMITS.copy(),
                       levels=[], verified=False)
    previous = None
    for level in range(max_levels):
        focus = previous["crowding"].get("focus_mil", []) if previous else []
        v, stats, G, field = _level(project, sheets, reduced, len(nodes), oz, step_mil / 2**level,
                                   source, loads, heat, isothermal_c, max_iterations, max_cells,
                                   [locations[i] for i in nodes], layered, focus, operating)
        diagnostics["levels"].append(stats)
        if previous is not None:
            for key, metric, floor in (("mesh_drop_relative", "drop_mv", 1e-8),
                                      ("mesh_temperature_relative", "temperature_rise_c", 0.01)):
                stats[key] = abs(stats[metric] - previous[metric]) / max(abs(stats[metric]), floor)
        if not sheets or (previous and stats["cells"] > previous["cells"] and
                          stats["mesh_drop_relative"] <= LIMITS["mesh_drop_relative"] and
                          stats["mesh_temperature_relative"] <= LIMITS["mesh_temperature_relative"]):
            if layered:
                def reevaluate(board):
                    return _level(project, sheets, reduced, len(nodes), oz, step_mil / 2**level,
                                  source, loads, heat, isothermal_c, max_iterations, max_cells,
                                  [locations[i] for i in nodes], board, focus, operating)

                electrical_stats = stats
                v, stats, G, field = _thermal_refine(project, copper, oz, thermal_model, diagnostics,
                                                     (v, stats, G, field), reevaluate, max_rise_c, max_drop_mv)
                for key in ("mesh_drop_relative", "mesh_temperature_relative"):
                    if key in electrical_stats:
                        stats[key] = electrical_stats[key]
                diagnostics["levels"][-1] = stats
            diagnostics.update(stats, verified=True, mesh_converged=True if sheets else None)
            restored = np.zeros(node_count)
            restored[nodes] = v[:len(nodes)]
            for run, parts in runs:
                frac = 0.0
                for part, end in parts:
                    scale = part["length_mil"] / run["length_mil"] if len(parts) > 1 else 1.0
                    frac += scale
                    part.update(current_a=run["current_a"], dt_c=run["dt_c"],
                                dv_mv=run["dv_mv"]*scale, r_ohm=run["r_ohm"]*scale)
                    restored[end] = (1-frac)*v[run["u"]] + frac*v[run["v"]]
            diagnostics["adjoint"] = drop_sensitivity(
                G, v, source, loads, ((run, [part for part, _ in parts]) for run, parts in runs),
            )
            from physpcb.physics.crowding import finalize_crowding
            diagnostics["crowding"] = finalize_crowding(project, branches, oz, diagnostics["levels"])
            if field and operating is not None:
                operating.accept(field, diagnostics)
            if field and thermal_model.get("waveform") and not getattr(operating, "preparing", False):
                diagnostics["transient"] = field.transient(max_iterations, runs=runs, oz=oz, element_limits=element_limits)
            return restored
        previous = stats
    raise ValueError("Mesh convergence not established within refinement budget")
