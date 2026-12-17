"""Bounded differential routing between fixed vias on two-layer boards."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
import json
import math

from shapely.geometry import LineString, Polygon

from physpcb.agent.dfm_repair import _editable, copper_clearance, width_extremes
from physpcb.agent.plane_repair import _trim_pours
from physpcb.agent.signal_repair import _axis, _widths
from physpcb.copper import CopperModel, track_shape
from physpcb.models import TrackModel
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS, analyze_controlled_impedance, diff_microstrip_zdiff_ohm, solve_target_width_mil,
)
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
        if item.mode != "DIFF" or item.error_pct <= config.thresholds.get("impedance_tolerance_pct", 10.0):
            continue
        tracks = [board.tracks[k] for k in item.track_ids]
        nets = sorted({t.net_name for t in tracks})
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


def _search(board, copper, config, pair, options, gap, cap):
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
    ids = [new_element_id() for _ in range(9)]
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
    best, tested = None, 0
    for width, short, long in _shapes(a, b, pitch, cap, gap, high):
        tested += 1
        # Project the start of the inner diagonal onto the other centreline.
        along = sum((x-y)*(f+n) for x, y, f, n in zip(short[-2], b.start, b.forward, b.normal)) / 2
        if along <= 0:
            continue
        partner = b.point(along, along)
        overlap = min(math.dist(*short[-2:]), math.dist(long[0], long[1]) - math.dist(b.start, partner))
        if overlap < trunk / 2:
            continue
        long.insert(1, partner)
        s = list(_split(a.diagonal, short, [width] * 5 + [trunk], ids[:5]))
        t = list(_split(b.diagonal, long, [width, trunk, neck, neck, neck], ids[5:]))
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
        score = (-round(overlap, 3), max(errors), sum(lengths.values()), -s[3].length_mil)
        if best is None or score < best[0]:
            best = score, tracks, actual, overlap
    if best:
        return best[1], dict(tested=tested, min_gap_mil=round(best[2], 4),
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
    winner = _search(board, copper, config, selection, options, gap, cap)
    if not winner:
        raise ValueError("No matched differential route within clearance and impedance limits")
    tracks, details = winner
    item = selection[0]
    before = _lengths([board.tracks[k] for k in item.track_ids])
    high = width_extremes(config)[-1]
    records, cuts = [], []
    for tr in tracks:
        if tr == board.tracks.get(tr.line_id):
            continue
        raw = dict(tr.raw, startX=tr.start_x, startY=tr.start_y, endX=tr.end_x, endY=tr.end_y, width=tr.width)
        records.append(("LINE", tr.line_id, raw))
        cuts.append((tr.net_name, tr.layer_id, track_shape(replace(tr, width=tr.width + high))))
    pours = _trim_pours(board, cuts, gap + 0.25, copper)
    cp = tx.begin("matched differential pair")
    try:
        tx.append_records(records + pours)
        actual = next(i for i in analyze_controlled_impedance(tx.project, **options).items if i.net_name == pair)
        lengths = _lengths([tx.project.tracks[k] for k in actual.track_ids])
        if (tx.verify_lock_integrity(cp)[:2] != (True, 0.0)
                or not compare_topology(copper, CopperModel(tx.project)).preserved
                or abs(actual.error_pct) > options["tolerance_pct"]
                or max(lengths.values()) - min(lengths.values()) > 0.001):
            raise ValueError("Pair readback failed lock, topology, length or impedance check")
        return dict(**details, pair=pair, layer=layer, clearance_mil=gap, edits=len(records) + len(pours),
                    trimmed_pours=len(pours), before_mil=before, after_mil=lengths,
                    widths_mil={t.line_id: t.width for t in tracks},
                    before_ohm=item.measured_ohm, after_ohm=actual.measured_ohm, target_ohm=item.target_ohm)
    except Exception:
        tx.rollback(cp)
        raise
