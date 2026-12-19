"""Two-orientation length matching at a shared connector launch on two-layer boards."""

from __future__ import annotations

import math
from dataclasses import replace
from itertools import islice, pairwise, product

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from physpcb.agent.dfm_repair import _editable, width_extremes
from physpcb.agent.pair_fanout import clear_path, line_record
from physpcb.agent.plane_repair import _fill, _trim_pours
from physpcb.agent.return_stitch import changed_vias
from physpcb.copper import CopperModel, pad_shape, track_shape
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_delay import link_delay, ps_per_mil
from physpcb.physics.pair_link import shared_lines, trace_link
from physpcb.physics.pair_sections import axis, parallel_geometry, reference_metrics
from physpcb.tx_engine import make_via_payload, new_element_id


def _movable(parts, config):
    return all(
        _editable(t, config.lock)
        and not t.raw.get("locked")
        and not t.raw.get("groupId")
        and not t.raw.get("partitionId")
        for t in parts
    )


def _pieces(t, pts, keys, *, bridge=False):
    for i, (a, b) in enumerate(pairwise(pts)):
        layer = 3 - t.layer_id if bridge and i == 2 else t.layer_id
        yield replace(
            t,
            line_id=next(keys, None) or new_element_id(),
            start_x=a[0],
            start_y=a[1],
            end_x=b[0],
            end_y=b[1],
            layer_id=layer,
            raw=dict(t.raw, layerId=layer),
        )


def _folds(span, depth, lead, short, long, width, radius):
    """Local axes point along the pin row and out of the footprint.

    Both routes end at (s, depth+s), followed by a diagonal back to the old
    launch on the opposite layer. The short arm then has total length
    depth + (sqrt(2)-1)*span + 2*s. Solve the return fold height separately.
    """
    q = math.sqrt(2) - 1
    s = (short - depth - q * span) / 2
    y = depth + s
    if not 0 < lead < depth or not 0 < s < span or y - lead - span + s < radius:
        return
    short_arm = [(span, 0.0), (span, lead), (s, lead + span - s), (s, y)]
    # Keep the approach to the old junction under copper after migration.
    u = (depth - lead) / 2
    if u >= width / 2 or s - u < radius + width:
        return
    for bend, extra in product((width, width + 1, width + 2), (0, 2, 4, 6, 8, 10)):
        reach = radius + bend + 2 + extra
        top = (long - s * math.sqrt(2) + y - s - 2 * reach + (1 - q) * (u + 3 * bend)) / 2
        if top - y < 2 * bend + width or s + reach < u + 2 * bend + width:
            continue
        long_arm = [
            (0, 0),
            (0, lead),
            (u, lead + u),
            (u, top - bend),
            (u + bend, top),
            (s + reach - bend, top),
            (s + reach, top - bend),
            (s + reach, y + bend),
            (s + reach - bend, y),
            (s, y),
        ]
        yield long_arm, short_arm, [(s, y), (0, depth)]


def _tail(board, leg, pin, pads):
    """Collect the exclusive escape up to the last via, preserving the feed."""
    branch = leg["destinations"][pin]
    if not branch["vias_mil"]:
        raise ValueError("No connector launch via")
    xy = tuple(branch["vias_mil"][-1])
    pad = pads[pin]
    tail = []
    for k in reversed(branch["lines"]):
        t = board.tracks[k]
        if t.layer_id != pad.layer_id:
            if tail and xy in axis(t).coords and xy in axis(tail[-1]).coords:
                pt = min(axis(tail[0]).coords, key=lambda p: math.dist(p, (pad.x, pad.y)))
                if pad_shape(pad).covers(Point(pt)):
                    return xy, pt, tail, t
            break
        tail.append(t)
    raise ValueError("Unsupported connector escape")


