"""Sweep connected ground ribbons along missing reference projections."""

from __future__ import annotations

from collections import defaultdict
import heapq
from itertools import combinations
import math

import numpy as np
from shapely import contains_xy, prepare

from shapely.geometry import LineString, MultiLineString, Point, Polygon
from shapely.ops import linemerge, nearest_points, unary_union

from physpcb.agent.dfm_repair import _editable
from physpcb.agent.plane_repair import _fill
from physpcb.agent.runtime import _new_findings
from physpcb.copper import CopperModel, solid_components
from physpcb.models import MIL_TO_MM
from physpcb.operators import _dominant_via_size
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.loop_return import _ground_planes, analyze_loop_and_return
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import _runs, _strip_metrics, axis, parallel_geometry
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_via_payload, new_element_id


def _free_space(copper, layer, ground, area, gap, high, *, anchors=()):
    obstacles = []
    for i in copper.query(layer, area.buffer(max(gap, 100.) + high)):
        obj = copper.items[i]
        if obj.net_name == ground and obj.kind in ("POUR", "FILL", "TRACK"):
            continue
        if obj.kind == "PAD" and obj.net_name == ground and obj.element_id in anchors:
            continue
        margin = ipc2221_min_clearance_mil(ground, obj.net_name, gap)[0]
        if obj.kind == "TRACK":
            margin += high / 2
        # Keep out drill interiors as well as annular copper.
        shape = obj.shape.convex_hull if obj.kind == "VIA" else obj.shape
        obstacles.append(shape.buffer(margin + .5))
    return area.difference(unary_union(obstacles))


def _bypass(path, safe, anchor, reach):
    """Bounded multi-source shortest path to a ground core around fixed obstacles."""
    area = next((p for p in solid_components(safe)
                 if p.covers(path.interpolate(.5, normalized=True)) and p.intersects(anchor)), None)
    if area is None:
        return None
    target = area.intersection(anchor)
    if target.distance(path) > reach:
        return None
    x0, y0, x1, y1 = path.bounds
    step = max(.75, (max(x1-x0, y1-y0) + 2*reach) / 512)
    xs = np.arange(x0-reach, x1+reach, step)
    ys = np.arange(y0-reach, y1+reach, step)
    prepare(area)
    free = contains_xy(area, xs[None, :], ys[:, None])
    goal = contains_xy(target, xs[None, :], ys[:, None])
    queue, prev, cost, source = [], {}, {}, {}

    def xy(key):
        return xs[key[0]], ys[key[1]]

    count = min(512, math.ceil(path.length / step))
    for j in range(count + 1):
        point = path.interpolate(j/count, normalized=True)
        key = round((point.x-xs[0])/step), round((point.y-ys[0])/step)
        if free[key[1], key[0]] and key not in cost and area.covers(LineString([point, xy(key)])):
            cost[key] = math.dist(point.coords[0], xy(key))
            source[key] = point.coords[0]
            prev[key] = None
            heapq.heappush(queue, (cost[key], key))
    while queue:
        length, key = heapq.heappop(queue)
        if length > cost[key]:
            continue
        if goal[key[1], key[0]]:
            pts = []
            while key is not None:
                pts.append(xy(key))
                if prev[key] is None:
                    pts.append(source[key])
                key = prev[key]
            # Shorten the raster path only along fully contained chords.
            result = [pts[0]]
            while len(pts) > 1:
                n = next((i for i in range(len(pts)-1, 0, -1)
                          if area.covers(LineString([pts[0], pts[i]]))), None)
                if not n:
                    return None
                result.append(pts[n])
                pts = pts[n:]
            return LineString(result)
        for dx, dy in ((1,0), (0,1), (-1,0), (0,-1), (1,1), (1,-1), (-1,1), (-1,-1)):
            k = key[0]+dx, key[1]+dy
            dist = length + step * math.hypot(dx, dy)
            if (dist > reach or dist >= cost.get(k, math.inf) or not 0 <= k[0] < len(xs)
                    or not 0 <= k[1] < len(ys) or not free[k[1], k[0]]):
                continue
            if area.covers(LineString([xy(key), xy(k)])):
                cost[k], prev[k] = dist, key
                heapq.heappush(queue, (dist, k))
    return None


def _anchored(path, safe, anchor, reach):
    """Attach inside an eroded main plane via a visible full-width bridge."""
    if path.intersects(anchor):
        return path
    best = None
    for start in (path, *(path.interpolate(f, normalized=True) for f in (0., .25, .5, .75, 1.))):
        a, b = nearest_points(start, anchor)
        bridge = LineString([a, b])
        if (bridge.length <= reach and safe.covers(bridge)
                and (best is None or bridge.length < best.length)):
            best = bridge
    if best is None:
        best = _bypass(path, safe, anchor, reach)
    return None if best is None else path.union(best)


