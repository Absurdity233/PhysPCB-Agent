"""Feed an otherwise inaccessible reference ribbon through a two-sided ground landing."""

from __future__ import annotations

import math

import numpy as np
from shapely.geometry import LineString, MultiLineString, Point, Polygon
from shapely.ops import linemerge

from physpcb.agent.dfm_repair import _editable, width_extremes
from physpcb.agent.pair_corridor import _anchored, _free_space, _ribbon
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.plane_repair import _fill
from physpcb.agent.return_stitch import _legal_points, changed_vias
from physpcb.agent.runtime import _new_findings
from physpcb.copper import CopperModel, solid_components
from physpcb.models import MIL_TO_MM
from physpcb.operators import _dominant_via_size
from physpcb.physics.loop_return import analyze_loop_and_return
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import _runs, axis
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_via_payload, new_element_id


def _openings(tracks, geom, radius):
    """Rank actual gaps along joined traces, including those straddling a bend."""
    for net, lid in sorted({(t.net_name, 3 - t.layer_id) for t in tracks}):
        lines = [axis(t) for t in tracks if t.net_name == net and t.layer_id == 3 - lid]
        for chain in _runs(linemerge(MultiLineString(lines))):
            for gap in _runs(chain.difference(geom.planes[lid].buffer(-radius))):
                if gap.length >= 4 * radius:
                    yield net, lid, gap


def _landings(board, copper, config, geom, lid, free, part, region, gap, hole, diameter):
    # Intersect the eroded windows analytically. Integer grids can miss the
    # entire feasible set between a diagonal trace and a pair of fixed vias.
    other = 3 - lid
    radius = diameter / 2
    high = width_extremes(config)[-1]
    nearby = part.buffer(90)
    opposite = _free_space(copper, other, geom.ground, nearby, gap, high)
    possible = (
        opposite.intersection(free)
        .buffer(-radius)
        .intersection(region)
        .intersection(geom.cores[other].buffer(radius / 2))
    )
    candidates = []
    for site in solid_components(possible):
        for pt in (site.representative_point(), site.centroid):
            xy = round(pt.x, 4), round(pt.y, 4)
            if site.covers(Point(xy)):
                candidates.append(xy)
    if not candidates:
        return
    legal = _legal_points(board, copper, config, geom.ground, np.array(candidates), hole, diameter, gap)
    for xy in sorted(set(map(tuple, legal.tolist())), key=lambda p: (part.distance(Point(p)), p)):
        disc = Point(xy).buffer(radius, quad_segs=24)
        # The opposite landing must overlap the existing return core even
        # with the new hole subtracted. Rebuild the graph again after writing.
        if disc.intersection(geom.cores[other]).difference(Point(xy).buffer(hole / 2)).area > 1:
            yield xy, disc


def _plans(board, copper, config, geom, tracks, gap, hole, diameter, width, budget):
    radius = width / 2
    high = width_extremes(config)[-1]
    border = Polygon(board.board_outline).buffer(
        -max(14, config.runtime_options.get("min_edge_clearance_mil", 12.0))
    )
    for net, lid, opening in sorted(_openings(tracks, geom, radius), key=lambda p: -p[2].length):
        area = opening.buffer(100).intersection(border)
        free = _free_space(copper, lid, geom.ground, area, gap, high)
        safe = free.buffer(-radius - 0.25)
        for region in solid_components(safe):
            if region.intersects(geom.cores[lid]):
                continue
            for part in _runs(opening.intersection(region)):
                if part.length < width:
                    continue
                for xy, disc in _landings(
                    board, copper, config, geom, lid, free, part, region, gap, hole, diameter
                ):
                    landing = Point(xy)
                    if part.distance(landing) < diameter / 2 + radius:
                        continue
                    core = _anchored(part, region, landing, 90.0)
                    if core is None:
                        continue
                    for ribbon in _ribbon(core, geom.planes[lid], free, radius, disc):
                        opposite = Polygon([(round(x, 4), round(y, 4)) for x, y in disc.exterior.coords])
                        patches, records = [], []
                        for layer, poly in ((lid, ribbon), (3 - lid, opposite)):
                            added = poly.difference(geom.planes[layer]).area * MIL_TO_MM**2
                            records.append(_fill(layer, geom.ground, poly))
                            patches.append(
                                {
                                    "layer": layer,
                                    "ground": geom.ground,
                                    "width_mil": width,
                                    "polygon_mil": [list(p) for p in poly.exterior.coords],
                                    "added_mm2": added,
                                }
                            )
                        if sum(p["added_mm2"] for p in patches) > budget:
                            continue
                        site = {
                            "ground": geom.ground,
                            "xy_mil": list(xy),
                            "hole_mil": hole,
                            "diameter_mil": diameter,
                            "width_mil": width,
                            "layer": lid,
                            "signal": net,
                            "path_mil": [list(pt) for pt in part.coords],
                            "length_mil": part.length,
                        }
                        records.append(
                            (
                                "VIA",
                                new_element_id(),
                                make_via_payload(
                                    net_name=geom.ground,
                                    center_x=xy[0],
                                    center_y=xy[1],
                                    hole_diameter=hole,
                                    via_diameter=diameter,
                                ),
                            )
                        )
                        yield records, patches, site


