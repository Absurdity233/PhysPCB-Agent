"""Balance bend copper and tune common connector runs in clearance-limited windows."""

from __future__ import annotations

import itertools
import math
from dataclasses import replace

from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from physpcb.agent.dfm_repair import _editable, width_extremes
from physpcb.agent.pair_bridge import bridge_opening
from physpcb.agent.pair_corridor import build_corridors, cross_bridges
from physpcb.agent.pair_fanout import line_record
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_match import match_launch
from physpcb.agent.pair_relief import relieve_parallel
from physpcb.agent.paired_route import _min_gap
from physpcb.agent.plane_repair import _trim_pours
from physpcb.agent.signal_repair import _widths
from physpcb.copper import CopperModel, track_shape
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.impedance import JLCPCB_STACKUPS, analyze_controlled_impedance
from physpcb.physics.pair_link import field_section, shared_lines, trace_link
from physpcb.physics.pair_sections import axis, parallel_geometry, parallel_section
from physpcb.topology import compare_topology
from physpcb.tx_engine import new_element_id


def _corners(config):
    stack = JLCPCB_STACKUPS[config.stackup_code]
    for corner in config.optimization.corners:
        yield corner, replace(stack, outer_copper_oz=stack.outer_copper_oz * corner.copper_scale)


def _errors(a, b, config, target):
    values = []
    for corner, stack in _corners(config):
        u, v = (replace(t, width=t.width + corner.width_delta_mil) for t in (a, b))
        part = parallel_section(u, v, stack)
        if not part:
            return []
        z = field_section(part, stack, target, 0)["estimated_ohm"]
        if z is None:
            return []
        values.append(z - target)
    return values


def _balanced(board, copper, config, route, original, cap):
    """Trade oversized compensation bends for wider short necks without moving endpoints."""
    tracks = [t for t in board.tracks.values() if t.net_name in route["after_mil"]]
    layer = route["layer"]
    trunk = route["trunk_width_mil"]
    target = route["target_ohm"]
    gap = route["clearance_mil"]
    high = width_extremes(config)[-1]
    item = next(
        i
        for i in analyze_controlled_impedance(board, stackup_code=config.stackup_code).items
        if i.net_name == route["pair"]
    )
    eligible = {
        t.line_id: t
        for t in tracks
        if t.layer_id == layer
        and t.length_mil <= trunk
        and _editable(t, config.lock)
        and not t.raw.get("groupId")
    }
    mates = {k: [s for s in tracks if parallel_geometry(t, s)] for k, t in eligible.items()}

    def allowance(t, maximum):
        request = replace(item, track_ids=[t.line_id], recommended_width_mil=min(maximum, cap - high))
        return _widths(board, copper, config, [request], True, gap).get(t.line_id, t.width)

    changed = {}
    for k, t in eligible.items():
        if not mates[k]:
            if t.width < trunk:
                changed[k] = replace(t, width=allowance(t, trunk))
            elif k not in original.tracks:
                changed[k] = replace(t, width=trunk)
        elif len(mates[k]) == 1 and t.width > trunk and k not in original.tracks:
            other = mates[k][0]
            if len(mates.get(other.line_id, ())) != 1 or other.width >= trunk:
                continue
            # Preserve the pair's total width at the bend, then check the
            # actual area and every corner instead of widening both to the cap.
            w = min(allowance(other, t.width), round((t.width + other.width) / 2, 2))
            if w < trunk:
                continue
            u, v = replace(t, width=w), replace(other, width=w)
            before, after = _errors(t, other, config, target), _errors(u, v, config, target)
            if before and after and all(abs(x) < abs(y) for x, y in zip(after, before)):
                changed[k], changed[other.line_id] = u, v
    changed = {k: t for k, t in changed.items() if board.tracks[k].width != t.width}
    if not changed:
        return {}
    # Independent neck limits can compete for the same space at a bend.
    # Drop the unpaired widening first, then recheck the complete pair.
    for k, t in list(changed.items()):
        if (
            not mates[k]
            and t.width > board.tracks[k].width
            and any(
                u.net_name != t.net_name and axis(t).distance(axis(u)) < gap + high + (t.width + u.width) / 2
                for u in changed.values()
            )
        ):
            del changed[k]
    trial = replace(board, tracks={**board.tracks, **changed})
    rows = [trial.tracks[t.line_id] for t in tracks]
    if any(
        axis(a).distance(axis(b)) < (a.width + b.width) / 2 + gap + high
        for a in rows
        for b in rows
        if a.layer_id == b.layer_id and a.net_name < b.net_name
    ):
        return {}
    for corner in config.optimization.corners:
        view = corner.apply(trial, config.power_spec, config.runtime_options)[0]
        check = next(
            i
            for i in analyze_controlled_impedance(view, stackup_code=config.stackup_code).items
            if i.net_name == route["pair"]
        )
        if 100 * abs(check.measured_ohm / target - 1) > config.thresholds.get("impedance_tolerance_pct", 10.0):
            return {}
    if (
        unary_union([track_shape(t) for t in rows if t.layer_id == layer]).area
        >= unary_union([track_shape(t) for t in tracks if t.layer_id == layer]).area
    ):
        return {}
    return changed