def _ribbon(core, plane, free, radius, landing=None):
    # Allow for the polygonal approximation of round caps and the
    # 4-decimal native coordinates when checking minimum width.
    raw = core.buffer(radius + .1, quad_segs=12)
    if landing is not None:
        raw = raw.union(landing)
    if raw.geom_type != "Polygon" or raw.interiors:
        return
    poly = Polygon([(round(x, 4), round(y, 4)) for x, y in raw.exterior.coords])
    if (poly.is_valid and free.covers(poly) and poly.buffer(-radius).covers(core)
            and (landing is not None or not poly.intersection(plane).buffer(-radius * .8).is_empty)):
        yield poly


def _stitch_candidates(lines, plane, free, radius, reach, sites, diameter):
    """Feed an otherwise isolated ribbon through a via on existing opposite ground."""
    safe = free.buffer(-radius - .25)
    for line in lines:
        for part in _runs(line.intersection(safe).difference(plane.buffer(-radius))):
            if part.length < 2 * radius or part.distance(sites) > reach:
                continue
            region = next((p for p in solid_components(safe) if p.covers(part.interpolate(.5, normalized=True))), None)
            if region is None or region.intersects(plane.buffer(-radius)):
                continue
            land = sites.intersection(region)
            if land.is_empty or land.distance(part) > reach:
                continue
            core = _anchored(part, safe, land, reach)
            if core is None:
                continue
            pos = nearest_points(core, land)[1]
            xy = round(pos.x, 4), round(pos.y, 4)
            disc = Point(xy).buffer(diameter / 2, quad_segs=16)
            for poly in _ribbon(core, plane, free, radius, disc):
                yield poly, xy


def _candidates(lines, strips, plane, free, radius, reach):
    # Routing the centre in eroded free space preserves the specified
    # width around obstacles, including the inside of 45 degree turns.
    safe = free.buffer(-radius - .25)
    anchor = plane.buffer(-radius).intersection(safe)
    if safe.is_empty or anchor.is_empty:
        return
    # A narrow slot between fully supported axes is invisible to an
    # axis-only router. Include the area between both conductors.
    for strip, _, _, _, _ in strips:
        missing = strip.difference(plane)
        if missing.area > 1e-8:
            for part in solid_components(missing.buffer(radius).intersection(safe)):
                if part.intersects(anchor):
                    yield from _ribbon(part, plane, free, radius)
    for line in lines:
        for part in _runs(line.intersection(safe).difference(anchor)):
            if part.length < radius or part.distance(anchor) > reach:
                continue
            joined = _anchored(part, safe, anchor, reach)
            if joined is None:
                continue
            yield from _ribbon(joined, plane, free, radius)


def _score(lines, strips, plane, radius):
    inner = plane.buffer(-radius)
    gaps = [part.length for line in lines for part in _runs(line.difference(plane))]
    supported = math.fsum(line.intersection(inner).length for line in lines)
    paired = math.fsum(_strip_metrics(strip, plane, project, lo, hi)[0]
                       for strip, project, lo, hi, _ in strips)
    return max(gaps, default=0.), supported, math.fsum(gaps), paired


def _continuous(lines, plane, free, radius, *, reach=0.):
    """Span all slots on a feasible run with one ribbon, including narrow scattered islands."""
    core = plane.buffer(-radius)
    safe = free.buffer(-radius-.25)
    for line in lines:
        for span in _runs(line.intersection(safe)):
            if span.length < (2 if reach else 4)*radius:
                continue
            gaps = list(_runs(span.difference(core)))
            if not gaps or math.fsum(part.length for part in gaps) < 2*radius:
                continue
            # Overlap the sound plane on both sides where available. The
            # entire route has to survive erosion, not just the sample points.
            if span.intersects(core):
                yield from _ribbon(span, plane, free, radius)
            elif reach and span.distance(core) <= reach:
                # The entire feasible run may be in a slot. Seek a full-width
                # side connection to the main plane around pins and antipads.
                joined = _anchored(span, safe, core.intersection(safe), reach)
                if joined is not None:
                    yield from _ribbon(joined, plane, free, radius)


