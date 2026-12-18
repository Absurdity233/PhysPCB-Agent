"""Joint local displacement of crossing signal tracks and their ground ribbon."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import nearest_points

from physpcb.agent.dfm_repair import _editable
from physpcb.agent.pair_corridor import _candidates, _free_space
from physpcb.agent.pair_fanout import clear_path, line_record
from physpcb.agent.pair_ground import _terminal_limits, verify_extensions
from physpcb.agent.plane_repair import _fill, _trim_pours
from physpcb.agent.runtime import _new_findings
from physpcb.copper import CopperModel
from physpcb.models import MIL_TO_MM, TrackModel
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.impedance import analyze_controlled_impedance
from physpcb.physics.loop_return import analyze_loop_and_return, classify_signal_net
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.physics.pair_sections import axis, parallel_geometry
from physpcb.topology import compare_topology
from physpcb.tx_engine import new_element_id


@dataclass(frozen=True)
class Shift:
    track: TrackModel
    line: LineString
    offset: float
    blocked_by: frozenset

    @property
    def added(self):
        return self.line.length - self.track.length_mil


def compact_bends(board, tracks, trunk, layer, config, options):
    """Reserve copper for crossings by trimming only newly built, uncoupled bulges."""
    paired = {t.line_id for t in tracks if any(parallel_geometry(t, u) for u in tracks)}
    free = {t.line_id for t in tracks if t.layer_id == layer and t.width > trunk
            and t.line_id not in board.tracks and t.line_id not in paired}
    if not free:
        return tracks, []
    for fraction in (1., .875, .75, .625, .5, .375, .25, .125):
        trial = [replace(t, width=round(t.width-fraction*(t.width-trunk), 2))
                 if t.line_id in free else t for t in tracks]
        for corner in config.optimization.corners:
            view = replace(board, tracks={t.line_id: replace(t, width=t.width+corner.width_delta_mil)
                                          for t in trial})
            item = analyze_controlled_impedance(view, **options).items[0]
            if abs(item.measured_ohm/item.target_ohm-1)*100 > options["tolerance_pct"]:
                break
        else:
            return trial, [dict(line=t.line_id, before_mil=t.width, after_mil=u.width)
                           for t, u in zip(tracks, trial) if t.width != u.width]
    return tracks, []


def _shifts(copper, border, track, center, normal, gap, high, policy, neighbors):
    """Move only the crossing window. Both 45-degree ramps must clear the lands."""
    ends = _terminal_limits(copper, track, high)
    if not ends:
        return
    lead, ignore = ends
    line = axis(track)
    start, end = line.coords
    pos = line.project(center)
    limits = policy["joint"]
    half = max(track.width / 2, policy["corridor"]["width_mil"])
    depth = min(limits["max_offset_mil"], pos-lead-half, line.length-pos-lead-half,
                limits["max_added_length_mil"] / (2*(math.sqrt(2)-1)))
    radius = (track.width + high)/2
    if depth < 4:
        return

    def xy(s, d):
        p = line.interpolate(s)
        return round(p.x + normal[0]*d, 4), round(p.y + normal[1]*d, 4)

    # Allow temporary overlap only with a second editable track. A complete
    # plan must replace every such track and pass the final pairwise test.
    skip = ignore | {("TRACK", k) for k in neighbors}
    for offset in sorted({*range(4, int(depth)+1, 4), math.floor(depth)}, reverse=True):
        pts = [start, xy(pos-half-offset, 0), xy(pos-half, offset),
               xy(pos+half, offset), xy(pos+half+offset, 0), end]
        path = LineString(pts)
        if (path.length - line.length > limits["max_added_length_mil"] + 1e-7
                or not clear_path(copper, border, path, track.layer_id, radius,
                                  track.net_name, gap, high, skip)):
            continue
        blockers = frozenset(k for k, t in neighbors.items() if k != track.line_id and
                             path.distance(axis(t)) < _spacing(track, t, gap, high))
        yield Shift(track, path, offset, blockers)


def _spacing(a, b, gap, high):
    return (a.width+b.width)/2 + high + ipc2221_min_clearance_mil(a.net_name, b.net_name, gap)[0]


def _plans(board, copper, tracks, config, geom, border, gap, high):
    """Find a single crossing or a coupled push of two parallel neighbours."""
    policy = config.optimization.pair_routing
    permitted = policy["movable_nets"]
    movable = [t for t in board.tracks.values() if t.net_name in permitted
               and t.net_name != config.power_spec.net_name and classify_signal_net(t.net_name) == "slow"
               and not t.raw.get("groupId") and _editable(t, config.lock) and t.length_mil >= 32]
    plans = []
    for tr in tracks:
        line = axis(tr)
        lid = 3-tr.layer_id
        plane = geom.planes[lid]
        if plane.is_empty or (tr.start_x != tr.end_x and tr.start_y != tr.end_y):
            continue
        horizontal = tr.start_y == tr.end_y
        crossings = {}
        for t in movable:
            perpendicular = t.start_x == t.end_x if horizontal else t.start_y == t.end_y
            if t.layer_id != lid or not perpendicular:
                continue
            at = line.intersection(axis(t))
            if isinstance(at, Point) and not at.is_empty:
                crossings[t.line_id] = t, at
        if not crossings:
            continue
        anchor = line.intersection(plane)
        if anchor.is_empty:
            continue
        neighbors = {k: u for k, (u, _) in crossings.items()}
        for key, (t, at) in crossings.items():
            base = nearest_points(at, anchor)[1]
            reach = at.distance(base)
            if not 0 < reach <= 120:
                continue
            normal = ((at.x-base.x)/reach, (at.y-base.y)/reach)
            opts = _shifts(copper, border, t, at, normal, gap, high, policy, neighbors)
            for first in opts:
                if not first.blocked_by:
                    batch = [first]
                elif len(first.blocked_by) == 1 and policy["return_path"]["max_detours"] >= 2:
                    other, xy = crossings[next(iter(first.blocked_by))]
                    if other.net_name == t.net_name:
                        continue
                    second = [s for s in _shifts(copper, border, other, xy, normal, gap, high, policy, neighbors)
                              if not s.blocked_by - {key} and
                              s.line.distance(first.line) >= _spacing(other, t, gap, high)]
                    if not second:
                        continue
                    batch = [first, min(second, key=lambda s: s.added)]
                else:
                    continue
                # Avoid favouring a distant crossing behind a stationary track.
                window = LineString([base, (at.x+normal[0]*first.offset, at.y+normal[1]*first.offset)])
                moved = {s.track.line_id for s in batch}
                if any(k not in moved and window.covers(point) for k, (_, point) in crossings.items()):
                    continue
                plans.append((tr, batch))
    return sorted(plans, key=lambda plan: (-plan[1][0].offset, sum(s.added for s in plan[1]),
                                          plan[0].net_name, plan[1][0].track.line_id))


def _records(board, copper, shifts, gap, high):
    cuts, records = [], []
    for shift in shifts:
        t = shift.track
        cuts.append((t.net_name, t.layer_id, shift.line.buffer((t.width+high)/2)))
        points = list(shift.line.coords)
        for i, (a, b) in enumerate(zip(points, points[1:])):
            records.append(line_record(replace(t, line_id=new_element_id() if i else t.line_id,
                                               start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1])))
    return records + _trim_pours(board, cuts, gap+.25, copper)


def _bridge(copper, geom, signal, shift, border, width, budget, gap, high):
    lid = shift.track.layer_id
    line = axis(signal)
    plane = geom.planes[lid]
    area = line.buffer(125+width).intersection(border)
    free = _free_space(copper, lid, geom.ground, area, gap, high)
    best = None
    for shape in _candidates([line], [], plane, free, width/2, 120.):
        added = shape.difference(plane)
        area_mm2 = added.area * MIL_TO_MM**2
        if not 0 < area_mm2 <= budget or not added.intersects(axis(shift.track)):
            continue
        gain = added.intersection(line).length
        if best is None or gain > best[0]:
            best = gain, shape, area_mm2
    if not best:
        return None
    gain, shape, area_mm2 = best
    crossing = line.intersection(axis(shift.track))
    patch = dict(layer=lid, ground=geom.ground, width_mil=width, added_mm2=area_mm2,
                 crossing_mil=list(crossing.coords[0]), signal=signal.net_name,
                 polygon_mil=[list(p) for p in shape.exterior.coords], gain_mil=gain)
    return _fill(lid, geom.ground, shape), patch


def joint_window(tx, tracks, config, ground, gap, high, patches):
    """Evaluate each ground extension together with all moves, then replay the winner."""
    policy = config.optimization.pair_routing
    if (not policy.get("joint") or config.lock.forbid_layer_change or not ground
            or set(policy["nets"]) != {t.net_name for t in tracks}
            or any(not _editable(t, config.lock) for t in tracks)):
        return None
    locked = {n.strip().upper() for n in config.lock.locked_nets}
    board = tx.project
    if (ground.upper() in locked or any(p.net_name.upper() in locked or not p.connectivity_polygons
            or tx.record_payload("POUR", k).get("locked") for k, p in board.pours.items())):
        return None
    width = policy["corridor"]["width_mil"]
    budget = min(policy["corridor"]["max_area_mm2"],
                 config.optimization.design_limits.get("max_changed_copper_mm2", math.inf))
    budget -= math.fsum(p.get("added_mm2", 0) for p in patches)
    copper = CopperModel(board)
    geom = return_geometry(board, copper, ground, width)
    if geom is None or budget <= 0:
        return None
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.)-.5)
    plans = _plans(board, copper, tracks, config, geom, border, gap, high)
    if not plans:
        return None
    findings = analyze_loop_and_return(board, copper=copper).findings
    old = path_metrics(tracks, geom)["reachable"]
    cp = tx.begin("crossing neighbours and ground")
    best, trials = None, []
    for signal, shifts in plans[:policy["joint"]["max_plans"]]:
        info = dict(net=signal.net_name, offsets_mil={s.track.net_name: s.offset for s in shifts})
        trials.append(info)
        try:
            records = _records(board, copper, shifts, gap, high)
            tx.append_records(records)
            updated = copper.updated(tx.project)
            moved = return_geometry(tx.project, updated, ground, width)
            bridge = moved and _bridge(updated, moved, signal, shifts[0], border, width, budget, gap, high)
            if not bridge:
                info["rejected"] = "missing_ground_landing"
                continue
            fill, patch = bridge
            tx.append_records([fill])
            updated = copper.updated(tx.project)
            new = return_geometry(tx.project, updated, ground, width)
            if (not new or not compare_topology(copper, updated).preserved
                    or tx.verify_lock_integrity(cp)[:2] != (True, 0.)):
                info["rejected"] = "readback"
                continue
            verify_extensions(tx.project, [*patches, patch])
            after = path_metrics(tracks, new)["reachable"]
            gains = {n: after["reference_pct"][n]-pct for n, pct in old["reference_pct"].items()}
            if (min(gains.values()) < -1e-7 or gains[signal.net_name] <= 1e-6
                    or after["max_reference_gap_mil"] > old["max_reference_gap_mil"]+1e-7
                    or _new_findings(findings, analyze_loop_and_return(tx.project, copper=updated).findings)):
                info["rejected"] = "return_check"
                continue
            info["gain_pct_points"] = gains
            score = (round(after["max_reference_gap_mil"], 5), -round(after["min_reference_pct"], 5),
                     -round(math.fsum(gains.values()), 5), math.fsum(s.added for s in shifts))
            if best is None or score < best[0]:
                best = score, records, fill, patch, shifts, info
        except ValueError as exc:
            info["rejected"] = str(exc)
        finally:
            tx.rollback(cp)
    if not best:
        return dict(trials=trials, moves=[])
    _, records, fill, patch, shifts, info = best
    tx.append_records(records)
    tx.append_records([fill])
    if (tx.verify_lock_integrity(cp)[:2] != (True, 0.)
            or not compare_topology(copper, CopperModel(tx.project)).preserved):
        tx.rollback(cp)
        raise ValueError("Joint route replay failed")
    moves = [dict(net=s.track.net_name, layer=s.track.layer_id, line=s.track.line_id,
                  path_mil=list(s.line.coords), added_length_mil=s.added, offset_mil=s.offset,
                  patches=[patch] if not i else []) for i, s in enumerate(shifts)]
    return dict(moves=moves, trials=trials, edits=len(records)+1, gain_pct_points=info["gain_pct_points"])