def _launch(board, copper, config, trace, gap, high, border, target, cap, *, offsets=None):
    from physpcb.agent.pair_link import _errors, _limit

    link = config.optimization.pair_routing["link"]
    opts = link["matching"]
    paths = sorted(trace["paths"], key=lambda path: -path["skew_mil"])
    i = int(paths[0]["planar_mil"][0] > paths[0]["planar_mil"][1])
    if any(p["planar_mil"][i] >= p["planar_mil"][1 - i] for p in paths):
        raise ValueError("Both orientations need the same shorter arm")
    leg = trace["legs"][i]
    net = leg["downstream_net"]
    pins = [p["pins"][i] for p in paths]
    pads = {f"{p.designator}.{p.num}": p for p in board.all_pads()}
    (xy, a, left, feed), (other, b, right, feed2) = [_tail(board, leg, p, pads) for p in pins]
    old = {t.line_id: t for t in left + right}
    layer = left[0].layer_id
    width = left[0].width
    via = next(v for v in board.vias.values() if v.net_name == net and (v.x, v.y) == xy)
    if (
        xy != other
        or feed != feed2
        or not _movable([*old.values(), feed, via], config)
        or any(t.width != width or t.layer_id != layer for t in old.values())
        or len(old) > 12
        or len(left) < 2
        or len(right) < 2
    ):
        raise ValueError("Matching requires a movable shared launch and uniform terminal escapes")
    span, depth = math.dist(a, b), math.dist(a, xy)
    if (
        min(span, depth) <= 0
        or a[0] != b[0]
        and a[1] != b[1]
        or abs(math.dist(b, xy) - math.hypot(span, depth)) > 1e-6
    ):
        raise ValueError("Expected aligned connector pads and orthogonal launch")
    ex, ey = [(x - a[k]) / span for k, x in enumerate(b)], [(x - a[k]) / depth for k, x in enumerate(xy)]

    def local(x, y):
        return tuple(round(a[k] + x * ex[k] + y * ey[k], 4) for k in (0, 1))

    lead = left[0].length_mil
    if (
        local(0, lead) not in axis(left[0]).coords
        or local(span, lead) not in axis(right[0]).coords
        or any(k in old for branch in trace["branches"] for k in branch["lines"])
    ):
        raise ValueError("Incompatible terminal leads")
    ignore = {("TRACK", k) for k in old} | {("VIA", via.via_id)}
    radius = via.via_diameter / 2
    additions = [p["skew_mil"] + (offsets or {}).get(tuple(p["pins"]), 0.0) for p in paths]
    goals = [math.fsum(t.length_mil for t in arm) + delta for arm, delta in zip((left, right), additions)]
    plane = (
        _ground_planes(copper, require_pad=True)[0].get(3 - layer, {}).get(link["reference_net"], Polygon())
    )
    plane = plane.buffer(-config.optimization.pair_routing["corridor"]["width_mil"] / 2)
    options = []
    for raw in _folds(span, depth, lead, goals[1], goals[0], width, radius):
        arms = [[local(*pt) for pt in points] for points in raw]
        pos = arms[2][0]
        if math.dist(pos, xy) > opts["max_via_shift_mil"]:
            continue
        lines = list(map(LineString, arms))
        if not all(line.is_simple for line in lines) or max(
            abs(lines[k].length + lines[2].length - goals[k]) for k in (0, 1)
        ) > min(opts["max_skew_mil"], 0.001 if offsets else math.inf):
            continue
        # Do not let the return fold contact the other arm or the annular
        # ring away from the intended junction, including at maximum etch.
        if (
            LineString(arms[0][:-1]).distance(lines[1]) < width + high
            or LineString(arms[1][:-1]).distance(lines[0]) < width + high
            or any(
                LineString(pts[:-1]).distance(Point(pos)) < radius + (width + high) / 2 for pts in arms[:2]
            )
        ):
            continue
        if not all(
            clear_path(copper, border, Point(pos), lid, radius, net, gap + 0.1, high, ignore)
            for lid in (1, 2)
        ):
            continue
        if not all(
            clear_path(
                copper,
                border,
                line,
                layer,
                (width + high) / 2,
                net,
                gap + 0.1,
                high,
                ignore | {("PAD", pads[pin].pad_id)},
            )
            for line, pin in zip(lines, pins)
        ):
            continue
        if not clear_path(
            copper,
            border,
            lines[2],
            3 - layer,
            (feed.width + high) / 2,
            net,
            gap + 0.1,
            high,
            ignore | {("TRACK", feed.line_id)},
        ):
            continue
        missing = lines[0].difference(plane)
        options.append(
            ((missing.length, -lines[0].distance(lines[1].interpolate(0.5, normalized=True))), arms)
        )
    if not options:
        raise ValueError("No legal matched launch within via shift and skew bounds")
    arms = min(options, key=lambda item: item[0])[1]
    keys = iter(old)
    rows = [t for pts in arms[:2] for t in _pieces(left[0], pts, keys)]
    rows.extend(_pieces(feed, arms[2], iter(())))
    pos = arms[2][0]
    moved = replace(via, x=pos[0], y=pos[1])
    report = {
        "net": net,
        "via": via.via_id,
        "from_mil": list(xy),
        "to_mil": list(pos),
        "distance_mil": math.dist(xy, pos),
        "alternatives": len(options),
        "pins": pins,
        "added_mil": additions,
    }
    # Check the long launch against every projected mate, not just the
    # nearest. Widen only on a strict improvement in every process corner.
    t = rows[2]
    mates = [
        u for u in board.tracks.values() if u.net_name == link["nets"][1 - i] and parallel_geometry(t, u)
    ]
    maximum = min(
        cap - high, width + link["max_width_step_mil"], 2 * (axis(t).distance(Point(pos)) - radius) - high
    )
    w = _limit(t, t, copper, border, gap, high, maximum)
    if mates and w > width and not opts.get("spread_only"):
        trial = replace(t, width=w)
        pairs = [(_errors(t, u, config, target), _errors(trial, u, config, target)) for u in mates]
        if all(
            before and after and all(abs(x) < abs(y) for x, y in zip(after, before))
            for before, after in pairs
        ):
            rows[2] = trial
            report["launch_width_mil"] = w
            report["sections"] = [
                {"before_ohm": [target + x for x in before], "after_ohm": [target + x for x in after]}
                for before, after in pairs
            ]
    return rows, list(keys), moved, report, i