def verify_bridge(board, site, geom=None):
    """Check the whole recovered interval and both annular landings after repour."""
    if not site:
        return
    width, net = site["width_mil"], site["ground"]
    geom = geom or return_geometry(board, CopperModel(board), net, width)
    layer = site["layer"]
    path = LineString(site["path_mil"])
    center = Point(site["xy_mil"])
    ring = center.buffer(site["diameter_mil"] / 2).difference(center.buffer(site["hole_mil"] / 2))
    signal = MultiLineString(
        [axis(t) for t in board.tracks.values() if t.net_name == site["signal"] and t.layer_id == 3 - layer]
    )
    if (
        geom is None
        or not any(
            v.via_id in geom.transfers
            and list(geom.transfers[v.via_id]) == site["xy_mil"]
            and v.net_name == net
            and v.hole_diameter == site["hole_mil"]
            and v.via_diameter == site["diameter_mil"]
            for v in board.vias.values()
        )
        or not signal.buffer(1e-6).covers(path)
        or not geom.cores[layer].covers(path)
        or not geom.planes[layer].buffer(-width / 2).covers(path)
        or any(ring.intersection(plane).area < 0.95 * ring.area for plane in geom.planes.values())
    ):
        raise ValueError("Reference bridge lost a landing or its continuous ground interval")


def bridge_opening(tx, original, config, route, gap):
    policy = config.optimization.pair_routing
    limits = policy["corridor"]
    ground = route["reference_preview"]["reference_net"]
    board = tx.project
    tracks = [t for t in board.tracks.values() if t.net_name in policy["nets"]]
    if (
        not limits.get("bridge_via")
        or config.lock.forbid_layer_change
        or not ground
        or ground.upper() in {n.strip().upper() for n in config.lock.locked_nets}
        or not all(_editable(t, config.lock) for t in tracks)
        or len(route.get("return_transfers", [])) >= policy["return_path"].get("max_transfer_vias", 0)
        or changed_vias(original, board) >= config.optimization.design_limits.get("max_via_changes", math.inf)
    ):
        return None
    budget = limits["max_area_mm2"] - math.fsum(p.get("added_mm2", 0) for p in route["ground_extensions"])
    width = limits["width_mil"]
    copper = CopperModel(board)
    geom = return_geometry(board, copper, ground, width)
    hole, diameter = _dominant_via_size(board)
    if geom is None or budget <= 0 or not diameter > hole > 0:
        return None
    old = path_metrics(tracks, geom)["reachable"]
    findings = analyze_loop_and_return(board, copper=copper).findings
    cp = tx.begin("bridge isolated ground ribbon")
    for i, (records, patches, site) in enumerate(
        _plans(board, copper, config, geom, tracks, gap, hole, diameter, width, budget)
    ):
        if i >= 12:
            break
        keep = False
        try:
            tx.append_records(records)
            after = copper.updated(tx.project)
            updated = return_geometry(tx.project, after, ground, width)
            verify_bridge(tx.project, site, updated)
            verify_extensions(tx.project, patches)
            new = path_metrics(tracks, updated)["reachable"]
            gain = {n: new["reference_pct"][n] - v for n, v in old["reference_pct"].items()}
            if (
                min(gain.values()) < -1e-7
                or gain[site["signal"]] <= 1e-6
                or new["max_reference_gap_mil"] > old["max_reference_gap_mil"] + 1e-6
                or tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
                or not compare_topology(copper, after).preserved
                or _new_findings(findings, analyze_loop_and_return(tx.project, copper=after).findings)
            ):
                continue
            site.update(gain_pct_points=gain)
            keep = True
            return patches, site
        except ValueError:
            continue
        finally:
            if not keep:
                tx.rollback(cp)
    return None