def cross_bridges(board, tracks, ground, spread, width, gap, high, budget, *, pad_anchors=()):
    """Span between the axes wherever an entire transverse section is clear."""
    if not spread or budget <= 0:
        return [], []
    copper = CopperModel(board)
    planes = _ground_planes(copper, require_pad=True)[0]
    radius = width/2
    for a in tracks:
        if a.net_name != spread["net"] or a.width != spread["width_mil"]:
            continue
        for b in tracks:
            if b.width != spread["mate_width_mil"] or not (g := parallel_geometry(a,b)):
                continue
            strip, project, lo, hi, _ = g
            ref = 3-a.layer_id
            plane = planes.get(ref, {}).get(ground)
            if plane is None or abs(hi-lo-spread["overlap_mil"]) > 1e-4:
                continue
            # Only explicitly named ground lands may accept a ribbon.
            # Leave the interior free and check the landing again after save.
            pads = {p.pad_id: f"{p.designator}.{p.num}" for p in board.all_pads()
                    if p.net_name == ground and p.layer_id == ref and not p.hole_diameter
                    and f"{p.designator}.{p.num}" in pad_anchors}
            lands = {o.element_id: o.shape for o in copper.items
                     if o.kind == "PAD" and o.layer_id == ref and o.element_id in pads
                     and not o.shape.buffer(-width-.5).is_empty}
            free = _free_space(copper,ref,ground,strip.buffer(width+1),gap,high,anchors=lands)
            for shape in lands.values():
                free = free.difference(shape.buffer(-width))
            safe = free.buffer(-radius-.25)
            # Subtract the projections of *all* keepouts, including internal
            # holes, from the available axial interval.
            spans = [(lo,hi)]
            for obstacle in solid_components(strip.difference(safe)):
                coords = [project(x,y) for x,y in obstacle.exterior.coords]
                x,y = min(coords),max(coords)
                spans = [(p,q) for u,v in spans for p,q in ((u,min(v,x)),(max(u,y),v)) if q-p>1e-6]
            records, patches = [], []
            for u,v in sorted(spans,key=lambda pair:pair[0]-pair[1]):
                if v-u < width or len(records) >= 4:
                    continue
                start,end = axis(a).interpolate(u),axis(a).interpolate(v)
                bridge = Polygon([start,end,nearest_points(end,axis(b))[1],nearest_points(start,axis(b))[1]])
                if plane.buffer(-radius).covers(bridge):
                    continue
                for poly in _ribbon(bridge,plane,free,radius):
                    touched = {k: shape for k, shape in lands.items() if poly.intersects(shape)}
                    if any(poly.intersection(shape).buffer(-width*.35).is_empty for shape in touched.values()):
                        continue
                    added = poly.difference(plane).area * MIL_TO_MM**2
                    if not 1e-8 < added <= budget:
                        continue
                    budget -= added
                    records.append(_fill(ref,ground,poly))
                    patches.append(dict(ground=ground,layer=ref,width_mil=width,added_mm2=added,
                                        polygon_mil=[list(p) for p in poly.exterior.coords],
                                        cross_strip_mil=[list(p) for p in bridge.exterior.coords],
                                        length_mil=v-u))
                    if touched:
                        patches[-1]["pad_anchors"] = {k: pads[k] for k in touched}
                    plane = plane.union(poly)
            return records,patches
    return [], []


def corridor_metrics(tracks, planes, ground, width):
    """Join bends but break the support run at every reference-layer transition."""
    groups = defaultdict(list)
    for tr in tracks:
        groups[tr.net_name, 3-tr.layer_id].append(axis(tr))
    cores = {}
    lengths, supported, longest, gaps = (defaultdict(float) for _ in range(4))
    for (net, ref), group in groups.items():
        if ref not in cores:
            plane = planes.get(ref, {}).get(ground)
            cores[ref] = plane.buffer(-width / 2) if plane is not None else Polygon()
        for path in _runs(linemerge(MultiLineString(group))):
            lengths[net] += path.length
            spans = [p.length for p in _runs(path.intersection(cores[ref]))]
            missing = [p.length for p in _runs(path.difference(cores[ref]))]
            supported[net] += math.fsum(spans)
            longest[net] = max([longest[net], *spans])
            gaps[net] = max([gaps[net], *missing])
    return dict(width_mil=width, supported_mil=dict(supported), longest_run_mil=dict(longest),
                longest_gap_mil=dict(gaps),
                supported_pct={n: 100 * supported[n] / total for n, total in lengths.items() if total})