def _window(t, a, b):
    return replace(t, start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1])


def _limit(t, mate, copper, border, gap, high, maximum):
    line = axis(t)
    if not border.covers(line):
        return t.width
    maximum = min(maximum, 2 * line.distance(border.boundary) - high)
    for i in copper.query(t.layer_id, line.buffer(maximum / 2 + max(gap, 100) + high)):
        o = copper.items[i]
        if o.net_name == t.net_name or o.kind == "POUR" or (o.kind == "TRACK" and o.element_id == mate.line_id):
            continue
        margin = ipc2221_min_clearance_mil(t.net_name, o.net_name, gap)[0] + 0.1
        space = 2 * (line.distance(o.shape) - margin) - high * (2 if o.kind == "TRACK" else 1)
        maximum = min(maximum, space)
    return max(t.width, math.floor(maximum * 100) / 100)


def _windows(a, b, copper, board, config, gap, cap, target):
    """Split at common stations. Check swept end caps against copper and the opposing pitch."""
    _, project, lo, hi, pitch = parallel_geometry(a, b)
    high = width_extremes(config)[-1]
    step = config.optimization.pair_routing["link"]["max_width_step_mil"]
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12))
    limit = min(cap - high, pitch - gap - high - 0.1)
    if max(a.width, b.width) >= limit:
        return None
    count = min(48, max(1, int((hi - lo) / 24)))
    cuts = [lo + (hi - lo) * i / count for i in range(count + 1)]
    before = _errors(a, b, config, target)
    if not before or min(before) <= 0:
        return None
    runs = []
    lines = [axis(a), axis(b)]
    for x, y in itertools.pairwise(cuts):
        widths = []
        for t, other, line in ((a, b, lines[0]), (b, a, lines[1])):
            pts = [line.interpolate(line.project(lines[0].interpolate(z))).coords[0] for z in (x, y)]
            segment = _window(t, *pts)
            widths.append(_limit(segment, other, copper, border, gap, high, min(limit, t.width + step)))
        if runs and widths == runs[-1][2]:
            runs[-1] = runs[-1][0], y, widths
        else:
            runs.append((x, y, widths))
    # Use one neck through the via launch, including any nearby pinch.
    # Avoid a brief bulge before a thinner section.
    launch = 0
    for side, t in enumerate((a, b)):
        pinches = [i for i, (_, _, w) in enumerate(runs) if w[side] < t.width + 1.0]
        if pinches:
            group = (
                runs[: max(pinches) + 1] if min(pinches) + max(pinches) <= len(runs) else runs[min(pinches) :]
            )
            if group[0] is runs[0]:
                launch = max(launch, len(group))
            neck = min(w[side] for _, _, w in group)
            for _, _, w in group:
                w[side] = neck
        elif len(runs) > 1 and runs[1][2][side] < runs[0][2][side]:
            runs[0][2][side] = runs[1][2][side]
    if launch:
        neck = [min(w[side] for _, _, w in runs[:launch]) for side in (0, 1)]
        runs[:launch] = [(lo, runs[launch - 1][1], neck)]
    output, changes = [], []
    for side, t in enumerate((a, b)):
        line = lines[side]
        start = project(*line.coords[0])
        pieces = []
        for x, y, widths in runs:
            if widths != [a.width, b.width]:
                after = _errors(replace(a, width=widths[0]), replace(b, width=widths[1]), config, target)
                if not after or any(abs(z) >= abs(old) for z, old in zip(after, before)):
                    return None
                if not side:
                    changes.append(
                        {
                            "overlap_mil": y - x,
                            "widths_mil": widths,
                            "before_ohm": [target + z for z in before],
                            "after_ohm": [target + z for z in after],
                        }
                    )
            left, right = sorted((abs(x - start), abs(y - start)))
            pieces.append((left, right, widths[side]))
        pieces.sort()
        # Continue edge widths only within the checked overlap. The footprint
        # escapes outside that overlap keep their original cross section.
        if pieces[0][0] > 1e-6:
            pieces.insert(0, (0.0, pieces[0][0], t.width))
        if t.length_mil - pieces[-1][1] > 1e-6:
            pieces.append((pieces[-1][1], t.length_mil, t.width))
        merged = []
        for x, y, w in pieces:
            if merged and merged[-1][2] == w:
                merged[-1] = merged[-1][0], y, w
            else:
                merged.append((x, y, w))
        pts = [
            line.coords[0],
            *[tuple(round(v, 4) for v in line.interpolate(y).coords[0]) for x, y, w in merged[:-1]],
            line.coords[-1],
        ]
        for i, (_, _, w) in enumerate(merged):
            segment = _window(t, pts[i], pts[i + 1])
            if segment.length_mil <= 1e-6 or line.distance(Point(pts[i])) > 1e-6:
                return None
            output.append(replace(segment, line_id=t.line_id if not i else new_element_id(), width=w))
    return (output, changes) if changes else None


