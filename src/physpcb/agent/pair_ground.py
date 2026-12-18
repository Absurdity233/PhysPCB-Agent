"""Small, solid extensions of an existing ground plane under a routed pair."""

from __future__ import annotations

from dataclasses import replace
import math

from shapely.geometry import LineString, Point, Polygon, box

from physpcb.agent.dfm_repair import _editable
from physpcb.agent.pair_fanout import clear_path, line_record
from physpcb.agent.plane_repair import _fill, _trim_pours
from physpcb.copper import CopperModel
from physpcb.physics.dfm_geom import ipc2221_min_clearance_mil
from physpcb.physics.loop_return import _ground_planes, classify_signal_net
from physpcb.physics.pair_return import return_geometry
from physpcb.physics.pair_sections import _runs, axis, reference_metrics
from physpcb.topology import compare_topology
from physpcb.tx_engine import new_element_id


def _sites(line, plane, obstacles, border, side=24):
    """Try squares around the missing projection. Require a broad existing contact."""
    seen = set()
    for i in range(min(512, math.ceil(line.length / 2)) + 1):
        point = line.interpolate(2 * i)
        if plane.distance(point) > side:
            continue
        x, y = round(point.x), round(point.y)
        for dx in (-side + 2, -side // 2, -2):
            for dy in (-side + 2, -side // 2, -2):
                u, v = x + dx, y + dy
                if (u, v) in seen:
                    continue
                seen.add((u, v))
                shape = box(u, v, u + side, v + side)
                if not border.covers(shape) or any(shape.distance(g) < d for g, d in obstacles):
                    continue
                if shape.intersection(plane).buffer(-3).is_empty:
                    continue
                # Suppress token edge contacts and rank on the actual new projection.
                gain = line.intersection(shape).length
                if gain >= 6:
                    yield gain, shape


def extend_reference(board, tracks, config, ground, layer, gap, high, *, blocker=None):
    """Only extend the opposite main ground, never count detached or stale islands."""
    if (not ground or config.lock.forbid_layer_change
            or ground.upper() in {s.strip().upper() for s in config.lock.locked_nets}):
        return [], []
    ref = 3 - layer
    copper = CopperModel(board)
    planes = _ground_planes(copper, require_pad=True)[0]
    plane = planes.get(ref, {}).get(ground)
    if copper.unverified or plane is None:
        return [], []
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.0))
    records, patches = [], []
    for tr in tracks:
        if tr.layer_id != layer:
            continue
        line = axis(tr)
        missing = line.difference(plane)
        if missing.length < 6:
            continue
        obstacles = []
        for idx in copper.query(ref, line.buffer(150 + gap + high)):
            obj = copper.items[idx]
            if obj.net_name == ground and obj.kind in ("POUR", "FILL"):
                continue
            clearance = ipc2221_min_clearance_mil(ground, obj.net_name, gap)[0]
            obstacles.append((obj.shape, clearance + .25 + (high / 2 if obj.kind == "TRACK" else 0)))
        footprint = line.buffer(tr.width / 2).difference(plane)
        best = None
        for gain, shape in _sites(missing, plane, obstacles, border):
            if blocker and shape.distance(axis(blocker)) >= (blocker.width + high) / 2 + gap:
                continue
            if any(shape.intersects(box(*p["bounds_mil"])) for p in patches):
                continue
            remaining = max((g.length for g in _runs(missing.difference(shape))), default=0.)
            key = (remaining, -gain, -shape.intersection(footprint).area, shape.difference(plane).area, shape.bounds)
            if best is None or key < best[0]:
                best = key, shape
        if best is None:
            continue
        shape = best[1]
        records.append(_fill(ref, ground, shape))
        patches.append(dict(layer=ref, ground=ground, bounds_mil=list(shape.bounds), net=tr.net_name,
                            gain_mil=round(-best[0][1], 4)))
        if len(records) == 2:
            break
    return records, patches


