"""Make room for a high-impedance section by sliding an adjacent 45-degree bend."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
import math

from shapely.geometry import LineString, Point, Polygon

from physpcb.agent.dfm_repair import _editable
from physpcb.agent.pair_fanout import clear_path, line_record
from physpcb.agent.plane_repair import _trim_pours
from physpcb.agent.runtime import _new_findings
from physpcb.agent.signal_repair import _widths
from physpcb.copper import CopperModel, track_shape
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance
from physpcb.physics.loop_return import analyze_loop_and_return, classify_signal_net
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import axis, parallel_section
from physpcb.topology import compare_topology


def _stairs(board, config, used):
    """Find untapped chains with alternating diagonal and axial legs ending at a via."""
    policy = config.optimization.pair_routing
    graph = defaultdict(list)
    for t in board.tracks.values():
        if t.net_name in policy["movable_nets"]:
            for xy in axis(t).coords:
                graph[t.net_name, t.layer_id, xy].append(t)
    vias = {(v.net_name, (v.x, v.y)) for v in board.vias.values() if v.via_type.upper() == "NORMAL"}
    for net, lid, end in sorted(graph):
        if (net == config.power_spec.net_name or classify_signal_net(net) != "slow"
                or len(used | {net}) > policy["return_path"]["max_detours"]):
            continue
        if (net, end) not in vias:
            continue
        parts, points = [], [end]
        for _ in range(4):
            choices = [t for t in graph[net, lid, points[-1]] if t not in parts]
            if len(choices) != 1:
                break
            t = choices[0]
            if (not _editable(t, config.lock) or t.raw.get("groupId") or not t.length_mil
                    or (parts and t.width != parts[0].width)):
                break
            a, b = axis(t).coords
            if max(abs(a[0]-b[0]), abs(a[1]-b[1])) < 1.e-4:
                break
            points.append(b if a == points[-1] else a)
            parts.append(t)
        if len(parts) == 4:
            yield parts[::-1], points[::-1]


def _slide(parts, points, limit):
    """Transfer lengths between parallel legs without changing either terminal tangent."""
    a, b, c, d, e = points
    steps = [(round(q[0]-p[0], 5), round(q[1]-p[1], 5)) for p, q in zip(points, points[1:])]
    unit = [(x/max(abs(x), abs(y)), y/max(abs(x), abs(y))) for x, y in steps]
    diag, straight = unit[:2]
    if (unit[:2] != unit[2:] or abs(diag[0]*diag[1]) != 1 or straight[0]*straight[1] != 0
            or sum(u*v for u,v in zip(diag, straight)) != 1):
        return
    width = parts[0].width
    for scale in (1., .75, .5, .25):
        dx = math.floor(10 * min(limit, width*.45, parts[0].length_mil/math.sqrt(2)-width/2)*scale)/10
        dy = math.floor(10 * min(limit, width*.68, parts[-1].length_mil-width/3)*scale)/10
        if min(dx, dy) <= 0:
            continue
        def move(p, x, y):
            return tuple(round(v+u*x+w*y, 4) for v,u,w in zip(p, diag, straight))
        path = [a, move(b, -dx, 0), move(c, -dx, dy), move(d, 0, dy), e]
        new = LineString(path)
        offset = new.hausdorff_distance(LineString(points))
        if (not new.is_simple or offset > limit or
                abs(new.length-math.fsum(t.length_mil for t in parts)) > 1e-6):
            continue
        yield [replace(t, start_x=p[0], start_y=p[1], end_x=q[0], end_y=q[1])
               for t, p, q in zip(parts, path, path[1:])], new, offset


def _errors(track, tracks, target, config):
    stack = JLCPCB_STACKUPS[config.stackup_code]
    values = []
    for corner in config.optimization.corners:
        layer = replace(stack, outer_copper_oz=stack.outer_copper_oz*corner.copper_scale)
        delta = corner.width_delta_mil
        for other in tracks:
            s = parallel_section(replace(track, width=track.width+delta),
                                 replace(other, width=other.width+delta), layer, field=True)
            if s:
                if s["estimated_ohm"] is None:
                    return []
                values.append(s["estimated_ohm"] - target)
    return values


def _space(board, copper, config, tracks, gap, high, cap, used):
    policy = config.optimization.pair_routing
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.))
    for parts, pts in _stairs(board, config, used):
        start = parts[0]
        old = LineString(pts)
        lid = start.layer_id
        radius = (start.width+high)/2
        near = [t for t in tracks if t.layer_id == lid and
                old.distance(axis(t)) < radius + (t.width+high)/2 + gap + 1]
        if not near:
            continue
        ignore = {("TRACK", t.line_id) for t in parts}
        # Refuse pad, tap or pour contacts along the moving interior.
        for idx in copper.query(lid, old.buffer(radius)):
            obj = copper.items[idx]
            if obj.net_name != start.net_name or (obj.kind, obj.element_id) in ignore:
                continue
            if obj.kind not in ("TRACK", "VIA", "PAD") or not any(
                    obj.shape.convex_hull.covers(Point(p)) for p in (pts[0], pts[-1])):
                break
            ignore.add((obj.kind, obj.element_id))
        else:
            for changed, line, offset in _slide(parts, pts, policy["joint"]["max_offset_mil"]):
                # The end legs are strict subsets of the original copper.
                # Check both translated legs, including their new end caps.
                interior = LineString(line.coords[1:-1])
                if not clear_path(copper, border, interior, lid, radius, start.net_name, gap, high, ignore):
                    continue
                view = replace(board, tracks={**board.tracks, **{t.line_id: t for t in changed}})
                model = CopperModel(view)
                if not compare_topology(copper, model).preserved:
                    continue
                item = next(i for i in analyze_controlled_impedance(view, stackup_code=config.stackup_code).items
                            if near[0].line_id in i.track_ids)
                request = replace(item, track_ids=[t.line_id for t in near],
                                  recommended_width_mil=min(100., cap-high))
                allowed = _widths(view, model, config, [request], True, gap)
                for t in near:
                    if t.line_id not in allowed:
                        continue
                    before = _errors(t, tracks, item.target_ohm, config)
                    if not before or min(before) <= 0:
                        continue
                    widened = replace(t, width=allowed[t.line_id])
                    after = _errors(widened, tracks, item.target_ohm, config)
                    if after and all(abs(y) < x for x, y in zip(before, after, strict=True)):
                        yield changed, line, offset, t, widened, before, after


def relieve(tx, config, route, tracks, ground, gap, high, cap):
    """Read back the complete proposed shift and width increase in one sandbox transaction."""
    policy = config.optimization.pair_routing
    if (not ground or config.lock.forbid_trace_widening or config.lock.forbid_layer_change
            or not policy.get("joint") or set(policy["nets"]) != {t.net_name for t in tracks}
            or any(not _editable(t, config.lock) for t in tracks)):
        return None
    used = {m["net"] for m in [route.get("reference_detour"), *route.get("additional_detours", [])] if m}
    board = tx.project
    locked = {n.strip().upper() for n in config.lock.locked_nets}
    if (ground.upper() in locked or any(p.net_name.upper() in locked or not p.connectivity_polygons
            or tx.record_payload("POUR", k).get("locked") for k, p in board.pours.items())):
        return None
    copper = CopperModel(board)
    width = policy["corridor"]["width_mil"]
    geom = return_geometry(board, copper, ground, width)
    if geom is None:
        return None
    old = path_metrics(tracks, geom)["reachable"]
    findings = analyze_loop_and_return(board, copper=copper).findings
    proposals = _space(board, copper, config, tracks, gap, high, cap, used)
    cp = tx.begin("slide adjacent track and widen differential section")
    for changed, path, offset, tr, new, before, after in sorted(
            proposals, key=lambda p: (max(map(abs, p[-1]))-max(p[-2]), p[2]))[:policy["joint"]["max_plans"]]:
        keep = False
        try:
            cuts = [(t.net_name, t.layer_id, track_shape(replace(t, width=t.width+high))) for t in [*changed, new]]
            records = [line_record(t) for t in [*changed, new]] + _trim_pours(board, cuts, gap+.25, copper)
            tx.append_records(records)
            updated = copper.updated(tx.project)
            geom = return_geometry(tx.project, updated, ground, width)
            if (geom is None or not compare_topology(copper, updated).preserved
                    or tx.verify_lock_integrity(cp)[:2] != (True, 0.)
                    or _new_findings(findings, analyze_loop_and_return(tx.project, copper=updated).findings)):
                continue
            reach = path_metrics(tracks, geom)["reachable"]
            if (reach["max_reference_gap_mil"] > old["max_reference_gap_mil"]+1e-6
                    or any(reach["reference_pct"][k]+1e-6 < v for k,v in old["reference_pct"].items())):
                continue
            checks = []
            for corner in config.optimization.corners:
                view, _, _ = corner.apply(tx.project, config.power_spec, config.runtime_options)
                items = analyze_controlled_impedance(view, stackup_code=config.stackup_code).items
                checks.append(next(i for i in items if tr.line_id in i.track_ids))
            if any(abs(i.measured_ohm/i.target_ohm-1)*100 > config.thresholds.get("impedance_tolerance_pct", 10.)
                   for i in checks):
                continue
            keep = True
            return dict(net=changed[0].net_name, layer=tr.layer_id, offset_mil=offset,
                        same_layer=True, after_ohm=checks[0].measured_ohm,
                        lines=[t.line_id for t in changed], path_mil=list(path.coords),
                        added_length_mil=0., patches=[], edits=len(records),
                        signal=tr.net_name, line=tr.line_id, before_width_mil=tr.width, after_width_mil=new.width,
                        before_worst_error_ohm=max(before), after_worst_error_ohm=max(map(abs, after)))
        except ValueError:
            continue
        finally:
            if not keep:
                tx.rollback(cp)
    return None