def _spread(rows, board, copper, config, trace, gap, cap, target, bases):
    """Open up the pitch with 45-degree ramps on the consistently shorter arm."""
    link = config.optimization.pair_routing["link"]
    bound = link.get("max_pitch_increase_mil", 0)
    if not bound:
        return rows, None
    lengths = [p["planar_mil"] for p in trace["paths"]]
    index = 0 if lengths[0][0] < lengths[0][1] else 1
    skew = min(p[1 - index] - p[index] for p in lengths)
    if skew <= 0:
        return rows, None
    movable = link["nets"][index]
    high = width_extremes(config)[-1]
    edge = config.runtime_options.get("min_edge_clearance_mil", 12)
    border = Polygon(board.board_outline).buffer(-edge)
    choices = []
    for a in rows:
        if a.net_name != movable or a.length_mil < 70:
            continue
        for b in rows:
            geom = parallel_geometry(a, b)
            if geom and geom[3] - geom[2] >= 70:
                choices.append((geom[2] - geom[3], a, b, geom))
    best = None

    def split(t, points, widths):
        return [
            replace(_window(t, x, y), line_id=t.line_id if not i else new_element_id(), width=w)
            for i, (x, y, w) in enumerate(zip(points, points[1:], widths))
        ]

    for _, a, b, (_, project, lo, hi, pitch) in sorted(choices, key=lambda item: item[0])[:4]:
        if a.start_x != a.end_x and a.start_y != a.end_y:
            continue
        normal = [(u - v) / pitch for u, v in zip(axis(a).coords[0], axis(b).coords[0])]
        nx, ny = (normal[0], 0.0) if a.start_x == a.end_x else (0.0, normal[1])

        def point(x, offset=0.0, a=a, nx=nx, ny=ny):
            u, v = axis(a).interpolate(x).coords[0]
            return round(u + offset * nx, 4), round(v + offset * ny, 4)

        initial = _errors(a, b, config, target)
        if not initial or min(initial) <= 0:
            continue
        for offset in sorted({bound, round(0.75 * bound, 4), round(0.5 * bound, 4)}, reverse=True):
            # The narrow shoulders keep the wide facing end caps away from
            # both ramps. No connector, pad, via or tap moves.
            if offset < 2 or offset * 2 * (math.sqrt(2) - 1) > skew:
                continue
            x, y = lo + 12 + offset, hi - 12 - offset
            shoulder = max(a.width, b.width, pitch + offset - gap - high)
            if y - x < 2 * shoulder + 24:
                continue
            u = _window(a, point(x, offset), point(y, offset))
            left, right = point(x + shoulder, -pitch), point(y - shoulder, -pitch)
            if project(*axis(b).coords[0]) > project(*axis(b).coords[-1]):
                left, right = right, left
            v = _window(b, left, right)
            available = 2 * (pitch + offset - gap - high - 0.15)

            def limit(t, mate):
                return _limit(
                    t,
                    mate,
                    copper,
                    border,
                    gap,
                    high,
                    min(cap - high, bases[t.net_name].width + link["max_width_step_mil"]),
                )

            w = min(limit(v, bases[movable]), math.floor(available * 50) / 100)
            z = min(limit(u, bases[b.net_name]), math.floor((available - w) * 100) / 100)
            if w < b.width or z < a.width:
                continue
            first = split(
                a,
                [
                    axis(a).coords[0],
                    point(x - offset),
                    point(x, offset),
                    point(y, offset),
                    point(y + offset),
                    axis(a).coords[-1],
                ],
                [a.width, a.width, z, a.width, a.width],
            )
            second = split(b, [axis(b).coords[0], left, right, axis(b).coords[-1]], [b.width, w, b.width])
            trial = [t for t in rows if t not in (a, b)] + first + second
            if any(
                _limit(
                    replace(t, width=0.0),
                    bases[b.net_name if t.net_name == movable else movable],
                    copper,
                    border,
                    gap,
                    high,
                    t.width + 0.001,
                )
                < t.width - 1e-6
                for t in first + second
            ):
                continue
            if any(
                axis(m).distance(axis(n)) - (m.width + n.width) / 2 < gap + high
                for m in trial
                for n in trial
                if m.net_name < n.net_name
            ):
                continue
            after = _errors(first[2], second[1], config, target)
            if not after or any(abs(e) >= abs(f) for e, f in zip(after, initial)):
                continue
            score = (max(map(abs, after)), -v.length_mil)
            if best is None or score < best[0]:
                best = (
                    score,
                    trial,
                    {
                        "net": movable,
                        "offset_mil": offset,
                        "overlap_mil": v.length_mil,
                        "width_mil": z,
                        "mate_width_mil": w,
                        "gap_mil": pitch + offset - (z + w) / 2,
                        "added_length_mil": offset * 2 * (math.sqrt(2) - 1),
                        "after_ohm": [target + e for e in after],
                    },
                )
    return best[1:] if best else (rows, None)