def _via_interval(copper, line, ignore, net, gap, radius, high):
    """Project both layer keepouts onto the shifted trace and return safe runs."""
    from physpcb.physics.pair_sections import _runs

    obstacles = []
    for layer in (1, 2):
        for i in copper.query(layer, line.buffer(radius + high + max(100, gap))):
            o = copper.items[i]
            if (o.kind, o.element_id) in ignore or o.kind == "POUR":
                continue
            clearance = ipc2221_min_clearance_mil(net, o.net_name, gap)[0] + 0.25
            if o.kind == "VIA":
                clearance = max(clearance, 8)
            obstacles.append(
                o.shape.convex_hull.buffer(radius + clearance + (high / 2 if o.kind == "TRACK" else 0))
            )
    return sorted(_runs(line.difference(unary_union(obstacles))), key=lambda s: -s.length)


def _shoulders(a, b, u, v, point, pitch, y, hi, d, r, border, copper, config, gap, high, target, cap):
    """Continue the offset beyond the annulus while the extra width fits.

    Stagger the two exit ramps, then spend the recovered space on the
    opposite leg in the neck. Both arms still have two equal diagonals.
    """
    from physpcb.agent.pair_link import _errors, _limit

    if hi - y < 135 or v[1] == point(y + r, pitch + d):
        return
    # Keep both ramp shoulders outside the wide sections of their mate.
    end = (hi + y) / 2
    pts_a = [*u[:4], point(end - r, d), point(end - r + d, 0), u[-1]]
    pts_b = [
        *v[:3],
        point(y + 2 * r, pitch + d),
        point(end + r, pitch + d),
        point(end + r + d, pitch),
        point(end + 2 * r + d, pitch),
        point(hi - 3 * r, pitch),
        v[-1],
    ]
    first = list(_pieces(a, pts_a, iter([a.line_id]), bridge=True))
    second = list(_pieces(b, pts_b, iter([b.line_id])))
    limit = config.optimization.pair_routing["link"]["max_width_step_mil"]

    def width(t, mate, bound):
        return _limit(t, mate, copper, border, gap, high, min(t.width + limit, cap - high, bound))

    half = pitch - gap - high - 0.15
    first[3] = replace(first[3], width=width(first[3], b, half))
    second[3] = replace(second[3], width=width(second[3], a, half))
    second[6] = replace(second[6], width=width(second[6], a, 2 * half - a.width))
    if (
        first[3].width <= a.width
        or second[3].width <= b.width
        or second[6].width <= b.width
        or min(t.length_mil for t in first + second) < 1
        or not LineString(pts_b).is_simple
    ):
        return
    for t in first[3:5] + second[3:7]:
        ignore = {("TRACK", a.line_id), ("TRACK", b.line_id)}
        if not clear_path(
            copper, border, axis(t), t.layer_id, (t.width + high) / 2, t.net_name, gap, high, ignore
        ):
            return
    if any(
        axis(t).distance(axis(m)) < (t.width + m.width) / 2 + gap + high
        for t in first
        for m in second
        if t.layer_id == m.layer_id
    ):
        return
    if any(Point(pt).distance(axis(t)) < r + (t.width + high) / 2 + gap for pt in u[2:4] for t in second):
        return
    before = _errors(a, b, config, target)
    changes = []
    for t, m in ((first[3], second[3]), (first[5], second[6])):
        after = _errors(t, m, config, target)
        if not before or not after or any(abs(x) >= abs(z) for x, z in zip(after, before)):
            return
        changes.append(
            {
                "widths_mil": [t.width, m.width],
                "overlap_mil": parallel_geometry(t, m)[0].area / pitch,
                "before_ohm": [target + z for z in before],
                "after_ohm": [target + z for z in after],
            }
        )
    return first + second, changes