def build_corridors(board, tracks, config, ground, gap, high, *, used_vias=0, continuous=False,
                    side_connections=False):
    """Greedily bridge the longest openings on either layer within one area budget."""
    options = config.optimization.pair_routing
    limits = options.get("corridor")
    if (not limits or not ground or config.lock.forbid_layer_change
            or ground.upper() in {n.strip().upper() for n in config.lock.locked_nets}
            or set(options["nets"]) != {t.net_name for t in tracks}
            or any(not _editable(t, config.lock) for t in tracks)):
        return [], []
    copper = CopperModel(board)
    if copper.unverified or any(layer not in (1, 2) for layer in copper.layers):
        return [], []
    planes = _ground_planes(copper, require_pad=True)[0]
    radius = limits["width_mil"] / 2
    budget = min(limits["max_area_mm2"], config.optimization.design_limits.get("max_changed_copper_mm2", math.inf))
    reach = max(120., 4 * radius)
    allow_via = (limits.get("stitch", False) and
                 config.optimization.design_limits.get("max_via_changes", math.inf) > used_vias)
    hole, diameter = _dominant_via_size(board)
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.) - .5)
    layers, pending = {}, []
    for ref in (1, 2):
        plane = planes.get(ref, {}).get(ground)
        lines = []
        for net in sorted(options["nets"]):
            group = [axis(t) for t in tracks if t.net_name == net and t.layer_id == 3 - ref]
            if group:
                lines.extend(_runs(linemerge(MultiLineString(group))))
        if not lines or plane is None:
            continue
        area = MultiLineString(lines).buffer(reach + radius + 1).intersection(border)
        free = _free_space(copper, ref, ground, area, gap, high)
        strips = [g for a, b in combinations(tracks, 2) if a.layer_id == 3-ref
                  and (g := parallel_geometry(a, b)) and 0 < g[-1] <= 2*reach]
        layers[ref] = lines, strips, plane
        source = (_continuous(lines, plane, free, radius, reach=reach if side_connections else 0.) if continuous else
                  _candidates(lines, strips, plane, free, radius, reach))
        for shape in source:
            pending.append((ref, shape, None))
        other = planes.get(3-ref, {}).get(ground)
        if allow_via and other is not None and diameter > hole > 0:
            opposite = _free_space(copper, 3-ref, ground, area, gap, high)
            sites = free.intersection(other).intersection(opposite).buffer(-diameter / 2 - 1.)
            if not sites.is_empty:
                for shape, xy in _stitch_candidates(lines, plane, free, radius, reach, sites, diameter):
                    pending.append((ref, shape, xy))
    records, patches = [], []
    while pending and len(records) < 12:
        best = None
        current = {ref: _score(*state, radius) for ref, state in layers.items()}
        for i, (ref, shape, xy) in enumerate(pending):
            if xy is not None and not allow_via:
                continue
            lines, strips, plane = layers[ref]
            area_mm2 = shape.difference(plane).area * MIL_TO_MM**2
            if not 1e-8 < area_mm2 <= budget:
                continue
            merged = plane.union(shape)
            worst, supported, missing, paired = _score(lines, strips, merged, radius)
            old = current[ref]
            gain = supported - old[1]
            if gain < radius and paired - old[3] < 1e-5:
                continue
            key = (round(old[0] - worst, 4), round(paired-old[3], 4),
                   round(old[2] - missing, 4), round(gain, 4), -area_mm2)
            if best is None or key > best[0]:
                best = key, i, merged, area_mm2
        if best is None:
            break
        key, index, merged, area = best
        ref, shape, xy = pending.pop(index)
        layers[ref] = (*layers[ref][:2], merged)
        budget -= area
        records.append(_fill(ref, ground, shape))
        patches.append(dict(layer=ref, ground=ground, width_mil=2 * radius,
                            polygon_mil=[list(p) for p in shape.exterior.coords],
                            added_mm2=area, strip_gain_mil=key[1], gain_mil=key[2], supported_gain_mil=key[3]))
        if xy is not None:
            allow_via = False
            records.append(("VIA", new_element_id(), make_via_payload(
                net_name=ground, center_x=xy[0], center_y=xy[1], hole_diameter=hole, via_diameter=diameter)))
            patches[-1]["stitch"] = dict(xy_mil=list(xy), hole_mil=hole, diameter_mil=diameter)
    return records, patches