def _terminal_limits(copper, track, high):
    """Keep both terminal tangents and reject a tap anywhere inside the span."""
    start, end = axis(track).coords
    length = track.length_mil
    if not length or (start[0] != end[0] and start[1] != end[1]):
        return
    radius = (track.width + high) / 2
    lead = max(track.width, 8.)
    original = axis(track)
    ignore = {("TRACK", track.line_id)}
    for i in copper.query(track.layer_id, original.buffer(radius)):
        obj = copper.items[i]
        if obj.net_name != track.net_name or (obj.kind, obj.element_id) in ignore:
            continue
        if obj.shape.distance(original) > radius:
            continue
        terminal = obj.shape.convex_hull if obj.kind == "VIA" else obj.shape
        ends = [p for p in (start, end) if terminal.covers(Point(p))]
        if len(ends) != 1 or obj.kind not in ("PAD", "TRACK", "VIA"):
            return
        if obj.kind in ("PAD", "VIA"):
            # Exit the full pad/annulus before turning. Leave plated contacts
            # at their original centers and never move the attached device.
            xy = ends[0]
            reach = max(abs(x-xy[0]) if start[1] == end[1] else abs(y-xy[1])
                        for x, y in box(*terminal.bounds).exterior.coords)
            lead = max(lead, math.ceil(reach + radius / 2 + .25))
        elif obj.shape.distance(LineString([original.interpolate(lead), original.interpolate(length-lead)])) <= radius:
            return
        ignore.add((obj.kind, obj.element_id))
    return lead, ignore


def _detours(copper, track, border, gap, high):
    limits = _terminal_limits(copper, track, high)
    if not limits:
        return
    lead, ignore = limits
    start, end = axis(track).coords
    length = track.length_mil
    radius = (track.width + high) / 2
    dx, dy = (end[0]-start[0])/length, (end[1]-start[1])/length

    def point(u, v):
        return round(start[0]+dx*u-dy*v, 4), round(start[1]+dy*u+dx*v, 4)

    for depth in (12, 18, 24, 32, 40):
        if length - 2*(lead+depth) < lead:
            break
        for offset in (-depth, depth):
            path = [start, point(lead, 0), point(lead+depth, offset), point(length-lead-depth, offset),
                    point(length-lead, 0), end]
            line = LineString(path)
            if not clear_path(copper, border, line, track.layer_id, radius, track.net_name, gap, high, ignore):
                continue
            yield path, line


def clear_reference(tx, tracks, config, ground, gap, high, *, excluded=()):
    """Move one explicitly permitted slow trace only for a connected, measured gain."""
    settings = config.optimization.pair_routing
    if (not ground or config.lock.forbid_layer_change or settings.get("joint") or not settings.get("movable_nets")
            or len(excluded) >= settings.get("return_path", {}).get("max_detours", 1)
            or set(settings["nets"]) != {t.net_name for t in tracks}):
        return None
    board = tx.project
    locked = {n.strip().upper() for n in config.lock.locked_nets}
    if (ground.upper() in locked or any(p.net_name.upper() in locked or not p.connectivity_polygons
            or tx.record_payload("POUR", key).get("locked") for key, p in board.pours.items())):
        return None
    copper = CopperModel(board)
    if copper.unverified:
        return None
    planes = _ground_planes(copper, require_pad=True)[0]
    before = reference_metrics(tracks, planes, ground)
    border = Polygon(board.board_outline).buffer(-config.runtime_options.get("min_edge_clearance_mil", 12.))
    for key, tr in sorted(board.tracks.items()):
        if (tr.net_name in excluded or tr.net_name not in settings["movable_nets"] or classify_signal_net(tr.net_name) != "slow"
                or tr.net_name == config.power_spec.net_name or tr.raw.get("groupId")
                or not _editable(tr, config.lock) or tr.length_mil < 48):
            continue
        layer = 3 - tr.layer_id
        plane = planes.get(tr.layer_id, {}).get(ground)
        near = [t for t in tracks if t.layer_id == layer and axis(t).distance(axis(tr)) < 32 + gap]
        if plane is None or not near or all(plane.covers(axis(t)) for t in near):
            continue
        for path, line in _detours(copper, tr, border, gap, high):
            cp = tx.begin("clear reference corridor")
            try:
                cuts = [(tr.net_name, tr.layer_id, line.buffer((tr.width + high) / 2))]
                recs = _trim_pours(board, cuts, gap + .25, copper)
                for i, (a, b) in enumerate(zip(path, path[1:])):
                    recs.append(line_record(replace(tr, line_id=new_element_id() if i else key,
                                                    start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1])))
                tx.append_records(recs)
                fills, patches = extend_reference(tx.project, near, config, ground, layer, gap, high, blocker=tr)
                if fills:
                    tx.append_records(fills)
                    verify_extensions(tx.project, patches)
                    updated = CopperModel(tx.project)
                    after = reference_metrics(tracks, _ground_planes(updated, require_pad=True)[0], ground)
                    gain = {n: pct - before["reference_pct"][n] for n, pct in after["reference_pct"].items()}
                    if (min(gain.values()) >= -1e-9 and max(gain.values()) > 1e-6
                            and after["max_reference_gap_mil"] <= before["max_reference_gap_mil"] + 1e-9
                            and compare_topology(copper, updated).preserved
                            and tx.verify_lock_integrity(cp)[:2] == (True, 0.)):
                        return dict(net=tr.net_name, layer=tr.layer_id, line=key, path_mil=path,
                                    added_length_mil=line.length - tr.length_mil, gain_pct_points=gain,
                                    patches=patches, edits=len(recs)+len(fills))
            except ValueError:
                pass
            except Exception:
                tx.rollback(cp)
                raise
            tx.rollback(cp)
    return None