def _transition_options(board, copper, config, trace, via, gap, high, border, target, cap):
    """A short layer excursion adds two plated transitions. Give the other
    conductor the same two ramps and keep its launch away from both annuli."""
    tracks = [board.tracks[k] for k in sorted(shared_lines(trace))]
    r = via.via_diameter / 2
    span = math.ceil(2 * r + max(8, gap))
    options = []
    for a, b in product(tracks, repeat=2):
        geom = parallel_geometry(a, b)
        if a.net_name != via.net_name or not geom or not _movable([a, b], config):
            continue
        _, _, lo, hi, pitch = geom
        if (
            a.start_x != a.end_x
            and a.start_y != a.end_y
            or hi - lo < span + 50
            or pitch < r + gap + (b.width + high) / 2
        ):
            continue
        options.append((lo - hi, a, b, lo, hi, pitch))
    for _, a, b, lo, hi, pitch in sorted(options, key=lambda p: p[0])[:4]:
        line = axis(a)
        start = line.interpolate(lo)
        mate = axis(b).interpolate(axis(b).project(start))
        nx, ny = (mate.x - start.x) / pitch, (mate.y - start.y) / pitch

        def point(z, d, line=line, nx=nx, ny=ny):
            x, y = line.interpolate(z).coords[0]
            return round(x + nx * d, 4), round(y + ny * d, 4)

        ignore = {("TRACK", a.line_id), ("TRACK", b.line_id)}
        for d in (3.0, 2.5, 3.5, 2.0, 4.0, 5.0, 6.0):
            path = LineString([point(lo + 20, d), point(hi - 20, d)])
            for run in _via_interval(copper, path, ignore, a.net_name, gap, r, high)[:6]:
                if run.length < span:
                    continue
                mid = line.project(run.interpolate(0.5, normalized=True))
                x, y = mid - span / 2, mid + span / 2
                holes = [point(x, d), point(y, d)]

                def ramp(t, m, n, base, d=d, line=line, point=point):
                    pts = [point(m - d, base), point(m, base + d), point(n, base + d), point(n + d, base)]
                    if line.project(Point(axis(t).coords[0])) > line.project(Point(axis(t).coords[-1])):
                        pts.reverse()
                    return [axis(t).coords[0], *pts, axis(t).coords[-1]]

                u, v = ramp(a, x, y, 0), ramp(b, x - r, y + r, pitch)
                if any(
                    not clear_path(copper, border, Point(pt), lid, r, a.net_name, gap + 0.1, high, ignore)
                    for pt in holes
                    for lid in (1, 2)
                ):
                    continue
                if LineString(u).distance(LineString(v)) < (a.width + b.width) / 2 + gap + high or any(
                    Point(pt).distance(LineString(v)) < r + gap + (b.width + high) / 2 for pt in holes
                ):
                    continue
                checks = [
                    (LineString(u[2:4]), 3 - a.layer_id, a),
                    (LineString(u[1:3]), a.layer_id, a),
                    (LineString(u[3:5]), a.layer_id, a),
                    (LineString(v[1:-1]), b.layer_id, b),
                ]
                if not all(
                    clear_path(
                        copper, border, seg, lid, (t.width + high) / 2, t.net_name, gap + 0.1, high, ignore
                    )
                    for seg, lid, t in checks
                ):
                    continue
                tuned = _shoulders(
                    a, b, u, v, point, pitch, y, hi, d, r, border, copper, config, gap, high, target, cap
                )
                if tuned:
                    yield tuned[0], holes, tuned[1]
                    continue
                rows = list(_pieces(a, u, iter([a.line_id]), bridge=True)) + list(
                    _pieces(b, v, iter([b.line_id]))
                )
                yield rows, holes, []


