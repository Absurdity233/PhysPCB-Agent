"""Bounded differential routing with optional via escape changes on two-layer boards."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
import json
import math

from shapely.geometry import LineString, Point, Polygon

from physpcb.agent.dfm_repair import _editable, copper_clearance, width_extremes
from physpcb.agent.pair_chain import terminal_trials, trace_chain, verify_chain
from physpcb.agent.pair_corridor import build_corridors, connect_pads
from physpcb.agent.pair_fanout import fanouts, line_record, refine_sections
from physpcb.agent.pair_ground import clear_reference, extend_reference, verify_extensions
from physpcb.agent.pair_joint import compact_bends, joint_window
from physpcb.agent.pair_relief import relieve
from physpcb.agent.plane_repair import _trim_pours
from physpcb.agent.signal_repair import _axis, _widths
from physpcb.copper import CopperModel, track_shape
from physpcb.models import TrackModel
from physpcb.physics.dfm_geom import MIN_TRACE_WIDTH_MIL, ipc2221_min_clearance_mil
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS, analyze_controlled_impedance, diff_microstrip_zdiff_ohm, solve_target_width_mil,
)
from physpcb.physics.loop_return import _ground_planes
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import parallel_section, reference_metrics, sections
from physpcb.topology import compare_topology
from physpcb.tx_engine import new_element_id


@dataclass(frozen=True)
class _Arm:
    diagonal: TrackModel
    lead: TrackModel
    start: tuple
    elbow: tuple
    end: tuple
    forward: tuple
    normal: tuple
    run: float
    length: float

    def point(self, x, y):
        return tuple(round(a + x * b + y * c, 4) for a, b, c in zip(self.start, self.forward, self.normal))


def _arm(board, tracks, layer):
    # Orient the two records by their common endpoint, independent of log order.
    legs = [t for t in tracks if t.layer_id == layer]
    if len(legs) != 2:
        return None
    diagonal, lead = sorted(legs, key=lambda t: t.start_x == t.end_x or t.start_y == t.end_y)
    a, b = (set(_axis(t).coords) for t in (diagonal, lead))
    if len(a & b) != 1 or len(a) != 2 or len(b) != 2:
        return None
    start, elbow, end = (next(iter(s)) for s in (a - b, a & b, b - a))
    vias = [v for v in board.vias.values() if v.net_name == diagonal.net_name]
    if any(v.via_type.upper() != "NORMAL" or v.raw.get("unusedInnerLayers") for v in vias):
        return None
    pins = [(v.x, v.y) for v in vias]
    if len(pins) != 2 or set(pins) != {start, end}:
        return None
    # A sum of all LINE lengths is a path length only on an unbranched chain.
    graph = defaultdict(list)
    for tr in tracks:
        u, v = [(tr.layer_id, *xy) for xy in _axis(tr).coords]
        graph[u].append(v)
        graph[v].append(u)
    for pin in pins:
        u, v = (1, *pin), (2, *pin)
        if len(graph[u]) != 1 or len(graph[v]) != 1:
            return None
        graph[u].append(v)
        graph[v].append(u)
    ends = [u for u, ns in graph.items() if len(ns) == 1]
    if len(ends) != 2 or any(len(ns) > 2 for ns in graph.values()):
        return None
    seen, pending = set(), [ends[0]]
    while pending:
        node = pending.pop()
        seen.add(node)
        pending.extend(x for x in graph[node] if x not in seen)
    if len(seen) != len(graph):
        return None
    dx, dy = end[0] - elbow[0], end[1] - elbow[1]
    if dx and dy:
        return None
    forward = (dx / lead.length_mil, dy / lead.length_mil)
    delta = (elbow[0] - start[0], elbow[1] - start[1])
    run = sum(x * y for x, y in zip(delta, forward))
    if run <= 0 or abs(abs(delta[0]) - abs(delta[1])) > 1e-6:
        return None
    normal = tuple(d / run - x for d, x in zip(delta, forward))
    return _Arm(diagonal, lead, start, elbow, end, forward, normal, run, sum(t.length_mil for t in tracks))


def _pairs(board, report, config):
    stack = JLCPCB_STACKUPS.get(config.stackup_code)
    if (not stack or stack.layers != 2 or config.lock.forbid_trace_widening or len(board.board_outline) < 3
            or any(t.layer_id not in (1, 2) for t in board.tracks.values())
            or any(p.layer_id not in (1, 2) for p in board.pours.values())):
        return
    for item in report.items:
        if item.mode != "DIFF":
            continue
        tracks = [board.tracks[k] for k in item.track_ids]
        nets = sorted({t.net_name for t in tracks})
        constrained = any(sorted(r["nets"]) == nets for r in config.optimization.pair_constraints)
        requested = sorted(config.optimization.pair_routing.get("nets", [])) == nets
        if not constrained and not requested and item.error_pct <= config.thresholds.get("impedance_tolerance_pct", 10.0):
            continue
        if len(nets) != 2 or not all(_editable(t, config.lock) for t in tracks):
            continue
        for layer in (1, 2):
            arms = [_arm(board, [t for t in tracks if t.net_name == net], layer) for net in nets]
            if not all(arms):
                continue
            a, b = sorted(arms, key=lambda arm: arm.length)
            if a.forward != b.forward or math.dist(a.normal, b.normal) > 1e-6:
                continue
            # The short arm must face open space on the outside of the bend.
            offset = [x - y for x, y in zip(b.start, a.start)]
            pitch = sum(d * (f - n) for d, f, n in zip(offset, a.forward, a.normal)) / math.sqrt(2)
            if pitch > 0 and b.length - a.length > max(a.diagonal.width, b.diagonal.width):
                yield item, a, b, pitch


def pair_plans(board, report, config):
    return [("pair_route", dict(pair=i.net_name, layer=a.diagonal.layer_id))
            for i, a, _, _ in _pairs(board, report, config)]


def _limits(tx, config):
    gap, cap = copper_clearance(tx, config), math.inf
    for (tag, key), rec in tx._log.records.items():
        if tag != "RULE" or not rec.inner or rec.inner.get("ruleState") != "DEFAULT":
            continue
        try:
            rule = json.loads(key)
        except ValueError:
            continue
        if not isinstance(rule, list) or rule[:2] not in (["RULE", "TRACK"], ["RULE", "DIFFER_ENTAIL"]):
            continue
        ctx = rec.inner["ruleContext"]
        for name in ("track", "stroWidth", "spacing"):
            section = ctx.get(name, {})
            if section.get("isOpen"):
                for row in section["content"]:
                    value = row["spacMin" if name == "spacing" else "stroMax"]
                    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                        raise ValueError("Invalid native differential rule")
                    if name == "spacing":
                        gap = max(gap, value)
                    else:
                        cap = min(cap, value)
    return gap, cap


def _shapes(a, b, pitch, cap, gap, high):
    """Enumerate matched doglegs in a local frame. All distances are in mil.

    Replacing one diagonal unit by two orthogonal legs adds 2-sqrt(2).
    The outside detour adds two times its depth plus this correction for
    the straight leg. Solve for that leg using the full two-net skew.
    """
    k = 2 - math.sqrt(2)
    limit = math.floor(min(cap, pitch - gap - high - 0.1))
    for width in range(limit, max(int(max(a.diagonal.width, b.diagonal.width)), limit - 12), -2):
        # Leave a real gap inside the U even at maximum etch width.
        join = math.floor(a.run - width - high - gap - 1)
        if join < width / 3:
            continue
        for frac in (1/3, 0.4, 0.5, 0.6):
            neck = round(frac * width)
            if neck >= b.run:
                continue
            shift = neck / 2
            extra = b.length - a.length + k * shift
            depth = round((extra - k * width / 3) / 2)
            straight = (extra - 2 * depth) / k
            for fraction in (0.3, 0.4, 0.5):
                bevel = round(width * fraction)
                back = depth - bevel
                turn = a.run - join - bevel - straight
                if min(turn * math.sqrt(2), back, straight) < width / 4:
                    continue
                short = [a.start, a.point(-back, 0), a.point(-depth, bevel),
                         a.point(-depth, bevel + straight), a.point(-depth + turn, a.run - join),
                         a.point(a.run - join, a.run - join), a.elbow]
                long = [b.start, b.point(b.run - neck, b.run - neck),
                        b.point(b.run - neck, b.run - shift), b.point(b.run - shift, b.run), b.elbow]
                yield width, short, long


def _split(track, path, widths, ids):
    for key, (x, y), (u, v), width in zip([track.line_id, *ids], path[:-1], path[1:], widths, strict=True):
        yield replace(track, line_id=key, start_x=x, start_y=y, end_x=u, end_y=v, width=width)


def _clear(copper, border, arm, path, segments, high, gap, edge):
    axis = LineString(path)
    if not axis.is_simple or not border.covers(axis):
        return False
    ignore = {arm.diagonal.line_id, arm.lead.line_id}
    for tr in segments:
        line = _axis(tr)
        radius = (tr.width + high) / 2
        if line.distance(border.boundary) < radius + edge:
            return False
        for idx in copper.query(tr.layer_id, line.buffer(radius + high + max(gap, 100.0))):
            obs = copper.items[idx]
            if obs.kind == "POUR" or (obs.kind == "TRACK" and obs.element_id in ignore):
                continue
            if obs.net_name == tr.net_name:
                if obs.kind == "VIA":
                    continue
                if line.distance(obs.shape) <= radius:
                    return False
            else:
                margin = ipc2221_min_clearance_mil(tr.net_name, obs.net_name, gap)[0]
                if line.distance(obs.shape) < radius + margin + (high / 2 if obs.kind == "TRACK" else 0):
                    return False
    return True


def _min_gap(tracks):
    return min(_axis(x).distance(_axis(y)) - (x.width + y.width) / 2
               for i, x in enumerate(tracks) for y in tracks[i + 1:]
               if x.net_name != y.net_name and x.layer_id == y.layer_id)


def _lengths(tracks):
    return {n: sum(t.length_mil for t in tracks if t.net_name == n)
            for n in sorted({t.net_name for t in tracks})}


def _corridors(a, b, pitch, cap, gap, high, stack, target, trunk, neck, ids):
    """Vary the horizontal coupling pitch before joining the original diagonal.

    In the short arm's frame the other diagonal has x-y = sqrt(2)*pitch.
    The long arm starts with a vertical leg and a bevel. Solve the U depth
    on the other arm to compensate both bevels without moving the vias.
    """
    delta = [x - y for x, y in zip(b.start, a.start)]
    bx = sum(x * y for x, y in zip(delta, a.forward))
    by = sum(x * y for x, y in zip(delta, a.normal))
    if bx <= 0 or by >= 0:
        return
    k = 2 - math.sqrt(2)
    turn = round(trunk * .28)
    bevel = round(trunk * .18)
    if min(turn, bevel) <= 0:
        return
    for scale in (1.2, 1.35, 1.45, 1.5, 1.55):
        spacing = round(scale * pitch)
        horizontal = solve_target_width_mil(target, stack, mode="DIFF", fixed_pitch_mil=spacing,
                                             min_gap_mil=gap + high, w_max=cap)
        if horizontal < trunk:
            continue
        for ratio in (.6, .7, .8):
            entry = round(trunk * ratio)
            # Never close the space between the two horizontal legs of the U.
            base = math.ceil((entry + horizontal) / 2 + gap + high + .25)
            for q in (base, base + turn / 2, base + turn):
                rise = q - spacing - by
                straight = q - 2 * turn
                if (min(straight, rise - bevel, q - bx - bevel) < trunk / 8
                        or a.run - q < trunk / 2):
                    continue
                for fraction in (.4, .48, .56):
                    n = round(fraction * trunk)
                    shift = n / 2
                    if b.run - n <= rise or n < neck / 2:
                        continue
                    extra = b.length - a.length + k * (shift + rise - bevel)
                    depth = (extra - k * straight) / 2
                    if depth - turn < trunk / 2:
                        continue
                    short = [a.start, a.point(-depth + turn, 0), a.point(-depth, turn),
                             a.point(-depth, q-turn), a.point(-depth + turn, q), a.point(q, q), a.elbow]
                    long = [b.start, a.point(bx, q-spacing-bevel), a.point(bx+bevel, q-spacing),
                            b.point(rise, rise), b.point(b.run-n, b.run-n), b.point(b.run-n, b.run-shift),
                            b.point(b.run-shift, b.run), b.elbow]
                    # The vertical leg has fixed x, the intervening bevel is 45 degrees.
                    t = list(_split(b.diagonal, long, [entry, entry, horizontal, trunk, neck, neck, neck], ids[5:]))
                    for bend in sorted({min(cap, round(trunk * factor)) for factor in (1.2, 1.5)}):
                        s = list(_split(a.diagonal, short, [entry, bend, bend, bend, horizontal, trunk], ids[:5]))
                        yield short, long, s, t


def _layouts(a, b, pitch, cap, gap, high, stack, item, trunk, neck, ids, has_plane):
    for width, short, long in _shapes(a, b, pitch, cap, gap, high):
        along = sum((x-y)*(f+n) for x, y, f, n in zip(short[-2], b.start, b.forward, b.normal)) / 2
        if along <= 0:
            continue
        if math.dist(long[0], long[1]) - math.sqrt(2) * along < trunk / 2:
            continue
        long.insert(1, b.point(along, along))
        s = list(_split(a.diagonal, short, [width] * 5 + [trunk], ids[:5]))
        t = list(_split(b.diagonal, long, [width, trunk, neck, neck, neck], ids[5:9]))
        yield short, long, s, t
    if has_plane:
        yield from _corridors(a, b, pitch, cap, gap, high, stack, item.target_ohm, trunk, neck, ids)


def _section_corners(config, tracks, planes, ground, target, tolerance):
    """Recompute each overlap at actual width and copper thickness for every corner."""
    stack = JLCPCB_STACKUPS[config.stackup_code]
    cases = []
    for corner in config.optimization.corners:
        shifted = [replace(t, width=t.width+corner.width_delta_mil) for t in tracks]
        layer = replace(stack, outer_copper_oz=stack.outer_copper_oz*corner.copper_scale)
        checks = sections(shifted, planes, ground, layer, target, tolerance)
        outside = [p for p in checks if not p["within_target"]]
        penalty = math.fsum(max(p["error_pct"] - tolerance, 0) * p["overlap_mil"]
                            for p in outside if p["error_pct"] is not None)
        cases.append(dict(name=corner.name, outside=len(outside), count=len(checks),
                          unknown=sum(p["error_pct"] is None for p in checks),
                          supported_mil=math.fsum(p["supported_mil"] for p in checks if p["within_target"]),
                          excess_pct_mil=penalty))
    return cases


def _quality(tracks, planes, ground, stack, target, offsets, tolerance, *, count=False):
    """Prefer long, supported in-budget sections. Never reward unmodelled overlaps."""
    metrics = reference_metrics(tracks, planes, ground)
    parts = sections(tracks, planes, ground, stack, target, tolerance, field=False)
    supported = excess = unknown = 0.
    for part in parts:
        if part["estimated_ohm"] is None:
            unknown += part["overlap_mil"]
            continue
        worst = max(abs(diff_microstrip_zdiff_ohm(
            part["width_mil"] + d, part["gap_mil"] - d, stack.h_mil, stack.er, stack.t_mil
        ) - target) * 100 / target for d in offsets)
        if worst <= tolerance:
            supported += part["supported_mil"]
        else:
            excess += (worst - tolerance) * part["overlap_mil"]
    return dict(supported_mil=round(supported, 4), excess_pct_mil=round(excess, 4),
                unmodelled_mil=round(unknown, 4), **metrics, **(dict(section_count=len(parts)) if count else {}))


def _search(board, copper, config, pair, options, gap, cap, trial):
    item, a, b, pitch = pair
    offsets = width_extremes(config)
    high = offsets[-1]
    border = Polygon(board.board_outline)
    if not border.is_valid:
        return None
    edge = config.runtime_options.get("min_edge_clearance_mil", 12.0)
    widths = _widths(board, copper, config, [item], True, gap)
    fixed = [replace(board.tracks[k], width=min(cap, widths.get(k, board.tracks[k].width)))
             for k in item.track_ids if k not in (a.diagonal.line_id, b.diagonal.line_id)]
    if any(board.tracks[k].width > cap for k in item.track_ids):
        return None
    ids = [new_element_id() for _ in range(11)]
    neck = min(cap, widths.get(b.diagonal.line_id, b.diagonal.width))
    stack = JLCPCB_STACKUPS[config.stackup_code]
    trunk = solve_target_width_mil(item.target_ohm, stack, mode="DIFF", fixed_pitch_mil=pitch,
                                   min_gap_mil=gap + high, w_max=cap)
    if trunk < max(a.diagonal.width, b.diagonal.width):
        return None
    # The adjacent parallel portion has its own width and gap. A whole-net
    # estimate alone could hide a substantial impedance step at this bend.
    local = [diff_microstrip_zdiff_ohm(trunk + delta, pitch - trunk - delta,
                                      stack.h_mil, stack.er, stack.t_mil) for delta in offsets]
    if any(abs(z / item.target_ohm - 1) * 100 > options["tolerance_pct"] for z in local):
        return None
    planes = _ground_planes(copper, require_pad=True)[0]
    nets = {a.diagonal.net_name, b.diagonal.net_name}
    rule = next((r for r in config.optimization.pair_constraints if set(r["nets"]) == nets), {})
    reference = reference_metrics([board.tracks[k] for k in item.track_ids], planes, rule.get("reference_net"))
    ground = reference["reference_net"]
    plane = planes.get(3 - a.diagonal.layer_id, {}).get(ground)
    tolerance = rule.get("max_section_error_pct", options["tolerance_pct"])
    best, tested = None, 0
    policy = config.optimization.pair_routing
    finalists = {}
    refine_bends = policy.get("return_path") and set(policy["nets"]) == nets
    layouts = _layouts(a, b, pitch, cap, gap, high, stack, item, trunk, neck, ids, plane is not None)
    for short, long, s, t in layouts:
        tested += 1
        trial["layouts"] = tested
        if (min(tr.width for tr in s + t) + offsets[0] < MIN_TRACE_WIDTH_MIL
                or max(tr.width for tr in s + t) + high > cap):
            continue
        section = parallel_section(s[-1], t[-4], stack)
        if not section or section["overlap_mil"] < trunk / 2:
            continue
        overlap = section["overlap_mil"]
        if not (_clear(copper, border, a, short, s, high, gap, edge)
                and _clear(copper, border, b, long, t, high, gap, edge)):
            continue
        tracks = fixed + s + t
        actual = _min_gap(tracks)
        if actual - high < gap:
            continue
        lengths = _lengths(tracks)
        if max(lengths.values()) - min(lengths.values()) > 0.001:
            continue
        # Test the original solver on just this pair. After writing we run
        # it on the entire board again, including all other nets and corners.
        errors = []
        for delta in offsets:
            view = replace(board, tracks={tr.line_id: replace(tr, width=tr.width + delta) for tr in tracks})
            check = analyze_controlled_impedance(view, **options).items[0]
            errors.append(abs(check.error_pct))
        if max(errors) > options["tolerance_pct"]:
            continue
        quality = _quality(tracks, planes, ground, stack, item.target_ohm, offsets, tolerance, count=refine_bends)
        violates = bool(rule and (quality["unmodelled_mil"] or quality["excess_pct_mil"]
                                  or quality["min_reference_pct"] < rule["min_reference_pct"]
                                  or quality["max_reference_gap_mil"] > rule["max_reference_gap_mil"]))
        score = (violates, -quality["supported_mil"], quality["excess_pct_mil"], quality["unmodelled_mil"],
                 round(quality["max_reference_gap_mil"], 4), -round(quality["min_reference_pct"], 4),
                 -round(overlap, 3), max(errors), sum(lengths.values()), -s[3].length_mil)
        entry = score, tracks, actual, overlap, quality
        if best is None or score < best[0]:
            best = entry
        if refine_bends:
            bend = round(t[-2].length_mil, 4)
            group = bend, quality["section_count"]
            if group not in finalists or score < finalists[group][0]:
                finalists[group] = entry
    extra = {}
    if finalists:
        # Keep alternate exit bevels through asymmetric field refinement.
        # Their clearance to neighbouring holes can dominate the optimal width.
        trials, ranking = [], []
        limit = policy["return_path"].get("max_bevel_trials", 4)
        for (bend, _), entry in sorted(finalists.items(), key=lambda kv: kv[1][0]):
            if len(trials) >= limit:
                break
            # Keep contenders that retain most of the original supported length.
            # Different overlap counts can have the same terminal geometry.
            if entry[0][0] != best[0][0] or entry[4]["supported_mil"] < .7 * best[4]["supported_mil"]:
                continue
            refined, changes = refine_sections(board, config, entry[1], item, gap, cap, options)
            actual = _min_gap(refined)
            if actual - high < gap:
                continue
            cases = _section_corners(config, refined, planes, ground, item.target_ohm, tolerance)
            worst = max(c["outside"] for c in cases)
            penalty = max(c["excess_pct_mil"] for c in cases)
            score = (max(c["unknown"] for c in cases), worst, round(penalty, 3), entry[0])
            trials.append(dict(bevel_mil=bend, worst_outside=worst, worst_excess_pct_mil=penalty,
                               section_count=entry[4]["section_count"], supported_mil=entry[4]["supported_mil"]))
            ranking.append((score, (entry[0], refined, actual, entry[3], entry[4]), changes, bend))
        if not ranking:
            return None
        _, best, changes, bend = min(ranking, key=lambda result: result[0])
        extra.update(section_refinements=changes, bevel_mil=bend)
        trial["bevel_trials"] = trials
    if best:
        return best[1], dict(**extra, tested=tested, reference_preview=best[4], min_gap_mil=round(best[2], 4),
                             wide_gap_mil=round(best[2] - high, 4), pitch_mil=round(pitch, 4),
                             parallel_mil=round(best[3], 4), trunk_width_mil=trunk,
                             trunk_estimates=[dict(width_delta_mil=d, estimated_ohm=z)
                                              for d, z in zip(offsets, local)])


def route_pair(tx, config, *, pair, layer):
    """Apply both arms, fanout widths and dynamic plane relief in one transaction."""
    board = tx.project
    options = dict(stackup_code=config.stackup_code,
                   tolerance_pct=config.thresholds.get("impedance_tolerance_pct", 10.0))
    report = analyze_controlled_impedance(board, **options)
    selection = next((x for x in _pairs(board, report, config)
                      if x[0].net_name == pair and x[1].diagonal.layer_id == layer), None)
    if not selection:
        raise ValueError("No eligible unlocked via-to-via differential pair")
    locked = {n.strip().upper() for n in config.lock.locked_nets}
    if any(not pour.connectivity_polygons or pour.net_name.strip().upper() in locked
           or tx.record_payload("POUR", uid).get("locked") for uid, pour in board.pours.items()):
        raise ValueError("Pair routing requires verified, editable planes")
    copper = CopperModel(board)
    gap, cap = _limits(tx, config)
    variants = [(move, via, lines, [], []) for move, via, lines in fanouts(board, copper, config, selection, gap)]
    policy = config.optimization.pair_routing
    nets = {board.tracks[k].net_name for k in selection[0].track_ids}
    whole = policy.get("full_chain", False) and set(policy["nets"]) == nets
    if whole:
        chains = trace_chain(board, nets, layer)
        if any(board.tracks[k].raw.get("groupId") for k in selection[0].track_ids):
            raise ValueError("Full chain includes grouped copper")
        rule = next((r for r in config.optimization.pair_constraints if set(r["nets"]) == nets), {})
        planes = _ground_planes(copper, require_pad=True)[0]
        ground = reference_metrics([board.tracks[k] for k in selection[0].track_ids],
                                   planes, rule.get("reference_net"))["reference_net"]
        variants.extend((None, None, lines, removed, pads) for lines, removed, pads
                        in terminal_trials(board, copper, config, chains, gap, ground))
    cp = tx.begin("matched differential pair")
    try:
        best, attempts, finalists = None, [], []
        for move, via, lines, removed, pads in [(None, None, [], [], []), *variants]:
            trial = dict(move=move, layouts=0)
            if whole:
                trial.update(rerouted_terminals=pads, removed_lines=removed)
            attempts.append(trial)
            try:
                result, records = _route_trial(tx, config, selection, options, gap, cap, copper, trial, via, lines, cp)
                if whole:
                    result["chain"] = trace_chain(tx.project, nets, layer)
                    result["rerouted_terminals"] = pads
                    if any(result["chain"][n]["terminals"] != chains[n]["terminals"] for n in nets):
                        raise ValueError("Full chain changed terminal connections")
                if not variants:
                    return _finish_reference(tx, config, result, gap)
                score, summary = _score_trial(tx.project, config, result, options)
                trial.update(summary)
                if whole and policy.get("joint"):
                    finalists.append((score, result, records, trial))
                if best is None or score < best[0]:
                    best = score, result, records
            except ValueError as exc:
                if not variants:
                    raise
                trial["rejected"] = str(exc)
            tx.rollback(cp)
        if not best:
            raise ValueError("No matched differential route within clearance and impedance limits")
        if finalists:
            # The best bare pair can be a poor choice once the two neighbour
            # ramps and their ground landing have to coexist. Compare actual
            # readbacks before committing to a particular pad escape.
            best = None
            for _, candidate, records, trial in sorted(finalists, key=lambda f: f[0])[:3]:
                try:
                    for batch in records:
                        tx.append_records(batch)
                    complete = _finish_reference(tx, config, deepcopy(candidate), gap)
                    score, summary = _score_trial(tx.project, config, complete, options, joint=True)
                    trial["joint"] = dict(reachable=summary["reachable"], trials=complete.get("joint_trials", []))
                    trial["joint"]["section_corners"] = summary["section_corners"]
                    if best is None or score < best[0]:
                        best = score, candidate, records
                except ValueError as exc:
                    trial["rejected"] = str(exc)
                finally:
                    tx.rollback(cp)
            if not best:
                raise ValueError("No complete pair and reference route passed readback")
        _, result, batches = best
        for batch in batches:
            tx.append_records(batch)
        if tx.verify_lock_integrity(cp)[:2] != (True, 0.) or not compare_topology(copper, CopperModel(tx.project)).preserved:
            raise ValueError("Selected fanout failed replay")
        verify_extensions(tx.project, result["ground_extensions"])
        verify_chain(tx.project, result)
        result.update(fanout_trials=attempts, tested=sum(a["layouts"] for a in attempts))
        return _finish_reference(tx, config, result, gap)
    except Exception:
        tx.rollback(cp)
        raise


def _finish_reference(tx, config, result, gap):
    if set(config.optimization.pair_routing.get("nets", [])) != set(result["after_mil"]):
        return result
    tracks = [t for t in tx.project.tracks.values() if t.net_name in result["after_mil"]]
    ground = result["reference_preview"]["reference_net"]
    high = width_extremes(config)[-1]
    before = CopperModel(tx.project)
    cp = tx.begin("check escape reference")
    # Recompute open sites after the trunk patches. Cover the escape layer
    # as well, prioritizing the leg with less existing reference.
    for layer in (1, 2):
        planes = _ground_planes(CopperModel(tx.project), require_pad=True)[0]
        coverage = reference_metrics(tracks, planes, ground)["reference_pct"]
        ordered = sorted(tracks, key=lambda t: (coverage[t.net_name], -t.length_mil))
        fills, patches = extend_reference(tx.project, ordered, config, ground, layer, gap, high)
        if fills:
            tx.append_records(fills)
            result["ground_extensions"].extend(patches)
            result["edits"] += len(fills)
    policy = config.optimization.pair_routing.get("return_path", {})
    joint = config.optimization.pair_routing.get("joint")
    excluded = set()
    while not joint and len(excluded) < policy.get("max_detours", 1):
        change = clear_reference(tx, tracks, config, ground, gap, high, excluded=excluded)
        if not change:
            break
        if not excluded:
            result["reference_detour"] = change
        else:
            result.setdefault("additional_detours", []).append(change)
        excluded.add(change["net"])
        result["edits"] += change["edits"]
        result["ground_extensions"].extend(change["patches"])
    ribbons, patches = build_corridors(tx.project, tracks, config, ground, gap, high,
                                       used_vias=2 if result.get("via_move") else 0)
    if ribbons:
        tx.append_records(ribbons)
        result["ground_extensions"].extend(patches)
        result["edits"] += len(ribbons)
    bridges = connect_pads(tx, tracks, config, ground, gap, high, result["ground_extensions"])
    result["ground_extensions"].extend(bridges)
    result["edits"] += len(bridges)
    if joint:
        change = joint_window(tx, tracks, config, ground, gap, high, result["ground_extensions"])
        if change:
            result["joint_trials"] = change["trials"]
            if moves := change["moves"]:
                result.update(reference_detour=moves[0], additional_detours=moves[1:],
                              joint_gain_pct_points=change["gain_pct_points"])
                result["ground_extensions"].extend(moves[0]["patches"])
                result["edits"] += change["edits"]
        side = relieve(tx, config, result, tracks, ground, gap, high, _limits(tx, config)[1])
        if side:
            if result.get("reference_detour"):
                result.setdefault("additional_detours", []).append(side)
            else:
                result["reference_detour"] = side
            result["edits"] += side["edits"]
            result["widths_mil"][side["line"]] = side["after_width_mil"]
            actual = _min_gap([tx.project.tracks[t.line_id] for t in tracks])
            if actual-high < gap:
                raise ValueError("Insufficient pair clearance after neighbour relief")
            result.update(min_gap_mil=round(actual, 4), wide_gap_mil=round(actual-high, 4),
                          after_ohm=side["after_ohm"])
    verify_extensions(tx.project, result["ground_extensions"])
    if tx.verify_lock_integrity(cp)[:2] != (True, 0.) or not compare_topology(before, CopperModel(tx.project)).preserved:
        raise ValueError("Failed reference corridor readback")
    return result


def _score_trial(board, config, result, options, *, joint=False):
    tracks = [t for t in board.tracks.values() if t.net_name in result["after_mil"]]
    copper = CopperModel(board)
    planes = _ground_planes(copper, require_pad=True)[0]
    ground = result["reference_preview"]["reference_net"]
    metrics = reference_metrics(tracks, planes, ground)
    rule = next((r for r in config.optimization.pair_constraints if set(r["nets"]) == set(result["after_mil"])), {})
    tolerance = rule.get("max_section_error_pct", options["tolerance_pct"])
    parts = sections(tracks, planes, ground, JLCPCB_STACKUPS[config.stackup_code], result["target_ohm"], tolerance)
    unknown = sum(p["overlap_mil"] for p in parts if p["estimated_ohm"] is None)
    supported = sum(p["supported_mil"] for p in parts if p["within_target"])
    excess = sum(max(p["error_pct"] - tolerance, 0) * p["overlap_mil"]
                 for p in parts if p["error_pct"] is not None)
    worst = max([metrics["max_reference_gap_mil"], *(p["max_strip_gap_mil"] for p in parts)])
    failed = bool(rule and (unknown or excess or worst > rule["max_reference_gap_mil"]
                            or metrics["min_reference_pct"] < rule["min_reference_pct"]))
    policy = config.optimization.pair_routing
    if policy.get("return_path") and set(policy["nets"]) == set(result["after_mil"]):
        geom = return_geometry(board, copper, ground, policy["corridor"]["width_mil"])
        if geom is None:
            raise ValueError("Cannot verify the differential return path")
        path = path_metrics(tracks, geom)["reachable"]
        cases = _section_corners(config, tracks, planes, ground, result["target_ohm"], tolerance)
        worst_excess = max(c["excess_pct_mil"] for c in cases)
        worst_count = max(c["outside"] for c in cases)
        support = min(c["supported_mil"] for c in cases)
        coverage = (round(max(worst, path["max_reference_gap_mil"]), 3), -round(path["min_reference_pct"], 3))
        penalty = round(worst_excess, 3)
        priorities = (*coverage, penalty) if joint else (penalty, *coverage)
        score = (failed or bool(rule and worst_count), max(c["unknown"] for c in cases),
                 support <= 0, worst_count, *priorities, -round(support, 3), bool(result.get("via_move")))
        return score, dict(supported_mil=support, excess_pct_mil=worst_excess, section_corners=cases,
                           reachable=path, unmodelled_mil=unknown, **metrics)
    score = (failed, unknown, -round(supported, 3), round(worst, 3), round(excess, 2),
             -round(metrics["min_reference_pct"], 3), bool(result.get("via_move")))
    return score, dict(supported_mil=supported, excess_pct_mil=excess,
                       unmodelled_mil=unknown, **metrics)


def _route_trial(tx, config, original, options, gap, cap, baseline, trial, via, lines, cp):
    board = tx.project
    move = trial["move"]
    item, arm = original[:2]
    pair, layer = item.net_name, arm.diagonal.layer_id
    selection, copper = original, baseline
    before = _lengths([board.tracks[k] for k in item.track_ids])
    removed = trial.get("removed_lines", [])
    if lines:
        # Search an in-memory overlay. Commit the final tracks, via and revised
        # plane snapshots in the same batch, never consume a stale preview.
        revised = {k: t for k, t in board.tracks.items() if k not in removed}
        revised.update({t.line_id: t for t in lines})
        board = replace(board, vias={**board.vias, via.via_id: via} if move else board.vias, tracks=revised)
        report = analyze_controlled_impedance(board, **options)
        selection = next((x for x in _pairs(board, report, config)
                          if x[0].net_name == pair and x[1].diagonal.layer_id == layer), None)
        if not selection:
            raise ValueError("Escape changed the pair topology")
        copper = CopperModel(board)
    winner = _search(board, copper, config, selection, options, gap, cap, trial)
    if not winner:
        raise ValueError("No matched differential route within clearance and impedance limits")
    tracks, details = winner
    high = width_extremes(config)[-1]
    if set(config.optimization.pair_routing.get("nets", [])) == set(before):
        if "section_refinements" not in details:
            tracks, details["section_refinements"] = refine_sections(board, config, tracks, item, gap, cap, options)
        if config.optimization.pair_routing.get("joint"):
            tracks, details["compact_bends"] = compact_bends(
                board, tracks, details["trunk_width_mil"], layer, config, options)
        actual_gap = _min_gap(tracks)
        if actual_gap - high < gap:
            raise ValueError("Insufficient clearance after section tuning")
        details.update(min_gap_mil=round(actual_gap, 4), wide_gap_mil=round(actual_gap - high, 4))
    records, cuts = [("LINE", key, None) for key in removed], []
    if move:
        records.append(("VIA", via.via_id, dict(via.raw, centerX=via.x, centerY=via.y)))
        cuts.append((via.net_name, None, Point(via.x, via.y).buffer(via.via_diameter / 2)))
        details["via_move"] = move
    for tr in tracks:
        if tr == tx.project.tracks.get(tr.line_id):
            continue
        records.append(line_record(tr))
        cuts.append((tr.net_name, tr.layer_id, track_shape(replace(tr, width=tr.width + high))))
    pours = _trim_pours(board, cuts, gap + 0.25, copper)
    tx.append_records(records + pours)
    trunks = [t for t in tracks if t.width == details["trunk_width_mil"]]
    ground = details["reference_preview"]["reference_net"]
    fills, patches = extend_reference(tx.project, trunks, config, ground, layer, gap, high)
    if fills:
        tx.append_records(fills)
        verify_extensions(tx.project, patches)
    details["ground_extensions"] = patches
    actual = next(i for i in analyze_controlled_impedance(tx.project, **options).items if i.net_name == pair)
    lengths = _lengths([tx.project.tracks[k] for k in actual.track_ids])
    if (tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
            or not compare_topology(baseline, CopperModel(tx.project)).preserved
            or abs(actual.error_pct) > options["tolerance_pct"]
            or max(lengths.values()) - min(lengths.values()) > 0.001):
        raise ValueError("Pair readback failed lock, topology, length or impedance check")
    batches = [records + pours, fills]
    return dict(**details, pair=pair, layer=layer, clearance_mil=gap, edits=sum(map(len, batches)),
                trimmed_pours=len(pours), before_mil=before, after_mil=lengths,
                widths_mil={t.line_id: t.width for t in tracks},
                before_ohm=item.measured_ohm, after_ohm=actual.measured_ohm, target_ohm=item.target_ohm), batches


def tune_pair_sections(tx, config):
    """Retune existing, fixed-pitch overlaps even when the whole-net mean passes."""
    board = tx.project
    stack = JLCPCB_STACKUPS[config.stackup_code]
    copper = CopperModel(board)
    if (stack.layers != 2 or copper.unverified or config.lock.forbid_trace_widening
            or any(lid not in (1, 2) for lid in copper.layers) or len(board.board_outline) < 3):
        raise ValueError("Need an editable two-layer pair with verified copper")
    gap, cap = _limits(tx, config)
    offsets = width_extremes(config)
    low, high = offsets[0], offsets[-1]
    report = analyze_controlled_impedance(board, stackup_code=stack.code)
    requests, desired, items = [], {}, []
    for rule in config.optimization.pair_constraints:
        nets = set(rule["nets"])
        item = next((i for i in report.items if i.mode == "DIFF"
                     and {board.tracks[k].net_name for k in i.track_ids} == nets), None)
        if not item:
            continue
        tracks = [board.tracks[k] for k in item.track_ids]
        parts = sections(tracks, {}, None, stack, item.target_ohm, rule["max_section_error_pct"], field=False)
        for part in parts:
            keys = part["lines"]
            if not all(_editable(board.tracks[k], config.lock) for k in keys):
                continue
            pitch = part["gap_mil"] + (part["width_mil"] + part["mate_width_mil"]) / 2
            width = solve_target_width_mil(item.target_ohm, stack, mode="DIFF", fixed_pitch_mil=pitch,
                                           min_gap_mil=gap + high + .1, w_max=cap)
            if (width + low < MIN_TRACE_WIDTH_MIL or width + high > cap
                    or pitch - width - high < gap):
                continue
            # A single native line can face more than one mate. Conflicting
            # requests must not silently overwrite an earlier section.
            if any(k in desired and desired[k] != width for k in keys):
                raise ValueError("Different pitches require splitting a shared pair segment")
            desired.update(dict.fromkeys(keys, width))
            requests.append(replace(item, track_ids=keys, recommended_width_mil=width))
        if any(k in desired for k in item.track_ids):
            items.append(item)
    locked = {n.strip().upper() for n in config.lock.locked_nets}
    trim = all(p.connectivity_polygons and p.net_name.strip().upper() not in locked
               and not tx.record_payload("POUR", uid).get("locked") for uid, p in board.pours.items())
    allowed = _widths(board, copper, config, requests, trim, gap)
    changes = {k: w for k, w in desired.items() if w != board.tracks[k].width}
    if any(w > max(allowed.get(k, 0.), board.tracks[k].width) for k, w in changes.items()):
        raise ValueError("No complete section tuning within the available clearance")
    records, cuts = [], []
    for key, width in changes.items():
        t = board.tracks[key]
        records.append(("LINE", key, dict(t.raw, width=width)))
        if width > t.width:
            cuts.append((t.net_name, t.layer_id, track_shape(replace(t, width=width + high))))
    pours = _trim_pours(board, cuts, gap + .25, copper) if trim and cuts else []
    cp = tx.begin("fixed pitch differential tuning")
    try:
        if records:
            tx.append_records(records + pours)
        patches, detour = [], None
        if trim:
            for rule in config.optimization.pair_constraints:
                tracks = [t for t in tx.project.tracks.values() if t.net_name in rule["nets"]]
                if len({t.net_name for t in tracks}) != 2 or not all(_editable(t, config.lock) for t in tracks):
                    continue
                for layer in (1, 2):
                    fills, added = extend_reference(tx.project, tracks, config, rule["reference_net"], layer, gap, high)
                    if fills:
                        tx.append_records(fills)
                        patches.extend(added)
                if not detour:
                    detour = clear_reference(tx, tracks, config, rule["reference_net"], gap, high)
                    if detour:
                        patches.extend(detour["patches"])
                ribbons, added = build_corridors(tx.project, tracks, config, rule["reference_net"], gap, high)
                if ribbons:
                    tx.append_records(ribbons)
                    patches.extend(added)
                patches.extend(connect_pads(tx, tracks, config, rule["reference_net"], gap, high, patches))
        if not records and not patches:
            raise ValueError("No eligible pair sections or grounded extensions")
        verify_extensions(tx.project, patches)
        after = {i.net_name: i for i in analyze_controlled_impedance(tx.project, stackup_code=stack.code).items}
        if (tx.verify_lock_integrity(cp)[:2] != (True, 0.)
                or not compare_topology(copper, CopperModel(tx.project)).preserved
                or any(tx.project.tracks[k].width != w for k, w in changes.items())
                or any(_min_gap([tx.project.tracks[k] for k in i.track_ids]) < gap + high for i in items)):
            raise ValueError("Section tuning failed readback")
        extra = detour["edits"] - len(detour["patches"]) if detour else 0
        extra += sum("stitch" in p for p in patches)
        return dict(edits=len(records) + len(pours) + len(patches) + extra, widths_mil=changes,
                    reference_detour=detour,
                    ground_extensions=patches, trimmed_pours=len(pours),
                    results=[dict(net=i.net_name, target_ohm=i.target_ohm, before_ohm=i.measured_ohm,
                                  after_ohm=after[i.net_name].measured_ohm) for i in items])
    except Exception:
        tx.rollback(cp)
        raise
