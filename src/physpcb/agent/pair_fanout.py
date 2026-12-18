"""Move a single entry via and rebuild both its escape and interior path."""

from __future__ import annotations

from dataclasses import replace
import math

from shapely.geometry import LineString, Point, Polygon

from physpcb.agent.dfm_repair import _editable, width_extremes
from physpcb.agent.signal_repair import _widths
from physpcb.copper import CopperModel, track_shape
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_sections import axis, parallel_section, sections
from physpcb.tx_engine import new_element_id


def line_record(track):
    return ("LINE", track.line_id, dict(track.raw, startX=track.start_x, startY=track.start_y,
                                       endX=track.end_x, endY=track.end_y, width=track.width))


def clear_path(copper, border, path, layer, radius, net, gap, high, ignore):
    """Check an open trace or via disc. Editable pours get cut at write time."""
    if not border.covers(path) or path.distance(border.boundary) < radius:
        return False
    for i in copper.query(layer, path.buffer(radius + high + max(gap, 100.))):
        obstacle = copper.items[i]
        if (obstacle.kind, obstacle.element_id) in ignore or obstacle.kind == "POUR":
            continue
        distance = path.distance(obstacle.shape)
        margin = ipc2221_min_clearance_mil(net, obstacle.net_name, gap)[0]
        if distance < radius + margin + (high / 2 if obstacle.kind == "TRACK" else 0):
            return False
    return True


def fanouts(board, copper, config, selection, gap):
    """Transfer the first part of either diagonal to the escape layer.

    Alternatively resize a straight lead or bevel it and slide its opposite elbow.
    Require exactly two original track contacts on the old via, no extra
    branch, and independent clearance on both layers. Check all original
    anchors on readback, including both layers of the former via position.
    """
    settings = config.optimization.pair_routing
    _, first, second, _ = selection
    if (not settings or set(settings["nets"]) != {first.diagonal.net_name, second.diagonal.net_name}
            or config.lock.forbid_layer_change or copper.unverified
            or config.optimization.design_limits.get("max_via_changes", 2) < 2):
        return
    radius = settings["max_via_shift_mil"]
    high = width_extremes(config)[-1]
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.))
    for arm in (first, second):
        tr, start = arm.diagonal, arm.start
        net, layer = tr.net_name, tr.layer_id
        via = next(v for v in board.vias.values() if v.net_name == net and (v.x, v.y) == start)
        if not _editable(via, config.lock) or via.raw.get("locked") or via.raw.get("groupId"):
            continue
        leads = [t for t in board.tracks.values() if t.layer_id != layer and t.net_name == net
                 and start in axis(t).coords]
        if len(leads) != 1 or not _editable(leads[0], config.lock):
            continue
        lead = leads[0]
        contacts = {(copper.items[j].kind, copper.items[j].element_id)
                    for i, obj in enumerate(copper.items) if obj.kind == "VIA" and obj.element_id == via.via_id
                    for j in copper.neighbors[i] if copper.items[j].kind != "VIA"}
        if contacts != {("TRACK", tr.line_id), ("TRACK", lead.line_id)}:
            continue
        other = next(p for p in axis(lead).coords if p != start)
        # Only accept a straight or 45 degree continuation on the escape layer.
        dot = sum((x - y) * (u - x) for x, y, u in zip(start, other, arm.elbow))
        if dot < lead.length_mil * tr.length_mil / math.sqrt(2) - 1e-6:
            continue
        ignore = contacts | {("VIA", via.via_id)}
        for dest, lines in _positions(arm, lead, other, radius):
            if math.dist(start, dest) > radius:
                continue
            if lines[1].line_id == arm.lead.line_id and lines[1].length_mil > arm.lead.length_mil:
                added = LineString([arm.elbow, (lines[1].start_x, lines[1].start_y)])
                if not clear_path(copper, border, added, layer, (arm.lead.width + high) / 2,
                                  net, gap, high, ignore | {("TRACK", arm.lead.line_id)}):
                    continue
            if not all(clear_path(copper, border, Point(dest), lid, via.via_diameter / 2,
                                  net, gap, high, ignore) for lid in (1, 2)):
                continue
            escape = LineString([start, dest]) if lines[-1].line_id == lead.line_id else axis(lines[-1])
            if not clear_path(copper, border, escape, lead.layer_id,
                              (lead.width + high) / 2, net, gap, high, ignore):
                continue
            moved = replace(via, x=dest[0], y=dest[1])
            move = dict(net=net, via=via.via_id, from_mil=list(start), to_mil=list(dest),
                        distance_mil=math.dist(start, dest), escape_layer=lead.layer_id)
            yield move, moved, lines


