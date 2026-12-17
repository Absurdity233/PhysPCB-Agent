"""Plan shared ground vias against measured return paths and remaining drill budget."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
import shapely as shp
from scipy.spatial import cKDTree
from shapely.geometry import Point, Polygon

from physpcb.agent.delivery_policy import required_return_findings
from physpcb.agent.dfm_repair import copper_clearance, width_extremes
from physpcb.agent.disturbance import _drills
from physpcb.copper import CopperModel
from physpcb.models import MIL_TO_MM
from physpcb.operators import _dominant_via_size
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.loop_return import (
    _ground_planes,
    _is_gnd_net,
    analyze_loop_and_return,
)
from physpcb.tx_engine import make_via_payload, new_element_id


@dataclass(frozen=True)
class Target:
    element: str
    net: str
    layers: tuple[int, ...]
    xy: tuple[float, float]
    limit_mm: float


def targets(report, config):
    lock = config.lock
    if lock.forbid_layer_change:
        return []
    locked = {n.strip().upper() for n in lock.locked_nets}
    transitions = {t.via_id: t for t in report.layer_transitions}
    result = []
    for f in required_return_findings(report, config.optimization.required_return_checks):
        if not f["target_ids"] or not f["location_mil"]:
            continue
        uid = f["target_ids"][0]
        if f["code"] == "SPLIT_PLANE_CROSSING" and uid in report.split_references:
            net, layer, limit = report.split_references[uid]
            layers = (layer,)
        elif f["code"] == "LAYER_TRANSITION_NO_RETURN_VIA" and uid in transitions:
            t = transitions[uid]
            if t.return_kind != "stitching_via" or t.ref_from_net != t.ref_to_net:
                continue
            net, layers, limit = t.ref_from_net, (t.ref_from_layer, t.ref_to_layer), t.limit_mm
        else:
            continue
        if _is_gnd_net(net) and net.strip().upper() not in locked:
            result.append(Target(uid, net, layers, tuple(f["location_mil"]), limit))
    return sorted(result, key=lambda t: (t.net, t.element))


def _grid(group, pitch=4.0):
    # Scan only the union of local search windows. Keep memory independent of
    # the distance between clusters, even on boards with a large origin offset.
    tiles = set()
    for t in group:
        x, y = (round(v / pitch) for v in t.xy)
        steps = math.ceil(t.limit_mm / (pitch * MIL_TO_MM))
        tiles.update((i, j) for i in range(x - steps, x + steps + 1) for j in range(y - steps, y + steps + 1))
    return np.asarray(sorted(tiles), dtype=float) * pitch


def _legal_points(board, copper, config, net, coords, hole, diameter, clearance):
    options = config.runtime_options
    radius = diameter / 2
    border = Polygon(board.board_outline)
    if not border.is_valid:
        return coords[:0]
    margin = max(14.0, options.get("min_edge_clearance_mil", 12.0))
    valid = shp.contains_xy(border.buffer(-radius - margin), *coords.T)
    clearance = max(6.5, clearance)
    extra = width_extremes(config)[-1] / 2
    obstacles = defaultdict(list)
    for it in copper.items:
        if it.net_name == net and it.kind not in ("PAD", "VIA"):
            continue
        gap = ipc2221_min_clearance_mil(net, it.net_name, clearance)[0]
        if it.kind == "TRACK":
            gap += extra
        if it.kind == "VIA":
            gap = max(gap, 8.0)
        obstacles[radius + gap].append(it.shape)
    for h in board.mounting_holes:
        obstacles[hole / 2 + 15 + max(h.hole_diameter, h.width, h.height, 30.0) / 2].append(Point(h.x, h.y))
    for pad in board.all_pads():
        if pad.hole_diameter > 0.5:
            obstacles[hole / 2 + 15 + pad.hole_diameter / 2].append(Point(pad.x, pad.y))
    points = shp.points(coords)
    for distance, shapes in obstacles.items():
        idx = np.flatnonzero(valid)
        hits = shp.STRtree(shapes).query(points[idx], predicate="dwithin", distance=distance)
        valid[idx[hits[0]]] = False
    return coords[valid]


def _contact_layers(regions, xy, hole, diameter):
    center = Point(xy)
    ring = center.buffer(diameter / 2).difference(center.buffer(hole / 2))
    return tuple(
        layer
        for layer, shape in regions.items()
        if shape.covers(center) and shape.intersection(ring).area >= 0.5 * ring.area
    )


def _sites(board, copper, config, group, planes, hole, diameter, coords, clearance, *, refine=False):
    net = group[0].net
    regions = {layer: nets[net] for layer, nets in planes.items() if net in nets}
    if len(regions) < 2:
        return
    counts = np.zeros(len(coords), dtype=int)
    for shape in regions.values():
        counts += shp.contains_xy(shape, *coords.T)
    coords = _legal_points(board, copper, config, net, coords[counts >= 2], hole, diameter, clearance)
    if not len(coords):
        return
    if refine:
        # Only refine legal 1 mil cells near a clearance boundary. Interior
        # points have a full ring and do not benefit from sub-mil sampling.
        interior = np.zeros(len(coords), dtype=int)
        for shape in regions.values():
            interior += shp.contains_xy(shape.buffer(-diameter / 2), *coords.T)
        boundary = coords[interior < 2]
        if len(boundary):
            offsets = np.mgrid[-0.75:1:0.25, -0.75:1:0.25].reshape(2, -1).T
            fine = np.unique((boundary[:, None, :] + offsets).reshape(-1, 2), axis=0)
            extra = _legal_points(board, copper, config, net, fine, hole, diameter, clearance)
            coords = np.unique(np.vstack([coords, extra]), axis=0)
    touching = {layer: shp.contains_xy(shape, *coords.T) for layer, shape in regions.items()}
    index = cKDTree(coords)
    by_point = defaultdict(dict)
    for t in group:
        # Coordinates in the finding are rounded to .01 mil. Reserve the error
        # so that a point on the mathematical boundary cannot gain coverage.
        for i in index.query_ball_point(t.xy, t.limit_mm / MIL_TO_MM - 0.01):
            if all(layer in touching and touching[layer][i] for layer in t.layers):
                by_point[i][t] = math.dist(t.xy, coords[i]) * MIL_TO_MM
    # Retain alternatives for spacing conflicts, preferring shorter return paths.
    grouped = defaultdict(list)
    for i, distances in by_point.items():
        xy = tuple(map(float, coords[i]))
        grouped[tuple(distances)].append((max(distances.values()), sum(distances.values()), xy))
    for covered, options in grouped.items():
        kept = []
        for _, _, xy in sorted(options):
            if any(math.dist(xy, pt) < diameter / 2 for pt in kept):
                continue
            layers = _contact_layers(regions, xy, hole, diameter)
            if len(layers) < 2 or any(not set(t.layers).issubset(layers) for t in covered):
                continue
            yield xy, layers, covered
            kept.append(xy)
            if len(kept) >= 4:
                break


def choose(sites, budget, spacing):
    """Greedy set cover with a distance tie-break and reverse deletion."""
    chosen, seen = [], set()
    while len(chosen) < budget:
        ranked = []
        for xy, layers, hits in sites:
            remaining = [math.dist(xy, t.xy) / t.limit_mm for t in hits if t not in seen]
            if remaining:
                ranked.append(
                    ((-len(remaining), max(remaining), sum(remaining), xy, hits[0].net), (xy, layers, hits))
                )
        if not ranked:
            break
        xy, layers, hits = min(ranked, key=lambda row: row[0])[1]
        chosen.append((xy, layers, hits))
        seen.update(hits)
        sites = [s for s in sites if math.dist(xy, s[0]) >= spacing]
    for i in reversed(range(len(chosen))):
        if all(any(t in other[2] for j, other in enumerate(chosen) if i != j) for t in chosen[i][2]):
            chosen.pop(i)
    return chosen


def changed_vias(original, board):
    old, new = _drills(original), _drills(board)
    return sum((old - new).values()) + sum((new - old).values())


def apply_shared_stitches(tx, config, original):
    """Re-evaluate current geometry after other edits. Never count stale copper."""
    board = tx.project
    used = changed_vias(original, board)
    limit = config.optimization.design_limits.get("max_via_changes")
    copper = CopperModel(board)
    report = analyze_loop_and_return(board, copper=copper)
    pending = targets(report, config)
    budget = len(pending) if limit is None else max(0, limit - used)
    info = dict(
        via_limit=limit,
        prior_changes=used,
        targets=len(pending),
        placements=[],
        uncovered=[t.element for t in pending],
    )
    if not pending or not budget or len(board.board_outline) < 3 or copper.unverified:
        return info
    groups = defaultdict(list)
    for t in pending:
        groups[t.net].append(t)
    planes = _ground_planes(copper)[0]
    hole, diameter = _dominant_via_size(board)
    clearance = copper_clearance(tx, config)
    sites = []
    for group in groups.values():
        missing = group
        for pitch in (4.0, 2.0, 1.0):
            if not missing:
                break
            # Keep the original group when scoring refined sites: a point
            # in a narrow pocket can replace a neighbour already on the grid.
            batch = int(2 * pitch**2)
            for start in range(0, len(missing), batch):
                coords = _grid(missing[start : start + batch], pitch)
                sites.extend(
                    _sites(
                        board,
                        copper,
                        config,
                        group,
                        planes,
                        hole,
                        diameter,
                        coords,
                        clearance,
                        refine=pitch == 1.0,
                    )
                )
            reachable = {t for _, _, hits in sites for t in hits}
            missing = [t for t in missing if t not in reachable]
    records = []
    for (x, y), layers, hits in choose(sites, budget, max(diameter + max(8.0, clearance), 28.0)):
        uid = new_element_id()
        net = hits[0].net
        records.append(
            (
                "VIA",
                uid,
                make_via_payload(
                    net_name=net, center_x=x, center_y=y, hole_diameter=hole, via_diameter=diameter
                ),
            )
        )
        info["placements"].append(
            dict(
                via_id=uid,
                net=net,
                xy_mil=[x, y],
                layers=list(layers),
                covers=[t.element for t in hits],
                max_distance_mm=round(max(math.dist(t.xy, (x, y)) for t in hits) * MIL_TO_MM, 5),
            )
        )
    if records:
        cp = tx.begin("shared return stitching")
        try:
            tx.append_records(records)
            after = analyze_loop_and_return(tx.project)
            codes = config.optimization.required_return_checks
            unresolved = required_return_findings(after, codes)
            residual = {uid for f in unresolved for uid in f["target_ids"]}
            info["uncovered"] = [t.element for t in pending if t.element in residual]
            lock_ok = tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
            if not lock_ok or len(unresolved) >= len(required_return_findings(report, codes)):
                raise ValueError("No verified return improvement within the remaining via budget")
        except Exception:
            tx.rollback(cp)
            raise
    return info