def _connector(board, copper, config, trace, gap, cap, target):
    ids = shared_lines(trace)
    tracks = [board.tracks[k] for k in ids]
    choices = []
    for a in tracks:
        for b in tracks:
            if a.net_name >= b.net_name or any(
                t.raw.get("groupId") or not _editable(t, config.lock) for t in (a, b)
            ):
                continue
            geom = parallel_geometry(a, b)
            if geom and geom[3] - geom[2] >= 24 and geom[-1] <= 2 * JLCPCB_STACKUPS[config.stackup_code].h_mil:
                choices.append((geom[2] - geom[3], a.line_id, b.line_id))
    for _, ka, kb in sorted(choices):
        a, b = board.tracks[ka], board.tracks[kb]
        result = _windows(a, b, copper, board, config, gap, cap, target)
        if result:
            rows, changes = result
            rows, spread = _spread(
                rows, board, copper, config, trace, gap, cap, target, {a.net_name: a, b.net_name: b}
            )
            if config.optimization.pair_routing["link"].get("matching", {}).get("spread_only"):
                if not spread:
                    continue
                # Keep original widths outside the one widened overlap. Merge
                # collinear runs so a width trial creates no artificial joints.
                compact = []
                for t in (a, b):
                    pts = [axis(t).coords[0]]
                    parts = [u for u in rows if u.net_name == t.net_name]
                    widths = []
                    while parts:
                        u = next(u for u in parts if axis(u).coords[0] == pts[-1])
                        parts.remove(u)
                        key = "width_mil" if t.net_name == spread["net"] else "mate_width_mil"
                        w = u.width if u.width == spread[key] else t.width
                        q = axis(u).coords[-1]
                        if (
                            widths
                            and widths[-1] == w
                            and Point(pts[-1]).distance(axis(_window(t, pts[-2], q))) < 1e-7
                        ):
                            pts.pop()
                            widths.pop()
                        pts.append(q)
                        widths.append(w)
                    compact.extend(
                        replace(_window(t, x, y), width=w, line_id=t.line_id if i == 0 else new_element_id())
                        for i, (x, y, w) in enumerate(zip(pts, pts[1:], widths))
                    )
                rows = compact
                # These width trials were discarded. The transition solver
                # independently records any local shoulder widening.
                changes = []
            return rows, {
                "original_lines": [ka, kb],
                "corners": [c.name for c in config.optimization.corners],
                "fixed_pitch_windows": changes,
                "spread": spread,
            }
    return [], {}