def _transitions(*args):
    result = next(_transition_options(*args), None)
    if result is None:
        raise ValueError("No legal two-layer excursion for equal transition counts")
    return result


def _timed_launch(args, launch, transitions):
    """Fit each orientation, then compare the new transitions on eroded copper."""
    from physpcb.agent.pair_link import _corners

    board, copper, config, _, gap, high, _, target, _ = args
    policy = config.optimization.pair_routing
    opts = policy["link"]["matching"]
    timing = opts["delay"]
    ground = policy["link"]["reference_net"]
    radius = policy["corridor"]["width_mil"] / 2
    planes = _ground_planes(copper, require_pad=True)[0]
    corners = list(_corners(config))
    i = launch[-1]
    width = launch[0][0].width
    trials = []
    best = None

    for extra, holes, sections in islice(transitions, timing["max_trials"]):
        # Equal ramps add the same geometric length, but shoulders of
        # different widths can change the electrical compensation required.
        offsets = {}
        current = launch
        for iteration in range(4):
            rows, unused, via, _report, _ = current
            tracks = {k: t for k, t in board.tracks.items() if k not in unused}
            tracks.update({t.line_id: t for t in rows + extra})
            vias = {**board.vias, via.via_id: via}
            for x, y in holes:
                key = new_element_id()
                vias[key] = replace(via, via_id=key, x=x, y=y)
            view = replace(board, tracks=tracks, vias=vias)
            trace = trace_link(view, policy)
            if max(path["skew_mil"] for path in trace["paths"]) > opts["max_skew_mil"]:
                break
            estimates = [
                link_delay(view, trace, stack, target, timing, width_delta=corner.width_delta_mil)
                for corner, stack in corners
            ]
            worst = max(e["max_skew_ps"] for e in estimates)
            if not iteration:
                baseline = worst
            # Project the via keepouts and the two-layer crossing before
            # ranking. Never count the signal copper itself as a reference.
            cuts = [Point(pt).buffer(via.via_diameter / 2) for pt in [(via.x, via.y), *holes]]
            cores = {}
            for lid in (1, 2):
                shapes = [
                    track_shape(replace(t, width=t.width + high)) for t in rows + extra if t.layer_id == lid
                ]
                removed = unary_union(cuts + shapes).buffer(gap + 0.25)
                plane = planes.get(lid, {}).get(ground, Polygon())
                cores[lid] = {ground: plane.difference(removed).buffer(-radius)}
            shared = shared_lines(trace)
            ref = reference_metrics([tracks[k] for k in sorted(shared)], cores, ground)
            info = {
                "vias_mil": [list(pt) for pt in holes],
                "max_skew_ps": worst,
                "geometric_match_ps": baseline,
                "shared_gap_mil": ref["max_reference_gap_mil"],
                "min_reference_pct": ref["min_reference_pct"],
                "correction": iteration,
            }
            trials.append(info)
            score = (
                max(0.0, worst - timing["max_skew_ps"]),
                not sections and bool(holes),
                round(info["shared_gap_mil"], 4),
                -round(info["min_reference_pct"], 4),
                worst,
            )
            if best is None or score < best[0]:
                best = score, current, (extra, holes, sections), info
            # Midpoint of the extrema minimizes the worst residual for a
            # common slope. Re-tracing accounts for the actual rounded bends.
            changes = {}
            for idx, path in enumerate(trace["paths"]):
                pins = tuple(path["pins"])
                deltas = [
                    (e["paths"][idx]["total_ps"][1 - i] - e["paths"][idx]["total_ps"][i])
                    / ps_per_mil(width + corner.width_delta_mil, stack)
                    for e, (corner, stack) in zip(estimates, corners)
                ]
                limit = max(0.0, opts["max_skew_mil"] - 0.001)
                new = offsets.get(pins, 0.0) + (min(deltas) + max(deltas)) / 2
                changes[pins] = max(-limit, min(limit, new))
            if all(abs(v - offsets.get(k, 0.0)) < 0.001 for k, v in changes.items()):
                break
            try:
                current = _launch(*args, offsets=changes)
            except ValueError:
                break
            offsets = changes
    if best is None:
        raise ValueError("No legal transition and delay plan")
    _, solution, transition, chosen = best
    solution[3]["delay_search"] = {"trials": trials, "selected": chosen}
    return solution, transition


