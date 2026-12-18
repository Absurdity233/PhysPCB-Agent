"""Connect a width-isolated reference region to reachable copper on the other layer."""

from __future__ import annotations

import math

import numpy as np
import shapely as shp
from shapely.ops import unary_union

from physpcb.agent.dfm_repair import copper_clearance
from physpcb.agent.return_stitch import _contact_layers, _legal_points, changed_vias
from physpcb.agent.runtime import _new_findings
from physpcb.copper import CopperModel, solid_components
from physpcb.operators import _dominant_via_size
from physpcb.physics.loop_return import analyze_loop_and_return
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import axis
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_via_payload, new_element_id


def _sites(board, copper, geom, tracks, config, gap, hole, diameter, width):
    """Require two existing planes, no extra pour and an accessible opposite core."""
    ranked = []
    for lid in (1, 2):
        signal = unary_union([axis(t) for t in tracks if t.layer_id == 3-lid])
        if signal.is_empty:
            continue
        for core in solid_components(geom.copper[lid].buffer(-width/2)):
            if core.intersects(geom.cores[lid]):
                continue
            projected = signal.intersection(core)
            if projected.length < width:
                continue
            land = core.intersection(geom.cores[3-lid]).intersection(projected.buffer(150))
            for plane in geom.planes.values():
                land = land.intersection(plane)
            if land.is_empty or land.area <= 0:
                continue
            x, y, u, v = land.bounds
            step = max(1, math.ceil(max(u-x, v-y)/384))
            xs, ys = np.meshgrid(np.arange(math.ceil(x), u, step), np.arange(math.ceil(y), v, step))
            valid = shp.contains_xy(land, xs, ys)
            coords = np.column_stack((xs[valid], ys[valid]))
            if not len(coords):
                continue
            legal = _legal_points(board, copper, config, geom.ground, coords, hole, diameter, gap)
            if not len(legal):
                continue
            distances = shp.distance(projected, shp.points(legal))
            selected = []
            for i in np.argsort(distances, kind="stable"):
                xy = tuple(map(float, legal[i]))
                if any(math.dist(xy, pt) < diameter/2 for pt in selected):
                    continue
                if len(_contact_layers(geom.planes, xy, hole, diameter)) != 2:
                    continue
                ranked.append((-projected.length, float(distances[i]), xy, lid))
                selected.append(xy)
                if len(selected) == 3:
                    break
    return sorted(ranked)[:8]


def verify_transfers(board, route):
    sites = route.get("return_transfers")
    if not sites:
        return
    net, width = sites[0]["ground"], sites[0]["width_mil"]
    geom = return_geometry(board, CopperModel(board), net, width)
    for site in sites:
        if geom is None or not any(
            v.via_id in geom.transfers and [v.x, v.y] == site["xy_mil"] and v.net_name == net
            and v.hole_diameter == site["hole_mil"] and v.via_diameter == site["diameter_mil"]
            for v in board.vias.values()
        ):
            raise ValueError("Saved return transfer lost its plated connection")


def apply_transfers(tx, original, config, route):
    """Spend only the via budget left after mandatory shared stitching."""
    policy = config.optimization.pair_routing
    limit = policy.get("return_path", {}).get("max_transfer_vias", 0)
    if not limit or set(policy["nets"]) != set(route["after_mil"]) or config.lock.forbid_layer_change:
        return []
    net = route["reference_preview"]["reference_net"]
    if not net or net.upper() in {n.strip().upper() for n in config.lock.locked_nets}:
        return []
    width = policy["corridor"]["width_mil"]
    left = config.optimization.design_limits.get("max_via_changes", math.inf) - changed_vias(original, tx.project)
    if left <= 0:
        return []
    gap = copper_clearance(tx, config)
    hole, diameter = _dominant_via_size(tx.project)
    placements = []
    tracks = [t for t in tx.project.tracks.values() if t.net_name in policy["nets"]]
    while len(placements) < min(limit, left):
        board = tx.project
        copper = CopperModel(board)
        geom = return_geometry(board, copper, net, width)
        if geom is None:
            break
        candidates = _sites(board, copper, geom, tracks, config, gap, hole, diameter, width)
        if not candidates:
            break
        baseline = path_metrics(tracks, geom)["reachable"]
        old = analyze_loop_and_return(board, copper=copper)
        for _, _, xy, lid in candidates:
            cp = tx.begin("restore width-qualified return")
            uid = new_element_id()
            try:
                tx.append_records([("VIA", uid, make_via_payload(
                    net_name=net, center_x=xy[0], center_y=xy[1], hole_diameter=hole, via_diameter=diameter))])
                updated = copper.updated(tx.project)
                new = return_geometry(tx.project, updated, net, width)
                if (new is not None and uid in new.transfers and compare_topology(copper, updated).preserved
                        and tx.verify_lock_integrity(cp)[:2] == (True, 0.)):
                    after = path_metrics(tracks, new)["reachable"]
                    gain = {n: after["reference_pct"][n]-pct for n, pct in baseline["reference_pct"].items()}
                    if (min(gain.values()) >= -1e-7 and max(gain.values()) > 1e-6
                            and after["max_reference_gap_mil"] <= baseline["max_reference_gap_mil"]+1e-7
                            and not _new_findings(old.findings, analyze_loop_and_return(tx.project, copper=updated).findings)):
                        placements.append(dict(xy_mil=list(xy), layer=lid, ground=net, gain_pct_points=gain,
                                               hole_mil=hole, diameter_mil=diameter, width_mil=width))
                        break
            except Exception:
                tx.rollback(cp)
                raise
            tx.rollback(cp)
        else:
            break
    return placements