def complete_link(tx, original, config, route, cap, *, signals_only=False):
    """Append all link work under the caller's pair transaction, with independent readback."""
    policy = config.optimization.pair_routing
    if set(policy.get("nets", ())) != set(route["after_mil"]):
        return 0
    link = policy.get("link")
    ground = route["reference_preview"]["reference_net"]
    if not link and not policy.get("corridor", {}).get("bridge_via"):
        return 0
    gap = route["clearance_mil"]
    high = width_extremes(config)[-1]
    board = tx.project
    copper = CopperModel(board)
    edits = 0
    cp = tx.begin("series link and return bridge")
    try:
        if link and "link" not in route:
            if (
                ground != link["reference_net"]
                or config.lock.forbid_trace_widening
                or any(
                    p.net_name.upper() in {n.strip().upper() for n in config.lock.locked_nets}
                    or not p.connectivity_polygons
                    or tx.record_payload("POUR", k).get("locked")
                    for k, p in board.pours.items()
                )
            ):
                raise ValueError("Cannot modify link reference copper")
            before = trace_link(board, policy)
            adjusted = _balanced(board, copper, config, route, original, cap)
            rows, tuning = _connector(board, copper, config, before, gap, cap, route["target_ohm"])
            rows.extend(adjusted.values())
            if rows:
                cuts = [(t.net_name, t.layer_id, track_shape(replace(t, width=t.width + high))) for t in rows]
                pours = _trim_pours(board, cuts, gap + 0.25, copper)
                tx.append_records([line_record(t) for t in rows] + pours)
                if any(tx.project.tracks[t.line_id].width != t.width for t in rows):
                    raise ValueError("Invalid link width readback")
                edits += len(rows) + len(pours)
                route["trimmed_pours"] += len(pours)
            trace = trace_link(tx.project, policy)
            spread = tuning.get("spread")
            for a, b in zip(before["paths"], trace["paths"]):
                for net, x, y in zip(link["nets"], a["planar_mil"], b["planar_mil"]):
                    added = spread["added_length_mil"] if spread and net == spread["net"] else 0.0
                    if abs(y - x - added) > 1e-5 or b["skew_mil"] > a["skew_mil"] + 1e-6:
                        raise ValueError("Unexpected link length change or skew regression")
            if link.get("matching"):
                trace, tuning["matching"], added, trimmed = match_launch(
                    tx, original, config, trace, gap, route["target_ohm"], cap
                )
                route["trimmed_pours"] += trimmed
                edits += added
                if patch := tuning["matching"].get("ground_tie"):
                    route["ground_extensions"].append(patch)
                    if (
                        math.fsum(p.get("added_mm2", 0.0) for p in route["ground_extensions"])
                        > policy["corridor"]["max_area_mm2"]
                    ):
                        raise ValueError("Ground tie exceeds corridor area budget")
                    verify_extensions(tx.project, [patch])
            route["link"] = {
                "policy": policy,
                "tuning": tuning,
                "trace": trace,
                "rebalance_mil": {k: [board.tracks[k].width, t.width] for k, t in adjusted.items()},
            }
            route["widths_mil"].update({k: t.width for k, t in adjusted.items()})
            actual = _min_gap([t for t in tx.project.tracks.values() if t.net_name in route["after_mil"]])
            if actual - high < gap:
                raise ValueError("Rebalanced differential pair lost clearance")
            route.update(min_gap_mil=round(actual, 4), wide_gap_mil=round(actual - high, 4))
            route["after_ohm"] = next(
                i.measured_ohm
                for i in analyze_controlled_impedance(tx.project, stackup_code=config.stackup_code).items
                if i.net_name == route["pair"]
            )
        if signals_only:
            if (
                tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
                or not compare_topology(copper, CopperModel(tx.project)).preserved
            ):
                raise ValueError("Signal migration changed connectivity or locks")
            return edits
        bridge = bridge_opening(tx, original, config, route, gap)
        if bridge:
            patches, route["bridge"] = bridge
            route["ground_extensions"].extend(patches)
            edits += len(patches) + 1
        if link:
            spread = route["link"]["tuning"].get("spread")
            limits = policy["corridor"]
            remaining = limits["max_area_mm2"] - math.fsum(
                p.get("added_mm2", 0) for p in route["ground_extensions"]
            )
            if shift := relieve_parallel(tx, config, route, ground, gap, high, remaining):
                route.setdefault("additional_detours", []).append(shift)
                route["ground_extensions"].extend(shift["patches"])
                remaining -= math.fsum(p["added_mm2"] for p in shift["patches"])
                edits += shift["edits"]
            if remaining > 0 and not config.lock.forbid_layer_change:
                options = {
                    "nets": link["nets"],
                    "movable_nets": [],
                    "max_via_shift_mil": 0,
                    "corridor": dict(limits, stitch=False, bridge_via=False, max_area_mm2=remaining),
                }
                scoped = replace(config, optimization=replace(config.optimization, pair_routing=options))
                tracks = [t for t in tx.project.tracks.values() if t.net_name in link["nets"]]
                records, patches = build_corridors(
                    tx.project,
                    tracks,
                    scoped,
                    ground,
                    gap,
                    high,
                    continuous=True,
                    side_connections=bool(link.get("matching")),
                )
                if records:
                    tx.append_records(records)
                    route["ground_extensions"].extend(patches)
                    edits += len(records)
                remaining -= math.fsum(p["added_mm2"] for p in patches)
                if spread and all(_editable(t, config.lock) for t in tracks):
                    records, patches = cross_bridges(
                        tx.project, tracks, ground, spread, limits["width_mil"], gap, high, remaining,
                        pad_anchors=policy["return_path"]["pad_anchors"],
                    )
                    if records:
                        tx.append_records(records)
                        route["ground_extensions"].extend(patches)
                        edits += len(records)
        verify_extensions(tx.project, route["ground_extensions"])
        if (
            tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
            or not compare_topology(copper, CopperModel(tx.project)).preserved
        ):
            raise ValueError("Link or bridge changed connectivity or locks")
        return edits
    except Exception:
        tx.rollback(cp)
        raise