def verify_extensions(board, patches):
    if not patches:
        return
    copper = CopperModel(board)
    planes = _ground_planes(copper, require_pad=True)[0]
    returns = {}
    for patch in patches:
        layer, ground = patch["layer"], patch["ground"]
        shape = Polygon(patch["polygon_mil"]) if "polygon_mil" in patch else box(*patch["bounds_mil"])
        plane = planes.get(layer, {}).get(ground)
        if tie := patch.get("tie_pins"):
            labels = {p.pad_id: f"{p.designator}.{p.num}" for p in board.all_pads()}
            for key, label in tie.items():
                if labels.get(key) != label or not any(
                        o.layer_id == layer and o.kind == "PAD" and o.element_id == key and o.net_name == ground
                        and shape.intersection(o.shape).area >= patch["width_mil"]**2/4 for o in copper.items):
                    raise ValueError("Ground tie lost its pad contact")
        if strip := patch.get("cross_strip_mil"):
            width = patch["width_mil"]
            if (ground, width) not in returns:
                returns[ground, width] = return_geometry(board, copper, ground, width)
            paths = returns[ground, width]
            if (paths is None or not paths.cores[layer].covers(Polygon(strip))
                    or not paths.planes[layer].buffer(-width/2).covers(Polygon(strip))):
                raise ValueError("Link lost its full-width transverse reference")
        if "crossing_mil" in patch:
            width = patch["width_mil"]
            point = Point(patch["crossing_mil"])
            paths = return_geometry(board, copper, ground, width)
            if (paths is None or not paths.cores[layer].covers(point)
                    or not shape.buffer(-width/2).covers(point)
                    or not any(t.layer_id == 3-layer and t.net_name == patch["signal"]
                               and axis(t).distance(point) < 1e-6 for t in board.tracks.values())):
                raise ValueError("Joint crossing lost its full-width ground connection")
        if anchors := patch.get("pad_anchors"):
            width = patch["width_mil"]
            if (ground, width) not in returns:
                returns[ground, width] = return_geometry(board, copper, ground, width)
            paths = returns[ground, width]
            for key, pin in anchors.items():
                if paths is None or paths.depth.get(key) is None:
                    raise ValueError("Ground pad lost its width-qualified return path")
                label, pad = paths.pads[key]
                if (pin != label or pad.layer_id != layer or shape.intersects(pad.shape.buffer(-width-.5))
                        or shape.intersection(pad.shape).buffer(-width*.35).is_empty):
                    raise ValueError("Ground pad bridge landing changed")
        if stitch := patch.get("stitch"):
            opposite = planes.get(3-layer, {}).get(ground)
            if (opposite is None or not opposite.covers(Point(stitch["xy_mil"]).buffer(stitch["diameter_mil"]/2))
                    or not any(v.net_name == ground and [v.x, v.y] == stitch["xy_mil"]
                               and v.via_diameter == stitch["diameter_mil"] and v.hole_diameter == stitch["hole_mil"]
                               and v.via_type.upper() == "NORMAL" for v in board.vias.values())):
                raise ValueError("Ground corridor lost its opposite-layer stitch")
        if (plane is None or shape.is_empty or not shape.is_valid or shape.difference(plane).area > 1e-7
                or not any(obj.kind == "FILL" and obj.net_name == ground and obj.layer_id == layer
                           and obj.shape.equals(shape) for obj in copper.items)):
            raise ValueError("Ground extension missing or disconnected from the main plane")