def _ground_tie(board, copper, pins, ground, width, gap, high, border):
    """Join the outer edge of a ground land to the annulus of a named ground hole."""
    pads = []
    for pin in pins:
        match = [p for p in board.all_pads() if f"{p.designator}.{p.num}" == pin and p.net_name == ground]
        if len(match) != 1:
            raise ValueError("Invalid ground tie land")
        pads.append(match[0])
    pad, hole = pads
    if pad.hole_diameter or not hole.hole_diameter or pad.layer_id not in (1, 2):
        raise ValueError("Expected a surface land and a plated ground pad")
    shape = pad_shape(pad)
    ring = next(
        o.shape
        for o in copper.items
        if o.kind == "PAD" and o.layer_id == pad.layer_id and o.element_id == hole.pad_id
    )
    sx = 1 if hole.x > pad.x else -1
    sy = 1 if pad.y > hole.y else -1
    x = shape.bounds[2 if sx > 0 else 0] - sx * width / 5
    y = shape.bounds[3 if sy > 0 else 1] - sy * width
    end = ring.bounds[3 if sy > 0 else 1] - sy * width / 3
    pts = [(x, y), (hole.x - sx * abs(y - end), y), (hole.x, end)]
    ignore = {("PAD", p.pad_id) for p in pads}
    if (
        not shape.contains(Point(pts[0]))
        or not ring.contains(Point(pts[-1]))
        or (pts[1][0] - x) * sx < width
        or LineString(pts).length > 100
        or not clear_path(
            copper, border, LineString(pts), pad.layer_id, (width + high) / 2, ground, gap, high, ignore
        )
    ):
        raise ValueError("No legal ground tie to annular copper")
    # Keep copper on the original thermal spoke even if the editor discards
    # its clipped dynamic island during repour. Both ends have real landings.
    poly = LineString(pts).buffer(width / 2, quad_segs=12)
    poly = Polygon([(round(x, 4), round(y, 4)) for x, y in poly.exterior.coords])
    if not poly.is_valid or any(poly.intersection(s).area < width**2 / 4 for s in (shape, ring)):
        raise ValueError("Insufficient ground tie contact")
    patch = {
        "layer": pad.layer_id,
        "ground": ground,
        "width_mil": width - 1,
        "added_mm2": poly.area * 0.0254**2,
        "polygon_mil": [list(pt) for pt in poly.exterior.coords],
        "tie_pins": {p.pad_id: pin for p, pin in zip(pads, pins)},
    }
    return _fill(pad.layer_id, ground, poly), patch