def _positions(arm, lead, other, radius):
    start, tr = arm.start, arm.diagonal
    for step in sorted({math.floor(radius * f / math.sqrt(2)) for f in (.5, 1.)}):
        if step < 6 or step >= arm.run:
            continue
        dest = arm.point(step, step)
        yield dest, [replace(tr, start_x=dest[0], start_y=dest[1], end_x=arm.elbow[0], end_y=arm.elbow[1]),
                     replace(lead, line_id=new_element_id(), start_x=start[0], start_y=start[1],
                             end_x=dest[0], end_y=dest[1])]
    if math.dist(arm.point(0, -lead.length_mil), other) > 1e-6:
        return
    for step in (-10, -6, 6, 10):
        if abs(step) > radius or step >= arm.run or lead.length_mil + step < lead.width:
            continue
        dest = arm.point(0, step)
        elbow = arm.point(arm.run - step, arm.run)
        yield dest, [replace(tr, start_x=dest[0], start_y=dest[1], end_x=elbow[0], end_y=elbow[1]),
                     replace(arm.lead, start_x=elbow[0], start_y=elbow[1], end_x=arm.end[0], end_y=arm.end[1]),
                     replace(lead, start_x=other[0], start_y=other[1], end_x=dest[0], end_y=dest[1])]
    for step in (6, 10, 14):
        if step > radius or lead.length_mil - step < lead.width:
            continue
        dest = arm.point(-step, 0)
        corner = arm.point(0, -step)
        elbow = arm.point(arm.run - step, arm.run)
        yield dest, [replace(tr, start_x=dest[0], start_y=dest[1], end_x=elbow[0], end_y=elbow[1]),
                     replace(arm.lead, start_x=elbow[0], start_y=elbow[1], end_x=arm.end[0], end_y=arm.end[1]),
                     replace(lead, start_x=other[0], start_y=other[1], end_x=corner[0], end_y=corner[1]),
                     replace(lead, line_id=new_element_id(), start_x=corner[0], start_y=corner[1],
                             end_x=dest[0], end_y=dest[1])]


def refine_sections(board, config, tracks, item, gap, cap, options):
    """Widen high-Z asymmetric overlaps within the remaining etch envelope."""
    stack = JLCPCB_STACKUPS[config.stackup_code]
    parts = sections(tracks, {}, None, stack, item.target_ohm, options["tolerance_pct"])
    fixed = {k for p in parts if (p.get("method") != "matrix_fvm" or p["within_target"]
                                  or p["estimated_ohm"] < item.target_ohm) for k in p["lines"]}
    free = {k for p in parts for k in p["lines"]} - fixed
    by_id = {t.line_id: t for t in tracks}
    view = replace(board, tracks={**board.tracks, **by_id})
    offsets = width_extremes(config)
    request = replace(item, track_ids=sorted(free), recommended_width_mil=min(100., cap - offsets[-1]))
    copper = CopperModel(view)
    allowed = _widths(view, copper, config, [request], True, gap)
    planes = _ground_planes(copper, require_pad=True)[0]
    improvements = []
    for k in sorted(allowed, key=lambda key: tuple(axis(by_id[key]).coords)):
        old = by_id[k]
        mates = [by_id[j] for p in parts if k in p["lines"] for j in p["lines"] if k != j]

        def errors(track):
            result = []
            for c in config.optimization.corners:
                corner = replace(stack, outer_copper_oz=stack.outer_copper_oz * c.copper_scale)
                for mate in mates:
                    section = parallel_section(replace(track, width=track.width + c.width_delta_mil),
                                               replace(mate, width=mate.width + c.width_delta_mil),
                                               corner, field=True)
                    if section.get("method") != "matrix_fvm":
                        return []
                    result.append(abs(section["estimated_ohm"] - item.target_ohm))
            return result

        before = errors(old)
        if not before:
            continue
        covered = [axis(t).intersection(plane) for t in tracks if t.layer_id != old.layer_id
                   for plane in planes.get(old.layer_id, {}).values()]
        relief = gap + .25 + offsets[-1] / 2
        # A thin sliver left beside a new antipad can disappear on editor
        # repour. Reserve a clearance-width band around existing projections.
        existing = track_shape(old).buffer(relief)
        for factor in (1., .5, .25):
            trial = replace(old, width=round(old.width + factor * (allowed[k] - old.width), 2))
            extra = track_shape(trial).buffer(relief + gap).difference(existing)
            if any(extra.intersection(line).length > 1e-6 for line in covered):
                continue
            after = errors(trial)
            if not after or any(a >= b for a, b in zip(after, before)):
                continue
            update = {**by_id, k: trial}
            if any(abs(analyze_controlled_impedance(replace(board, tracks={
                    uid: replace(t, width=t.width + d) for uid, t in update.items()
            }), **options).items[0].error_pct) > options["tolerance_pct"] for d in offsets):
                continue
            by_id[k] = trial
            improvements.append(dict(line=k, before_width_mil=old.width, after_width_mil=trial.width,
                                     before_worst_error_ohm=max(before), after_worst_error_ohm=max(after)))
            break
    return list(by_id.values()), improvements