def _pad_bridges(copper, geometry, board, tracks, config, gap, high, budget):
    """Bridge real gaps at named unplated lands. Never draw over a pad interior."""
    policy = config.optimization.pair_routing
    pins = policy["return_path"]["pad_anchors"]
    width = policy["corridor"]["width_mil"]
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.) - .5)
    ground = geometry.ground
    for lid in (1, 2):
        pads = {key: p.shape for key, (name, p) in geometry.pads.items()
                if name in pins and p.layer_id == lid and not p.shape.buffer(-width-.5).is_empty}
        if not pads:
            continue
        lines = []
        for net in sorted(policy["nets"]):
            group = [axis(t) for t in tracks if t.net_name == net and t.layer_id == 3-lid]
            if group:
                lines.extend(_runs(linemerge(MultiLineString(group))))
        if not lines:
            continue
        area = MultiLineString(lines).buffer(120+width).intersection(border)
        free = _free_space(copper, lid, ground, area, gap, high, anchors=pads)
        plane = geometry.planes[lid]
        support = unary_union([plane, *pads.values()])
        actual = geometry.copper[lid]
        for poly in _candidates(lines, [], support, free, width/2, 120.):
            touched = {k: s for k, s in pads.items() if poly.intersects(s)}
            if not touched or any(poly.intersects(s.buffer(-width-.5)) or
                                  poly.intersection(s).buffer(-width*.35).is_empty
                                  for s in touched.values()):
                continue
            # Require two broad ends, never a dangling extension from one pad.
            if len(touched) == 1 and poly.intersection(plane).buffer(-width*.35).is_empty:
                continue
            gain = math.fsum(line.intersection(poly.difference(actual)).length for line in lines)
            area_mm2 = poly.difference(actual).area * MIL_TO_MM**2
            if gain < width/2 or not 1e-8 < area_mm2 <= budget:
                continue
            yield _fill(lid, ground, poly), dict(
                ground=ground, layer=lid, polygon_mil=[list(p) for p in poly.exterior.coords],
                width_mil=width, added_mm2=area_mm2, gain_mil=gain,
                pad_anchors={k: geometry.pads[k][0] for k in touched})
            budget -= area_mm2
            actual = actual.union(poly)


def connect_pads(tx, tracks, config, ground, gap, high, patches):
    """Keep joint connections only if the full-width return graph improves on readback."""
    options = config.optimization.pair_routing
    if (not ground or not options.get("return_path", {}).get("pad_anchors")
            or config.lock.forbid_layer_change or set(options["nets"]) != {t.net_name for t in tracks}
            or ground.upper() in {n.strip().upper() for n in config.lock.locked_nets}
            or any(not _editable(t, config.lock) for t in tracks)):
        return []
    limits = options["corridor"]
    width = limits["width_mil"]
    budget = min(limits["max_area_mm2"], config.optimization.design_limits.get("max_changed_copper_mm2", math.inf))
    budget -= math.fsum(p.get("added_mm2", 0) for p in patches)
    if budget <= 0:
        return []
    original = CopperModel(tx.project)
    prior = return_geometry(tx.project, original, ground, width)
    if prior is None:
        return []
    proposals = list(_pad_bridges(original, prior, tx.project, tracks, config, gap, high, budget))
    if not proposals:
        return []
    old = path_metrics(tracks, prior)["reachable"]
    findings = analyze_loop_and_return(tx.project, copper=original).findings
    cp = tx.begin("ground pad bridges")
    # First try the complete network. If it creates a new plane edge or
    # loses a landing, rank smaller networks after real transactional readback.
    best = None
    trials = 0
    try:
        for count in range(len(proposals), 0, -1):
            for batch in combinations(proposals, count):
                if trials >= 16:
                    break
                trials += 1
                tx.append_records([record for record, _ in batch])
                try:
                    updated = original.updated(tx.project)
                    after = return_geometry(tx.project, updated, ground, width)
                    if (after is None or any(after.depth.get(k) is None for _, p in batch for k in p["pad_anchors"])
                            or tx.verify_lock_integrity(cp)[:2] != (True, 0.)
                            or not compare_topology(original, updated).preserved):
                        continue
                    new = path_metrics(tracks, after)["reachable"]
                    gains = [new["reference_pct"][n]-pct for n, pct in old["reference_pct"].items()]
                    if (min(gains) < -1e-7 or max(gains) <= 1e-6
                            or new["max_reference_gap_mil"] > old["max_reference_gap_mil"]+1e-7
                            or _new_findings(findings, analyze_loop_and_return(tx.project, copper=updated).findings)):
                        continue
                    score = (round(min(gains), 6), -round(new["max_reference_gap_mil"], 5),
                             round(math.fsum(gains), 6), -math.fsum(p["added_mm2"] for _, p in batch))
                    if best is None or score > best[0]:
                        best = score, batch
                finally:
                    tx.rollback(cp)
            if trials >= 16 or (count == len(proposals) and best is not None):
                break
        if best:
            tx.append_records([record for record, _ in best[1]])
            if tx.verify_lock_integrity(cp)[:2] != (True, 0.):
                raise ValueError("Ground pad bridge replay changed locked geometry")
            return [patch for _, patch in best[1]]
    except Exception:
        tx.rollback(cp)
        raise
    return []