def match_launch(tx, original, config, trace, gap, target, cap):
    board = tx.project
    policy = config.optimization.pair_routing
    opts = policy["link"]["matching"]
    copper = CopperModel(board)
    high = width_extremes(config)[-1]
    limit = config.optimization.design_limits.get("max_via_changes", math.inf)
    if config.lock.forbid_layer_change or copper.unverified or changed_vias(original, board) + 2 > limit:
        raise ValueError("Link via migration blocked by locks, geometry or drill budget")
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12))
    args = board, copper, config, trace, gap, high, border, target, cap
    launch = _launch(*args)
    via, i = launch[2], launch[-1]
    selected = ([], [], [])
    timing = opts.get("delay")
    transitions = [selected]
    if opts["equal_via_count"] and not all(a == b for a, b in (p["via_counts"] for p in trace["paths"])):
        if changed_vias(original, board) + 4 > limit or any(
            p["via_counts"][1 - i] - p["via_counts"][i] != 2 for p in trace["paths"]
        ):
            raise ValueError("Cannot equalize link transitions within drill budget")
        transition_args = board, copper, config, trace, via, gap, high, border, target, cap
        if timing:
            transitions = _transition_options(*transition_args)
        else:
            selected = _transitions(*transition_args)
    if timing:
        launch, selected = _timed_launch(args, launch, transitions)
    rows, unused, via, report, _ = launch
    records = [("VIA", via.via_id, dict(via.raw, centerX=via.x, centerY=via.y))]
    records.extend(("LINE", k, None) for k in unused)
    extra, holes, sections = selected
    if holes:
        report["transition_sections"] = sections
        rows.extend(extra)
        for x, y in holes:
            records.append(
                (
                    "VIA",
                    new_element_id(),
                    make_via_payload(
                        net_name=via.net_name,
                        center_x=x,
                        center_y=y,
                        via_diameter=via.via_diameter,
                        hole_diameter=via.hole_diameter,
                        rule_name=via.rule_name,
                    ),
                )
            )
        if pins := opts.get("ground_tie"):
            tie, patch = _ground_tie(
                board,
                copper,
                pins,
                policy["link"]["reference_net"],
                policy["corridor"]["width_mil"] + 1,
                gap,
                high,
                border,
            )
            records.append(tie)
            report["ground_tie"] = patch
    report["added_vias_mil"] = [list(pt) for pt in holes]
    cuts = [(t.net_name, t.layer_id, track_shape(replace(t, width=t.width + high))) for t in rows]
    cuts.extend(
        (via.net_name, None, Point(pt).buffer(via.via_diameter / 2)) for pt in [(via.x, via.y), *holes]
    )
    pours = _trim_pours(board, cuts, gap + 0.25, copper)
    tx.append_records(records + [line_record(t) for t in rows] + pours)
    after = trace_link(tx.project, policy)
    if (
        any(
            p["skew_mil"] > opts["max_skew_mil"] or opts["equal_via_count"] and len(set(p["via_counts"])) > 1
            for p in after["paths"]
        )
        or after["branches"] != trace["branches"]
        or any(
            t.line_id not in tx.project.tracks or axis(t) != axis(tx.project.tracks[t.line_id]) for t in rows
        )
    ):
        raise ValueError("Matched link failed path readback")
    report["before"] = trace["paths"]
    return after, report, len(records) + len(rows) + len(pours), len(pours)
