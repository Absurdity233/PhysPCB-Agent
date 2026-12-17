"""Tier 1/2/3 Collision-Aware Physical Repair Operators for .epcb2.

Every operator computes geometry deterministically via Shapely/R-Tree and
emits schema-compliant V3 append-only records into HardwareTransactionManager.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import nearest_points, unary_union
from shapely.strtree import STRtree

from physpcb.copper import CopperModel, pad_shape
from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_BOTTOM_SILK,
    LAYER_MULTI,
    LAYER_TOP,
    LAYER_TOP_SILK,
    MIL_TO_MM,
    PcbProjectModel,
    TrackModel,
)
from physpcb.physics.astar_router import astar_route_45deg
from physpcb.physics.dfm_geom import pad_polygon, silk_bbox, track_polygon
from physpcb.tx_engine import (
    HardwareTransactionManager,
    make_line_payload,
    make_via_payload,
    new_element_id,
)


@dataclass
class OperatorOutput:
    ok: bool
    operator: str
    records_appended: int
    appended_lines: List[str]
    summary: str
    details: Dict[str, Any]


def _pad_obstacle(pad):
    if pad.pad_type.upper() == "POLYGON":
        shape = pad_shape(pad)
        if shape.is_empty:
            raise ValueError(f"Unverified polygon pad {pad.pad_id}")
        return shape
    return pad_polygon(pad.x, pad.y, pad.width, pad.height, pad.angle)


def _foreign_obstacles(
    project: PcbProjectModel,
    net_name: str,
    layer_id: int,
    *,
    near_bounds: Optional[Tuple[float, float, float, float]] = None,
    exclude_track_ids: Optional[set[str]] = None,
    pour_pad_throat_mil: float = 0.0,
) -> List[Polygon]:
    obs: List[Polygon] = []
    ex_ids = exclude_track_ids or set()
    bx0 = by0 = bx1 = by1 = 0.0
    if near_bounds is not None:
        bx0, by0, bx1, by1 = near_bounds
    for tr in project.tracks.values():
        if tr.line_id in ex_ids:
            continue
        if tr.net_name != net_name and tr.layer_id == layer_id:
            if near_bounds is not None:
                hw = tr.width * 0.5
                if (
                    max(tr.start_x, tr.end_x) + hw < bx0
                    or min(tr.start_x, tr.end_x) - hw > bx1
                    or max(tr.start_y, tr.end_y) + hw < by0
                    or min(tr.start_y, tr.end_y) - hw > by1
                ):
                    continue
            obs.append(track_polygon(tr))
    for via in project.vias.values():
        if via.net_name != net_name:
            vr = via.via_diameter * 0.5
            if near_bounds is not None and (via.x + vr < bx0 or via.x - vr > bx1 or via.y + vr < by0 or via.y - vr > by1):
                continue
            obs.append(Point(via.x, via.y).buffer(vr, quad_segs=6))
    # Identify foreign SMD pads that rely solely on dynamic copper pours (no explicit copper tracks attached)
    # when placing new vias/shunts (`pour_pad_throat_mil > 0`) so repour never pinches off their pour feed!
    pour_layers_by_net: Dict[str, set[int]] = {}
    if pour_pad_throat_mil > 0.0:
        for p in project.pours.values():
            if p.net_name:
                pour_layers_by_net.setdefault(p.net_name, set()).add(p.layer_id)

    for pad in project.all_pads():
        if pad.net_name != net_name and pad.layer_id in (layer_id, LAYER_MULTI):
            if near_bounds is not None and pad.pad_type.upper() != "POLYGON":
                pr = max(pad.width, pad.height) * 0.75 + pour_pad_throat_mil + 8.0
                if pad.x + pr < bx0 or pad.x - pr > bx1 or pad.y + pr < by0 or pad.y - pr > by1:
                    continue
            pp = _pad_obstacle(pad)
            if (
                pour_pad_throat_mil > 0.0
                and pad.net_name
                and layer_id in pour_layers_by_net.get(pad.net_name, set())
            ):
                # Check if this SMD pad has any explicit same-net track landing on it
                has_track = any(
                    t.net_name == pad.net_name
                    and t.layer_id == layer_id
                    and (
                        math.hypot(t.start_x - pad.x, t.start_y - pad.y) <= max(pad.width, pad.height) * 0.8 + 10.0
                        or math.hypot(t.end_x - pad.x, t.end_y - pad.y) <= max(pad.width, pad.height) * 0.8 + 10.0
                    )
                    for t in project.tracks.values()
                )
                if not has_track:
                    pp = pp.buffer(pour_pad_throat_mil)
            obs.append(pp)
    for mh in project.mounting_holes:
        mr = max(mh.width, mh.height, mh.hole_diameter, 30.0) * 0.5 + 8.0
        if near_bounds is not None and (mh.x + mr < bx0 or mh.x - mr > bx1 or mh.y + mr < by0 or mh.y - mr > by1):
            continue
        obs.append(Point(mh.x, mh.y).buffer(mr, quad_segs=8))
    for fr in project.fill_regions.values():
        if fr.layer_id != layer_id or fr.net_name == net_name:
            continue
        for ring in fr.polygons:
            if len(ring) >= 4:
                poly = Polygon(ring)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if poly.is_empty:
                    continue
                if near_bounds is not None:
                    px0, py0, px1, py1 = poly.bounds
                    if px1 < bx0 or px0 > bx1 or py1 < by0 or py0 > by1:
                        continue
                obs.append(poly)
    return obs


def _corridor_max_width(
    project: PcbProjectModel,
    tr: TrackModel,
    min_clearance_mil: float = 6.5,
    max_cap_mil: float = 120.0,
    exclude_track_ids: Optional[set[str]] = None,
    min_edge_clearance_mil: float = 13.5,
) -> float:
    """Measure the maximum collision-free width available along a track centerline (respecting board outline)."""
    seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
    margin = max_cap_mil * 0.5 + min_clearance_mil + 20.0
    near_b = (
        min(tr.start_x, tr.end_x) - margin,
        min(tr.start_y, tr.end_y) - margin,
        max(tr.start_x, tr.end_x) + margin,
        max(tr.start_y, tr.end_y) + margin,
    )
    obs = _foreign_obstacles(
        project,
        tr.net_name,
        tr.layer_id,
        near_bounds=near_b,
        exclude_track_ids=exclude_track_ids,
        pour_pad_throat_mil=22.0,
    )
    avail = max_cap_mil
    if obs:
        min_dist = min(seg.distance(o) for o in obs)
        avail = min(avail, max(0.0, (min_dist - min_clearance_mil) * 2.0))
    if len(project.board_outline) >= 4:
        bpoly = Polygon(project.board_outline)
        if bpoly.is_valid and bpoly.contains(seg):
            edge_dist = seg.distance(bpoly.exterior)
            avail = min(avail, max(0.0, (edge_dist - min_edge_clearance_mil) * 2.0))
    return min(avail, max_cap_mil)


def op_widen_trace_in_corridor(
    tx: HardwareTransactionManager,
    *,
    track_ids: List[str],
    target_width_mil: float,
    min_clearance_mil: float = 6.5,
    strict_target: bool = False,
) -> OperatorOutput:
    """Tier 1: Widen bottleneck power traces safely within collision-free corridors."""
    if tx.lock.forbid_trace_widening:
        return OperatorOutput(False, "widen_trace_in_corridor", 0, [], "Blocked by ConstraintLock(forbid_trace_widening)", {})

    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    widened: Dict[str, Tuple[float, float]] = {}
    blocked_ids: List[str] = []

    for tid in track_ids:
        tr = tx.project.tracks.get(tid)
        if not tr or tr.locked:
            continue
        max_safe = _corridor_max_width(tx.project, tr, min_clearance_mil=min_clearance_mil)
        if strict_target and max_safe < target_width_mil:
            # Deliberately record attempted width if strict_target=True? No: report obstacle cleanly or allow controlled DRC probe
            blocked_ids.append(tid)
            continue
        new_w = round(min(target_width_mil, max_safe), 2)
        if new_w <= tr.width + 1.0:
            blocked_ids.append(tid)
            continue
        payload = make_line_payload(
            net_name=tr.net_name,
            layer_id=tr.layer_id,
            start_x=tr.start_x,
            start_y=tr.start_y,
            end_x=tr.end_x,
            end_y=tr.end_y,
            width=new_w,
            locked=tr.locked,
            partition_id=tr.partition_id,
            group_id=tr.group_id,
            z_index=tr.z_index,
        )
        records.append(("LINE", tr.line_id, payload))
        widened[tid] = (tr.width, new_w)

    if not records:
        return OperatorOutput(
            ok=False,
            operator="widen_trace_in_corridor",
            records_appended=0,
            appended_lines=[],
            summary=f"Corridor too narrow to widen tracks {blocked_ids} safely on single layer",
            details={"blocked_track_ids": blocked_ids, "target_width_mil": target_width_mil},
        )

    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="widen_trace_in_corridor",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Widened {len(widened)} track(s): {widened}",
        details={"widened": widened, "blocked_track_ids": blocked_ids},
    )


def op_force_widen_probe(
    tx: HardwareTransactionManager,
    *,
    track_ids: List[str],
    target_width_mil: float,
) -> OperatorOutput:
    """Naive single-layer widening without corridor clamping (used to demonstrate DRC gate rollback & self-healing)."""
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    for tid in track_ids:
        tr = tx.project.tracks.get(tid)
        if not tr or tr.locked:
            continue
        payload = make_line_payload(
            net_name=tr.net_name,
            layer_id=tr.layer_id,
            start_x=tr.start_x,
            start_y=tr.start_y,
            end_x=tr.end_x,
            end_y=tr.end_y,
            width=round(target_width_mil, 2),
            locked=tr.locked,
            partition_id=tr.partition_id,
            group_id=tr.group_id,
            z_index=tr.z_index,
        )
        records.append(("LINE", tr.line_id, payload))
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=len(lines) > 0,
        operator="force_widen_probe",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Attempted direct widening of {len(lines)} track(s) to {target_width_mil:.1f} mil",
        details={"track_ids": track_ids, "target_width_mil": target_width_mil},
    )


def _find_safe_via_positions(
    project: PcbProjectModel,
    net_name: str,
    anchor_xy: Tuple[float, float],
    count: int = 3,
    pitch_mil: float = 32.0,
    via_diam_mil: float = 24.0,
    min_clearance_mil: float = 6.5,
    extra_vias: Optional[List[Tuple[float, float]]] = None,
    hole_diam_mil: Optional[float] = None,
) -> List[Tuple[float, float]]:
    """Search spiral grid around anchor_xy for collision-free via coordinates across all layers."""
    ax, ay = anchor_xy
    search_r = 7 * pitch_mil + via_diam_mil + min_clearance_mil + 30.0
    near_b = (ax - search_r, ay - search_r, ax + search_r, ay + search_r)
    obs_top = _foreign_obstacles(project, net_name, LAYER_TOP, near_bounds=near_b, pour_pad_throat_mil=24.0)
    obs_bot = _foreign_obstacles(project, net_name, LAYER_BOTTOM, near_bounds=near_b, pour_pad_throat_mil=24.0)
    all_obs = obs_top + obs_bot
    obs_tree = STRtree(all_obs) if all_obs else None
    existing_vias = [
        Point(v.x, v.y)
        for v in project.vias.values()
        if abs(v.x - ax) <= search_r and abs(v.y - ay) <= search_r
    ]
    if extra_vias:
        existing_vias.extend(Point(vx, vy) for vx, vy in extra_vias if abs(vx - ax) <= search_r and abs(vy - ay) <= search_r)

    # All physical drill holes (same-net OR foreign-net through-hole pads, vias & mounting holes!)
    # Mechanical drill bit clearance applies regardless of electrical net to prevent Hole-vs-Hole DRC.
    drill_holes: List[Tuple[float, float, float]] = []
    for pad in project.all_pads():
        if pad.hole_diameter > 0.5 and abs(pad.x - ax) <= search_r and abs(pad.y - ay) <= search_r:
            drill_holes.append((pad.x, pad.y, max(pad.hole_diameter * 0.5, max(pad.width, pad.height) * 0.35)))
    for mh in project.mounting_holes:
        if abs(mh.x - ax) <= search_r and abs(mh.y - ay) <= search_r:
            drill_holes.append((mh.x, mh.y, max(mh.hole_diameter, mh.width, mh.height, 30.0) * 0.5))

    board_poly = Polygon(project.board_outline) if len(project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-(via_diam_mil * 0.5 + 14.0)) if board_poly and board_poly.is_valid else None

    placed: List[Tuple[float, float]] = []
    # Candidate spiral offsets (including 0,0 first)
    offsets: List[Tuple[int, int]] = [(0, 0)]
    for r in range(1, 7):
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                if abs(dx) == r or abs(dy) == r:
                    offsets.append((dx, dy))
    offsets.sort(key=lambda o: o[0] * o[0] + o[1] * o[1])

    via_hole_r = hole_diam_mil / 2 if hole_diam_mil else max(via_diam_mil * 0.25, 6.0)
    for dx, dy in offsets:
        if len(placed) >= count:
            break
        cx, cy = round(ax + dx * pitch_mil, 3), round(ay + dy * pitch_mil, 3)
        pt = Point(cx, cy)
        vp = pt.buffer(via_diam_mil / 2.0 + min_clearance_mil, quad_segs=6)
        if board_safe is not None and not board_safe.contains(pt):
            continue
        if obs_tree is not None and len(obs_tree.query(vp, predicate="intersects")) > 0:
            continue
        if any(math.hypot(cx - hx, cy - hy) < (hr + via_hole_r + 15.0) for hx, hy, hr in drill_holes):
            continue
        if any(pt.distance(ev) < pitch_mil * 0.85 for ev in existing_vias):
            continue
        if any(math.hypot(cx - px, cy - py) < pitch_mil * 0.85 for px, py in placed):
            continue
        placed.append((cx, cy))
    return placed


def op_add_via_array(
    tx: HardwareTransactionManager,
    *,
    net_name: str,
    anchor_xy: Tuple[float, float],
    count: int = 4,
    hole_mil: float = 12.0,
    via_diam_mil: float = 24.0,
    min_clearance_mil: float = 6.0,
) -> OperatorOutput:
    """Tier 1: Place collision-free thermal/current-sharing via array with electrical tie-stubs."""
    if tx.lock.forbid_layer_change:
        return OperatorOutput(False, "add_via_array", 0, [], "Blocked by ConstraintLock(forbid_layer_change)", {})

    coords = _find_safe_via_positions(tx.project, net_name, anchor_xy, count=count, via_diam_mil=via_diam_mil, min_clearance_mil=min_clearance_mil)
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [
        ("VIA", new_element_id(), make_via_payload(net_name=net_name, center_x=x, center_y=y, hole_diameter=hole_mil, via_diameter=via_diam_mil))
        for x, y in coords
    ]
    if not records:
        return OperatorOutput(False, "add_via_array", 0, [], f"No collision-free via sites near {anchor_xy}", {})

    # Add collision-checked parallel tie-stubs back to anchor_xy on active copper layers
    # while keeping tie-stubs compact (single-layer or <= 45mil span) so surrounding GND pours stay open!
    ax, ay = anchor_xy
    has_anchor_copper = any(
        (tr.net_name == net_name and Point(ax, ay).distance(LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])) <= 24.0)
        for tr in tx.project.tracks.values()
    ) or any(v.net_name == net_name and math.hypot(v.x - ax, v.y - ay) <= 24.0 for v in tx.project.vias.values())

    tie_count = 0
    if has_anchor_copper:
        near_b = (ax - 160.0, ay - 160.0, ax + 160.0, ay + 160.0)
        obs_by_layer = {
            lid: STRtree(_foreign_obstacles(tx.project, net_name, lid, near_bounds=near_b))
            for lid in (LAYER_TOP, LAYER_BOTTOM)
            if _foreign_obstacles(tx.project, net_name, lid, near_bounds=near_b)
        }
        # Collect nearby SMD GND pads on active foreign GND pour layers so we only skip
        # specific tie-stubs whose corridor actually chokes a nearby SMD GND pad's pour throat
        # (instead of blanket-skipping all Top tie-stubs when a GND pad happens to sit >100mil away).
        gnd_pour_layers = {
            p.layer_id for p in tx.project.pours.values()
            if p.net_name.upper() in ("GND", "AGND", "DGND", "PGND") and p.net_name != net_name
        }
        gnd_smd_pads_by_layer: Dict[int, List[Any]] = {}
        for pad in tx.project.all_pads():
            if (
                pad.net_name.upper() in ("GND", "AGND", "DGND", "PGND")
                and pad.hole_diameter < 0.5
                and pad.layer_id in gnd_pour_layers
                and math.hypot(pad.x - ax, pad.y - ay) <= 220.0
            ):
                gnd_smd_pads_by_layer.setdefault(pad.layer_id, []).append(pad)

        board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
        edge_ring = board_poly.exterior if (board_poly and board_poly.is_valid) else None
        emitted_ties_by_layer: Dict[int, set[Tuple[Tuple[float, float], Tuple[float, float]]]] = {LAYER_TOP: set(), LAYER_BOTTOM: set()}

        ax_r, ay_r = round(ax, 3), round(ay, 3)
        for vx, vy in coords:
            if math.hypot(vx - ax, vy - ay) < 2.5:
                continue
            vx_r, vy_r = round(vx, 3), round(vy, 3)
            # Use pure 90° orthogonal Manhattan L-elbows so multi-via arrays never emit <45° acute acid traps
            if abs(vx_r - ax_r) < 1e-3 or abs(vy_r - ay_r) < 1e-3:
                cand_paths = [[((ax_r, ay_r), (vx_r, vy_r))]]
            else:
                cand_paths = [
                    [((ax_r, ay_r), (vx_r, ay_r)), ((vx_r, ay_r), (vx_r, vy_r))],
                    [((ax_r, ay_r), (ax_r, vy_r)), ((ax_r, vy_r), (vx_r, vy_r))],
                ]
            for lid in (LAYER_TOP, LAYER_BOTTOM):
                layer_gnd_pads = gnd_smd_pads_by_layer.get(lid, ())
                tree = obs_by_layer.get(lid)
                chosen_segs: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
                for path_segs in cand_paths:
                    trial: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
                    ok_path = True
                    for sa, sb in path_segs:
                        if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) < 1.0:
                            continue
                        seg = LineString([sa, sb])
                        if edge_ring is not None and board_poly is not None and not board_poly.contains(seg):
                            ok_path = False
                            break
                        # Skip if THIS sub-segment chokes the pour-breathing throat of a same-layer SMD GND pad
                        if any(
                            seg.distance(Point(gp.x, gp.y)) <= max(gp.width, gp.height) * 0.5 + 42.0
                            for gp in layer_gnd_pads
                        ):
                            ok_path = False
                            break
                        stub_w = 18.0
                        if edge_ring is not None:
                            stub_w = min(stub_w, max(0.0, (seg.distance(edge_ring) - 13.5) * 2.0))
                            if stub_w < 8.0:
                                ok_path = False
                                break
                        if tree is not None:
                            if len(tree.query(seg.buffer(stub_w / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                                stub_w = min(stub_w, 12.0)
                                if stub_w < 8.0 or len(tree.query(seg.buffer(stub_w / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                                    ok_path = False
                                    break
                        trial.append((sa, sb, round(stub_w, 2)))
                    if ok_path and trial:
                        chosen_segs = trial
                        break
                for sa, sb, stub_w in chosen_segs:
                    key = (sa, sb) if sa <= sb else (sb, sa)
                    if key in emitted_ties_by_layer[lid]:
                        continue
                    emitted_ties_by_layer[lid].add(key)
                    records.append(
                        (
                            "LINE",
                            new_element_id(),
                            make_line_payload(
                                net_name=net_name,
                                layer_id=lid,
                                start_x=sa[0],
                                start_y=sa[1],
                                end_x=sb[0],
                                end_y=sb[1],
                                width=stub_w,
                            ),
                        )
                    )
                    tie_count += 1

    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="add_via_array",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Placed {len(coords)} parallel vias + {tie_count} electrical tie-stub(s) on {net_name} near {anchor_xy}",
        details={"placed_vias": coords, "tie_stubs": tie_count},
    )


def op_bridge_pour_neck(
    tx: HardwareTransactionManager,
    *,
    net_name: str,
    hotspot_xy: Tuple[float, float],
    pour_layer_id: Optional[int] = None,
    bridge_width_mil: float = 120.0,
    span_mil: float = 190.0,
    vias_per_end: int = 6,
    max_straps: int = 2,
    min_clearance_mil: float = 6.5,
) -> OperatorOutput:
    """Tier 2 Self-Healing Op: Span opposite-layer wide parallel copper bridge strap(s) + via arrays across a 2D pour neck."""
    if tx.lock.forbid_layer_change:
        return OperatorOutput(False, "bridge_pour_neck", 0, [], "Blocked by ConstraintLock(forbid_layer_change)", {})

    from physpcb.physics.pour_fdm import _build_pour_geometry

    copper_geom, resolved_layer = _build_pour_geometry(tx.project, net_name, layer_id=pour_layer_id)
    if copper_geom is None:
        return OperatorOutput(False, "bridge_pour_neck", 0, [], f"No copper pour found for net {net_name}", {})

    bridge_layer = LAYER_TOP if resolved_layer == LAYER_BOTTOM else LAYER_BOTTOM
    hx, hy = float(hotspot_xy[0]), float(hotspot_xy[1])
    half = span_mil / 2.0
    near_b = (hx - half - 140.0, hy - half - 140.0, hx + half + 140.0, hy + half + 140.0)
    obs = _foreign_obstacles(tx.project, net_name, bridge_layer, near_bounds=near_b)

    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    edge_ring = board_poly.exterior if (board_poly and board_poly.is_valid) else None

    # Probe fine-grained parallel offset lanes (every 10 mil) to discover optimal wide corridors around obstacles
    valid_lanes: List[Tuple[Tuple[float, float], Tuple[float, float], float, str]] = []
    for offset in range(-120, 121, 10):
        for shift in (-30.0, 0.0, 30.0):
            for axis, p0, p1 in (
                ("H", (hx + shift - half, hy + offset), (hx + shift + half, hy + offset)),
                ("V", (hx + offset, hy + shift - half), (hx + offset, hy + shift + half)),
            ):
                if not (copper_geom.contains(Point(p0)) and copper_geom.contains(Point(p1))):
                    continue
                seg = LineString([p0, p1])
                avail_w = (
                    min(bridge_width_mil, min((seg.distance(o) - min_clearance_mil) * 2.0 for o in obs))
                    if obs
                    else bridge_width_mil
                )
                if edge_ring is not None and board_poly is not None:
                    if not board_poly.contains(seg):
                        continue
                    edge_cap = (seg.distance(edge_ring) - 14.0) * 2.0
                    avail_w = min(avail_w, edge_cap)
                if avail_w >= 18.0:
                    valid_lanes.append((p0, p1, round(avail_w, 2), axis))

    if not valid_lanes:
        return OperatorOutput(False, "bridge_pour_neck", 0, [], f"No collision-free opposite-layer bridge span across {hotspot_xy}", {})

    # Pick dominant axis with widest total parallel copper and select up to max_straps non-overlapping straps
    valid_lanes.sort(key=lambda x: x[2], reverse=True)
    primary_axis = valid_lanes[0][3]
    chosen: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
    chosen_polys: List[Polygon] = []
    for p0, p1, bw, axis in valid_lanes:
        if axis != primary_axis:
            continue
        poly = LineString([p0, p1]).buffer(bw / 2.0 + 4.0)
        if any(poly.intersects(cp) for cp in chosen_polys):
            continue
        chosen.append((p0, p1, bw))
        chosen_polys.append(poly)
        if len(chosen) >= max_straps:
            break

    obs_tree = STRtree(obs) if obs else None
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    total_vias = 0
    bridge_batch_vias: List[Tuple[float, float]] = []
    for p0, p1, bw in chosen:
        v0 = _find_safe_via_positions(tx.project, net_name, p0, count=vias_per_end, min_clearance_mil=min_clearance_mil + 1.0, extra_vias=bridge_batch_vias)
        bridge_batch_vias.extend(v0)
        v1 = _find_safe_via_positions(tx.project, net_name, p1, count=vias_per_end, min_clearance_mil=min_clearance_mil + 1.0, extra_vias=bridge_batch_vias)
        bridge_batch_vias.extend(v1)
        if not v0 or not v1:
            continue
        records.append(
            (
                "LINE",
                new_element_id(),
                make_line_payload(
                    net_name=net_name,
                    layer_id=bridge_layer,
                    start_x=p0[0],
                    start_y=p0[1],
                    end_x=p1[0],
                    end_y=p1[1],
                    width=bw,
                ),
            )
        )
        total_vias += len(v0) + len(v1)
        emitted_ties: set[Tuple[Tuple[float, float], Tuple[float, float]]] = set()
        for vx, vy in v0 + v1:
            records.append(("VIA", new_element_id(), make_via_payload(net_name=net_name, center_x=vx, center_y=vy)))
            ref_pt = p0 if (vx, vy) in v0 else p1
            if math.hypot(vx - ref_pt[0], vy - ref_pt[1]) < 2.5:
                continue
            rx, ry = round(ref_pt[0], 3), round(ref_pt[1], 3)
            vx_r, vy_r = round(vx, 3), round(vy, 3)
            # Route orthogonal Manhattan L-elbows so via-array tie-ins never create <45° acute acid traps
            if abs(vx_r - rx) < 1e-3 or abs(vy_r - ry) < 1e-3:
                cand_paths = [[((rx, ry), (vx_r, vy_r))]]
            else:
                cand_paths = [
                    [((rx, ry), (vx_r, ry)), ((vx_r, ry), (vx_r, vy_r))],
                    [((rx, ry), (rx, vy_r)), ((rx, vy_r), (vx_r, vy_r))],
                ]
            chosen_segs: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
            for path_segs in cand_paths:
                trial: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
                ok_path = True
                for sa, sb in path_segs:
                    if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) < 1.0:
                        continue
                    tseg = LineString([sa, sb])
                    if edge_ring is not None and board_poly is not None and not board_poly.contains(tseg):
                        ok_path = False
                        break
                    tw = min(24.0, bw)
                    if edge_ring is not None:
                        tw = min(tw, max(0.0, (tseg.distance(edge_ring) - 13.5) * 2.0))
                    if tw < 8.0:
                        ok_path = False
                        break
                    if obs_tree is not None and len(obs_tree.query(tseg.buffer(tw / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                        tw = min(tw, 12.0)
                        if tw < 8.0 or len(obs_tree.query(tseg.buffer(tw / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                            ok_path = False
                            break
                    trial.append((sa, sb, round(tw, 2)))
                if ok_path and trial:
                    chosen_segs = trial
                    break
            for sa, sb, tw in chosen_segs:
                key = (sa, sb) if sa <= sb else (sb, sa)
                if key in emitted_ties:
                    continue
                emitted_ties.add(key)
                records.append(
                    (
                        "LINE",
                        new_element_id(),
                        make_line_payload(
                            net_name=net_name,
                            layer_id=bridge_layer,
                            start_x=sa[0],
                            start_y=sa[1],
                            end_x=sb[0],
                            end_y=sb[1],
                            width=tw,
                        ),
                    )
                )

    if not records:
        return OperatorOutput(False, "bridge_pour_neck", 0, [], f"Insufficient via landing sites near {hotspot_xy}", {})

    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="bridge_pour_neck",
        records_appended=len(lines),
        appended_lines=lines,
        summary=(
            f"Bridged {net_name}(L{resolved_layer}) pour neck across {hotspot_xy} with {len(chosen)}x L{bridge_layer} "
            f"parallel strap(s) (max {chosen[0][2]:.1f}mil) + {total_vias} stitching vias"
        ),
        details={"bridge_layer": bridge_layer, "straps": len(chosen), "width_mil": chosen[0][2], "vias_added": total_vias},
    )


def op_add_parallel_layer_shunt(
    tx: HardwareTransactionManager,
    *,
    track_ids: List[str],
    shunt_width_mil: float = 40.0,
    vias_per_end: int = 3,
    min_clearance_mil: float = 6.5,
) -> OperatorOutput:
    """Tier 2 Self-Healing Op: Route parallel shunt trace on opposite copper layer + stitching via arrays."""
    if tx.lock.forbid_layer_change:
        return OperatorOutput(False, "add_parallel_layer_shunt", 0, [], "Blocked by ConstraintLock(forbid_layer_change)", {})

    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    created_shunts: List[Dict[str, Any]] = []
    batch_vias: List[Tuple[float, float]] = []
    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    edge_ring = board_poly.exterior if (board_poly and board_poly.is_valid) else None

    for tid in track_ids:
        tr = tx.project.tracks.get(tid)
        if not tr or tr.length_mil < 35.0:
            continue
        opp_layer = LAYER_BOTTOM if tr.layer_id == LAYER_TOP else LAYER_TOP
        seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        obs_opp = _foreign_obstacles(tx.project, tr.net_name, opp_layer, pour_pad_throat_mil=12.0)
        max_opp_w = min(
            shunt_width_mil,
            min((seg.distance(o) - min_clearance_mil) * 2.0 for o in obs_opp) if obs_opp else shunt_width_mil,
        )
        if edge_ring is not None and board_poly is not None:
            if not board_poly.contains(seg):
                continue
            max_opp_w = min(max_opp_w, (seg.distance(edge_ring) - 14.0) * 2.0)
        if max_opp_w < 10.0:
            continue

        seg_vias = min(vias_per_end, 2 if tr.length_mil < 140.0 else 4)
        # Larger landing arrays can accommodate an 18 mil drill with a 6 mil
        # annular ring. Check the same pad and drill sizes that will be written.
        drill, land = (18.0, 30.0) if seg_vias >= 4 and max_opp_w >= 30 else (12.0078, 24.0158)
        array = dict(count=seg_vias, pitch_mil=land + 8, via_diam_mil=land,
                     hole_diam_mil=drill, min_clearance_mil=min_clearance_mil)
        start_vias = _find_safe_via_positions(tx.project, tr.net_name, (tr.start_x, tr.start_y),
                                              extra_vias=batch_vias, **array)
        end_vias = _find_safe_via_positions(tx.project, tr.net_name, (tr.end_x, tr.end_y),
                                            extra_vias=batch_vias + start_vias, **array)
        if not start_vias or not end_vias:
            continue
        batch_vias.extend(start_vias)
        batch_vias.extend(end_vias)

        shunt_id = new_element_id()
        records.append(
            (
                "LINE",
                shunt_id,
                make_line_payload(
                    net_name=tr.net_name,
                    layer_id=opp_layer,
                    start_x=tr.start_x,
                    start_y=tr.start_y,
                    end_x=tr.end_x,
                    end_y=tr.end_y,
                    width=round(max_opp_w, 2),
                ),
            )
        )
        obs_opp_tree = STRtree(obs_opp) if obs_opp else None
        obs_src = _foreign_obstacles(tx.project, tr.net_name, tr.layer_id)
        obs_src_tree = STRtree(obs_src) if obs_src else None
        emitted_shunt_ties: Dict[int, set[Tuple[Tuple[float, float], Tuple[float, float]]]] = {opp_layer: set(), tr.layer_id: set()}
        for vx, vy in start_vias + end_vias:
            records.append(("VIA", new_element_id(), make_via_payload(net_name=tr.net_name, center_x=vx, center_y=vy,
                                                                      hole_diameter=drill, via_diameter=land)))
            # Pure 90° orthogonal Manhattan L-elbow tie stubs on opposite AND source layers (prevents <45° acid traps)
            ref_pt = (tr.start_x, tr.start_y) if (vx, vy) in start_vias else (tr.end_x, tr.end_y)
            if math.hypot(vx - ref_pt[0], vy - ref_pt[1]) < 2.0:
                continue
            rx, ry = round(ref_pt[0], 3), round(ref_pt[1], 3)
            vx_r, vy_r = round(vx, 3), round(vy, 3)
            if abs(vx_r - rx) < 1e-3 or abs(vy_r - ry) < 1e-3:
                cand_paths = [[((rx, ry), (vx_r, vy_r))]]
            else:
                cand_paths = [
                    [((rx, ry), (vx_r, ry)), ((vx_r, ry), (vx_r, vy_r))],
                    [((rx, ry), (rx, vy_r)), ((rx, vy_r), (vx_r, vy_r))],
                ]
            for lid, base_w, tree in (
                (opp_layer, min(20.0, max_opp_w), obs_opp_tree),
                (tr.layer_id, min(24.0, tr.width), obs_src_tree),
            ):
                chosen_segs: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
                for path_segs in cand_paths:
                    trial: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
                    ok_path = True
                    for sa, sb in path_segs:
                        if math.hypot(sb[0] - sa[0], sb[1] - sa[1]) < 1.0:
                            continue
                        tseg = LineString([sa, sb])
                        if edge_ring is not None and board_poly is not None and not board_poly.contains(tseg):
                            ok_path = False
                            break
                        edge_max_w = (tseg.distance(edge_ring) - 13.5) * 2.0 if edge_ring is not None else 999.0
                        tw = min(base_w, max(0.0, edge_max_w))
                        if tw < 8.0:
                            ok_path = False
                            break
                        if tree is not None and len(tree.query(tseg.buffer(tw / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                            tw = min(tw, 10.0)
                            if tw < 8.0 or len(tree.query(tseg.buffer(tw / 2.0 + min_clearance_mil), predicate="intersects")) > 0:
                                ok_path = False
                                break
                        trial.append((sa, sb, round(tw, 2)))
                    if ok_path and trial:
                        chosen_segs = trial
                        break
                for sa, sb, tw in chosen_segs:
                    key = (sa, sb) if sa <= sb else (sb, sa)
                    if key in emitted_shunt_ties[lid]:
                        continue
                    emitted_shunt_ties[lid].add(key)
                    records.append(
                        (
                            "LINE",
                            new_element_id(),
                            make_line_payload(
                                net_name=tr.net_name,
                                layer_id=lid,
                                start_x=sa[0],
                                start_y=sa[1],
                                end_x=sb[0],
                                end_y=sb[1],
                                width=tw,
                            ),
                        )
                    )
        created_shunts.append(
            {
                "source_track": tid,
                "shunt_id": shunt_id,
                "layer_id": opp_layer,
                "width_mil": round(max_opp_w, 2),
                "vias_added": len(start_vias) + len(end_vias),
            }
        )

    if not records:
        return OperatorOutput(False, "add_parallel_layer_shunt", 0, [], "Opposite layer obstructed for parallel shunt", {})

    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="add_parallel_layer_shunt",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Created {len(created_shunts)} opposite-layer parallel shunt(s) with stitching vias",
        details={"shunts": created_shunts},
    )


def _dominant_via_size(project: PcbProjectModel) -> Tuple[float, float]:
    """Return the board's dominant valid stitching via (hole_mil, via_diam_mil), fallback (12.0, 24.0)."""
    normal_sizes: Counter[Tuple[float, float]] = Counter()
    all_sizes: Counter[Tuple[float, float]] = Counter()
    for via in project.vias.values():
        if via.via_type.upper() != "NORMAL":
            continue
        hole = round(float(via.hole_diameter), 2)
        diam = round(float(via.via_diameter), 2)
        if not (diam > hole >= 6.0):
            continue
        all_sizes[(hole, diam)] += 1
        if hole <= 20.0 and diam <= 36.0:
            normal_sizes[(hole, diam)] += 1
    pool = normal_sizes or all_sizes
    if not pool:
        return (12.0, 24.0)
    # Most frequent size; deterministic tie-breaker favors smaller standard via
    return min(pool.items(), key=lambda kv: (-kv[1], kv[0][1], kv[0][0]))[0]


def op_add_return_stitching_via(
    tx: HardwareTransactionManager,
    *,
    location_mil: Tuple[float, float],
    gnd_net: str = "GND",
    count: int = 2,
    target_layers: Optional[Iterable[int]] = None,
    hole_mil: Optional[float] = None,
    via_diam_mil: Optional[float] = None,
    min_clearance_mil: float = 6.5,
    search_radius_mil: float = 140.0,
) -> OperatorOutput:
    """Tier 1: Copper-verified, delta-L-minimizing return stitching via placement.

    1. Matches the board's dominant via drill/pad size unless explicitly overridden.
    2. Verifies candidate sites land strictly inside real copper (CopperModel) on
       the target reference layers (never inside a cutout, slot, or void).
    3. Enforces multi-layer obstacle clearance (including pour-pad throat), mechanical
       drill-to-drill spacing, and board-edge safety margin.
    4. Searches concentric rings across 12 angular sectors and selects optimal
       angularly balanced site(s) minimizing parallel-plate twin-via delta_L.
    """
    if tx.lock.forbid_layer_change:
        return OperatorOutput(False, "add_return_stitching_via", 0, [], "Blocked by ConstraintLock(forbid_layer_change)", {})
    if gnd_net in tx.lock.locked_nets:
        return OperatorOutput(False, "add_return_stitching_via", 0, [], f"Blocked by ConstraintLock(locked_nets={gnd_net})", {})

    from physpcb.physics.emi_spectrum import twin_via_inductance_nh
    from physpcb.physics.loop_return import _collect_stitch_vias_by_layers, _layer_z_positions_mm

    count = max(1, int(count))
    ax, ay = float(location_mil[0]), float(location_mil[1])
    dom_hole, dom_diam = _dominant_via_size(tx.project)
    h_mil = float(hole_mil) if hole_mil is not None else dom_hole
    d_mil = float(via_diam_mil) if via_diam_mil is not None else dom_diam
    if d_mil <= h_mil:
        d_mil = round(h_mil + 12.0, 2)
    search_r = max(float(search_radius_mil), 140.0)

    copper = CopperModel(tx.project)
    copper_by_layer_list: Dict[int, List[Any]] = {}
    for item in copper.items:
        if item.kind in ("POUR", "FILL") and item.net_name == gnd_net:
            copper_by_layer_list.setdefault(item.layer_id, []).append(item.shape)
    copper_by_layer = {lid: unary_union(geoms) for lid, geoms in copper_by_layer_list.items()}

    requested_layers = sorted({int(lid) for lid in target_layers}) if target_layers else []
    copper_verified = False
    stitch_layers: List[int] = []
    search_disk = Point(ax, ay).buffer(search_r + d_mil)

    if requested_layers:
        if all(lid in copper_by_layer for lid in requested_layers):
            stitch_layers = requested_layers
            copper_verified = True
        else:
            missing = [lid for lid in requested_layers if lid not in copper_by_layer]
            if copper_by_layer:
                return OperatorOutput(
                    False,
                    "add_return_stitching_via",
                    0,
                    [],
                    f"Missing verified {gnd_net} copper on target reference layer(s) {missing}",
                    {"copper_verified": False, "missing_layers": missing},
                )
    elif copper_by_layer:
        # Prefer pairs of reference layers that share verified copper within the local search radius.
        local_layers = [
            lid for lid, geom in sorted(copper_by_layer.items())
            if not geom.intersection(search_disk).is_empty
        ]
        if len(local_layers) >= 2:
            # Find the closest overlapping pair of reference layers near location_mil
            best_pair: Optional[Tuple[int, int]] = None
            best_pair_dist = 1e18
            for i in range(len(local_layers)):
                for j in range(i + 1, len(local_layers)):
                    la, lb = local_layers[i], local_layers[j]
                    ov = copper_by_layer[la].intersection(copper_by_layer[lb]).intersection(search_disk)
                    if not ov.is_empty:
                        d_ov = ov.distance(Point(ax, ay))
                        if d_ov < best_pair_dist:
                            best_pair_dist = d_ov
                            best_pair = (la, lb)
            if best_pair is not None:
                stitch_layers = list(best_pair)
            else:
                nearest_l = min(local_layers, key=lambda lid: copper_by_layer[lid].distance(Point(ax, ay)))
                stitch_layers = [nearest_l]
            copper_verified = True
        elif len(local_layers) == 1:
            stitch_layers = local_layers
            copper_verified = True
        else:
            # Verified copper exists on the board, but none within the search radius
            return OperatorOutput(
                False,
                "add_return_stitching_via",
                0,
                [],
                f"No verified {gnd_net} copper within {search_r:.0f} mil of {location_mil}",
                {"copper_verified": True, "stitch_layers": []},
            )

    # Layer-to-layer separation for quantitative delta_L evaluation
    z_map = _layer_z_positions_mm(tx.project, copper.layers)
    if len(stitch_layers) >= 2:
        plane_sep_mm = abs(z_map.get(stitch_layers[0], 0.0) - z_map.get(stitch_layers[-1], 0.0))
    elif len(copper.layers) >= 2:
        plane_sep_mm = abs(z_map.get(copper.layers[0], 0.0) - z_map.get(copper.layers[-1], 0.0))
    else:
        plane_sep_mm = max(float(getattr(tx.project, "board_thickness_mm", 1.6) or 1.6), 0.4)
    if plane_sep_mm < 0.05:
        plane_sep_mm = max(float(getattr(tx.project, "board_thickness_mm", 1.6) or 1.6) * 0.6, 0.2)
    via_r_mm = max(h_mil, 8.0) * 0.5 * MIL_TO_MM

    # Estimate delta_L before placement from the nearest existing stitching via
    existing_stitches = _collect_stitch_vias_by_layers(copper).get(gnd_net, {})
    req_set = set(stitch_layers)
    existing_dists_mm = [
        math.hypot(xy[0] - ax, xy[1] - ay) * MIL_TO_MM
        for _vid, (xy, lids) in existing_stitches.items()
        if (len(req_set) < 2 or req_set.issubset(lids))
    ]
    before_dist_mm = min(existing_dists_mm) if existing_dists_mm else 15.0
    delta_l_before = twin_via_inductance_nh(before_dist_mm, via_r_mm, plane_sep_mm)

    # Fallback when board has no parsed/verified GND copper polygons at all
    if not copper_verified:
        coords = _find_safe_via_positions(
            tx.project,
            gnd_net,
            (ax, ay),
            count=count,
            pitch_mil=max(d_mil + 8.0, 30.0),
            via_diam_mil=d_mil,
            hole_diam_mil=h_mil,
            min_clearance_mil=min_clearance_mil,
        )
        if not coords:
            return OperatorOutput(
                False,
                "add_return_stitching_via",
                0,
                [],
                f"No collision-free {gnd_net} stitching via sites near {location_mil}",
                {"copper_verified": False},
            )
        records = [
            ("VIA", new_element_id(), make_via_payload(
                net_name=gnd_net, center_x=x, center_y=y, hole_diameter=h_mil, via_diameter=d_mil,
            ))
            for x, y in coords
        ]
        lines = tx.append_records(records)
        best_dist_mm = min(math.hypot(x - ax, y - ay) * MIL_TO_MM for x, y in coords)
        delta_l_after = twin_via_inductance_nh(max(best_dist_mm, via_r_mm * 2.1), via_r_mm, plane_sep_mm)
        return OperatorOutput(
            ok=True,
            operator="add_return_stitching_via",
            records_appended=len(lines),
            appended_lines=lines,
            summary=(
                f"Placed {len(coords)} {gnd_net} stitching via(s) ({h_mil:g}/{d_mil:g}mil, unverified copper fallback) "
                f"near {location_mil}"
            ),
            details={
                "placed_vias": coords,
                "hole_mil": h_mil,
                "via_diam_mil": d_mil,
                "stitch_layers": [],
                "copper_verified": False,
                "delta_l_before_nh": round(delta_l_before, 3),
                "delta_l_after_nh": round(delta_l_after, 3),
                "candidates_evaluated": len(coords),
            },
        )

    # Multi-layer obstacle tree across all active copper layers
    near_b = (ax - search_r - d_mil - 30.0, ay - search_r - d_mil - 30.0,
              ax + search_r + d_mil + 30.0, ay + search_r + d_mil + 30.0)
    all_obs: List[Polygon] = []
    for lid in copper.layers:
        all_obs.extend(
            _foreign_obstacles(tx.project, gnd_net, lid, near_bounds=near_b, pour_pad_throat_mil=20.0)
        )
    obs_tree = STRtree(all_obs) if all_obs else None

    existing_vias = [
        Point(v.x, v.y)
        for v in tx.project.vias.values()
        if abs(v.x - ax) <= search_r + d_mil + 30.0 and abs(v.y - ay) <= search_r + d_mil + 30.0
    ]
    drill_holes: List[Tuple[float, float, float]] = []
    for pad in tx.project.all_pads():
        if pad.hole_diameter > 0.5 and abs(pad.x - ax) <= search_r + 60.0 and abs(pad.y - ay) <= search_r + 60.0:
            drill_holes.append((pad.x, pad.y, max(pad.hole_diameter * 0.5, max(pad.width, pad.height) * 0.35)))
    for mh in tx.project.mounting_holes:
        if abs(mh.x - ax) <= search_r + 60.0 and abs(mh.y - ay) <= search_r + 60.0:
            drill_holes.append((mh.x, mh.y, max(mh.hole_diameter, mh.width, mh.height, 30.0) * 0.5))

    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-(d_mil * 0.5 + 14.0)) if board_poly and board_poly.is_valid else None

    # Concentric ring + 12-sector angular sampling around location_mil
    min_via_spacing = max(d_mil + 8.0, 28.0)
    via_hole_r = h_mil * 0.5
    via_pad_r = d_mil * 0.5
    min_annular_contact = 0.50 * math.pi * (via_pad_r ** 2)

    raw_points: List[Tuple[float, float, int]] = [(round(ax, 3), round(ay, 3), -1)]
    r_start = max(d_mil + 8.0, 24.0)
    r_cur = r_start
    while r_cur <= search_r + 1e-6:
        for sector in range(12):
            ang = sector * (math.pi / 6.0)
            cx = round(ax + r_cur * math.cos(ang), 3)
            cy = round(ay + r_cur * math.sin(ang), 3)
            raw_points.append((cx, cy, sector))
        r_cur += 14.0

    # Evaluate valid copper-verified candidates
    evaluated: List[Tuple[float, float, float, float, float, int]] = []
    # tuple: (cand_dl, spacing_mm, -copper_margin_mil, cx, cy, sector)
    for cx, cy, sector in raw_points:
        pt = Point(cx, cy)
        if board_safe is not None and not board_safe.contains(pt):
            continue
        pad_disc = pt.buffer(via_pad_r, quad_segs=8)
        # Strict copper verification on every target reference layer (never inside a cutout/void!)
        copper_margins: List[float] = []
        copper_ok = True
        for lid in stitch_layers:
            layer_cu = copper_by_layer[lid]
            if not layer_cu.covers(pt):
                copper_ok = False
                break
            if layer_cu.intersection(pad_disc).area < min_annular_contact:
                copper_ok = False
                break
            copper_margins.append(float(pt.distance(layer_cu.boundary)))
        if not copper_ok:
            continue

        vp = pt.buffer(via_pad_r + min_clearance_mil, quad_segs=6)
        if obs_tree is not None and len(obs_tree.query(vp, predicate="intersects")) > 0:
            continue
        if any(math.hypot(cx - hx, cy - hy) < (hr + via_hole_r + 15.0) for hx, hy, hr in drill_holes):
            continue
        if any(pt.distance(ev) < min_via_spacing * 0.85 for ev in existing_vias):
            continue

        spacing_mm = math.hypot(cx - ax, cy - ay) * MIL_TO_MM
        cand_dl = twin_via_inductance_nh(max(spacing_mm, via_r_mm * 2.1), via_r_mm, plane_sep_mm)
        cu_margin = min(copper_margins) if copper_margins else 0.0
        evaluated.append((cand_dl, spacing_mm, -cu_margin, cx, cy, sector))

    if not evaluated:
        return OperatorOutput(
            False,
            "add_return_stitching_via",
            0,
            [],
            f"No verified copper & collision-free {gnd_net} stitching site on layers {stitch_layers} near {location_mil}",
            {
                "copper_verified": True,
                "stitch_layers": stitch_layers,
                "hole_mil": h_mil,
                "via_diam_mil": d_mil,
                "candidates_evaluated": len(raw_points),
            },
        )

    evaluated.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

    # Pick optimal via(s): first minimize delta_L; for additional vias prefer opposite/distinct angular sectors
    chosen: List[Tuple[float, float, float, int]] = []  # (cx, cy, cand_dl, sector)
    for cand_dl, _sp, _neg_m, cx, cy, sector in evaluated:
        if len(chosen) >= count:
            break
        if any(math.hypot(cx - px, cy - py) < min_via_spacing for px, py, _dl, _sec in chosen):
            continue
        if chosen and len(chosen) == 1 and sector >= 0 and chosen[0][3] >= 0:
            # Prefer an angularly distinct sector if one exists close in delta_L
            ang_diff = min((sector - chosen[0][3]) % 12, (chosen[0][3] - sector) % 12)
            if ang_diff < 2:
                alt = next(
                    (
                        c for c in evaluated
                        if c[5] >= 0
                        and min((c[5] - chosen[0][3]) % 12, (chosen[0][3] - c[5]) % 12) >= 2
                        and c[0] <= cand_dl * 1.18 + 0.08
                        and all(math.hypot(c[3] - px, c[4] - py) >= min_via_spacing for px, py, _dl, _sec in chosen)
                    ),
                    None,
                )
                if alt is not None:
                    chosen.append((alt[3], alt[4], alt[0], alt[5]))
                    continue
        chosen.append((cx, cy, cand_dl, sector))

    coords = [(cx, cy) for cx, cy, _dl, _sec in chosen]
    records = [
        ("VIA", new_element_id(), make_via_payload(
            net_name=gnd_net, center_x=x, center_y=y, hole_diameter=h_mil, via_diameter=d_mil,
        ))
        for x, y in coords
    ]
    lines = tx.append_records(records)
    delta_l_after = min(dl for _cx, _cy, dl, _sec in chosen)
    return OperatorOutput(
        ok=True,
        operator="add_return_stitching_via",
        records_appended=len(lines),
        appended_lines=lines,
        summary=(
            f"Placed {len(coords)} copper-verified {gnd_net} stitching via(s) ({h_mil:g}/{d_mil:g}mil) "
            f"on L{stitch_layers} near {location_mil}: ΔL {delta_l_before:.2f}→{delta_l_after:.2f}nH"
        ),
        details={
            "placed_vias": coords,
            "hole_mil": h_mil,
            "via_diam_mil": d_mil,
            "stitch_layers": stitch_layers,
            "copper_verified": True,
            "delta_l_before_nh": round(delta_l_before, 3),
            "delta_l_after_nh": round(delta_l_after, 3),
            "delta_l_reduction_nh": round(max(0.0, delta_l_before - delta_l_after), 3),
            "candidates_evaluated": len(evaluated),
        },
    )


def op_fix_silkscreen_and_dfm(
    tx: HardwareTransactionManager,
    *,
    min_edge_clearance_mil: float = 15.0,
) -> OperatorOutput:
    """Tier 1: Shift silkscreen-on-pad labels off pads & nudge board-edge violating tracks inward."""
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    moved_silks: List[str] = []
    nudged_tracks: List[str] = []

    all_pads = tx.project.all_pads()
    pad_polys_top = [_pad_obstacle(p) for p in all_pads if p.layer_id in (LAYER_TOP, LAYER_MULTI)]
    pad_polys_bot = [_pad_obstacle(p) for p in all_pads if p.layer_id in (LAYER_BOTTOM, LAYER_MULTI)]
    tree_top = STRtree(pad_polys_top) if pad_polys_top else None
    tree_bot = STRtree(pad_polys_bot) if pad_polys_bot else None

    for silk in tx.project.silk_texts.values():
        if silk.locked:
            continue
        ptree = tree_top if silk.layer_id == LAYER_TOP_SILK else tree_bot
        if ptree is None:
            continue
        sb = silk_bbox(silk)
        if len(ptree.query(sb, predicate="intersects")) == 0:
            continue
        # Search 8 directions at increasing radii to clear pads
        best_xy: Optional[Tuple[float, float]] = None
        sb_w = sb.bounds[2] - sb.bounds[0]
        sb_h = sb.bounds[3] - sb.bounds[1]
        for dist in (25.0, 45.0, 70.0, 100.0, 140.0, 200.0):
            for ang in range(0, 360, 45):
                nx = round(silk.x + dist * math.cos(math.radians(ang)), 2)
                ny = round(silk.y + dist * math.sin(math.radians(ang)), 2)
                test_box = box(nx, ny, nx + sb_w, ny + sb_h)
                if len(ptree.query(test_box, predicate="intersects")) == 0:
                    best_xy = (nx, ny)
                    break
            if best_xy:
                break
        if best_xy:
            new_raw = dict(silk.raw)
            new_raw["x"] = best_xy[0]
            new_raw["y"] = best_xy[1]
            records.append((silk.record_type, silk.item_id, new_raw))
            moved_silks.append(silk.text)

    # Nudge board-edge violating tracks inward
    if len(tx.project.board_outline) >= 4:
        bpoly = Polygon(tx.project.board_outline)
        if bpoly.is_valid and bpoly.area > 0:
            minx, miny, maxx, maxy = bpoly.bounds
            for tr in tx.project.tracks.values():
                if tr.locked:
                    continue
                margin = min_edge_clearance_mil + tr.width / 2.0 + 2.0
                nsx = min(max(tr.start_x, minx + margin), maxx - margin)
                nsy = min(max(tr.start_y, miny + margin), maxy - margin)
                nex = min(max(tr.end_x, minx + margin), maxx - margin)
                ney = min(max(tr.end_y, miny + margin), maxy - margin)
                if math.hypot(nsx - tr.start_x, nsy - tr.start_y) > 0.5 or math.hypot(nex - tr.end_x, ney - tr.end_y) > 0.5:
                    records.append(
                        (
                            "LINE",
                            tr.line_id,
                            make_line_payload(
                                net_name=tr.net_name,
                                layer_id=tr.layer_id,
                                start_x=nsx,
                                start_y=nsy,
                                end_x=nex,
                                end_y=ney,
                                width=tr.width,
                                locked=tr.locked,
                                partition_id=tr.partition_id,
                                group_id=tr.group_id,
                                z_index=tr.z_index,
                            ),
                        )
                    )
                    nudged_tracks.append(tr.line_id)

    if not records:
        return OperatorOutput(False, "fix_silkscreen_and_dfm", 0, [], "No movable silkscreen or edge DFM defects found", {})
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="fix_silkscreen_and_dfm",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Cleared {len(moved_silks)} silkscreen-on-pad overlap(s) and nudged {len(nudged_tracks)} edge track(s)",
        details={"moved_silks": moved_silks, "nudged_tracks": nudged_tracks},
    )


def op_relocate_decoupling_cap(
    tx: HardwareTransactionManager,
    *,
    cap_id: str,
    target_ic_pwr_xy: Tuple[float, float],
    target_ic_gnd_xy: Tuple[float, float],
    power_net: str,
    gnd_net: str = "GND",
) -> OperatorOutput:
    """Tier 3: Relocate an unlocked 2-pin decoupling capacitor closer to IC power/GND pins."""
    comp = tx.project.components.get(cap_id)
    if not comp:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], f"Component {cap_id} not found", {})
    locked_des = {d.strip().upper() for d in tx.lock.locked_designators}
    if comp.locked or comp.designator.strip().upper() in locked_des:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], f"Component {comp.designator} is locked", {})

    # Midpoint near IC power & GND pins offset slightly outward
    mx = (target_ic_pwr_xy[0] + target_ic_gnd_xy[0]) / 2.0
    my = (target_ic_pwr_xy[1] + target_ic_gnd_xy[1]) / 2.0
    near_b = (mx - 220.0, my - 220.0, mx + 220.0, my + 220.0)
    # Build foreign obstacle trees separately for power_net and gnd_net (excluding cap's own pads)
    cap_pad_ids = {p.pad_id for p in comp.pads}
    obs_all: List[Polygon] = []
    for tr in tx.project.tracks.values():
        if tr.layer_id == comp.layer_id:
            hw = tr.width * 0.5
            if not (max(tr.start_x, tr.end_x) + hw < near_b[0] or min(tr.start_x, tr.end_x) - hw > near_b[2] or max(tr.start_y, tr.end_y) + hw < near_b[1] or min(tr.start_y, tr.end_y) - hw > near_b[3]):
                obs_all.append(track_polygon(tr))
    for via in tx.project.vias.values():
        if near_b[0] <= via.x <= near_b[2] and near_b[1] <= via.y <= near_b[3]:
            obs_all.append(Point(via.x, via.y).buffer(via.via_diameter * 0.5, quad_segs=6))
    for pad in tx.project.all_pads():
        if pad.pad_id in cap_pad_ids:
            continue
        if pad.layer_id in (comp.layer_id, LAYER_MULTI) and near_b[0] <= pad.x <= near_b[2] and near_b[1] <= pad.y <= near_b[3]:
            obs_all.append(_pad_obstacle(pad))
    obs_tree = STRtree(obs_all) if obs_all else None
    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-20.0) if board_poly and board_poly.is_valid else None

    # Compute exact local pad offsets relative to component origin at current angle
    pad_locals: List[Tuple[str, float, float, float, float, float]] = []
    for p in comp.pads:
        pad_locals.append((p.net_name, p.x - comp.x, p.y - comp.y, p.width, p.height, p.angle))
    if not pad_locals:
        pad_locals = [(power_net, -24.0, 0.0, 26.0, 26.0, 0.0), (gnd_net, 24.0, 0.0, 26.0, 26.0, 0.0)]

    copper = CopperModel(tx.project)
    best_placement: Optional[Tuple[Tuple[float, float], float, List[Tuple[Tuple[float, float], Tuple[float, float]]], List[Tuple[Tuple[float, float], Tuple[float, float]]]]] = None
    for radius in (55.0, 75.0, 95.0, 120.0, 150.0):
        for ang in range(0, 360, 30):
            cx = round(mx + radius * math.cos(math.radians(ang)), 2)
            cy = round(my + radius * math.sin(math.radians(ang)), 2)
            for drot in (0.0, 90.0, 180.0, 270.0):
                rad = math.radians(drot)
                ca, sa = math.cos(rad), math.sin(rad)
                pad_polys_cand: List[Polygon] = []
                cand_pwr_xy: Optional[Tuple[float, float]] = None
                cand_gnd_xy: Optional[Tuple[float, float]] = None
                valid_pos = True
                for idx, (pnet, lx, ly, pw, ph, pang) in enumerate(pad_locals):
                    px = cx + lx * ca - ly * sa
                    py = cy + lx * sa + ly * ca
                    shape = (_pad_obstacle(replace(comp.pads[idx], x=px, y=py, angle=pang + drot))
                             if comp.pads else pad_polygon(px, py, pw, ph, pang + drot))
                    pp = shape.buffer(6.0)
                    if board_safe is not None and not board_safe.contains(pp):
                        valid_pos = False
                        break
                    if obs_tree is not None and len(obs_tree.query(pp, predicate="intersects")) > 0:
                        valid_pos = False
                        break
                    pad_polys_cand.append(pp)
                    if pnet == power_net:
                        cand_pwr_xy = (round(px, 2), round(py, 2))
                    elif pnet.upper() == gnd_net.upper():
                        cand_gnd_xy = (round(px, 2), round(py, 2))
                if not valid_pos:
                    continue
                cand_pwr_xy = cand_pwr_xy or (cx, cy)
                cand_gnd_xy = cand_gnd_xy or (cx, cy)
                # Strictly require BOTH 45-deg A* routes to succeed (never blind straight-line cut!)
                r_pwr = astar_route_45deg(
                    tx.project, net_name=power_net, layer_id=comp.layer_id, copper=copper,
                    start_xy=cand_pwr_xy, end_xy=target_ic_pwr_xy, trace_width_mil=10.0, min_clearance_mil=6.0,
                )
                if not r_pwr.ok or not r_pwr.segments:
                    continue
                r_gnd = astar_route_45deg(
                    tx.project, net_name=gnd_net, layer_id=comp.layer_id, copper=copper,
                    start_xy=cand_gnd_xy, end_xy=target_ic_gnd_xy, trace_width_mil=10.0, min_clearance_mil=6.0,
                )
                if not r_gnd.ok or not r_gnd.segments:
                    continue
                best_placement = ((cx, cy), (comp.angle + drot) % 360.0, r_pwr.segments, r_gnd.segments)
                break
            if best_placement:
                break
        if best_placement:
            break

    if not best_placement:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], f"No collision-free pad pocket + A* route near {target_ic_pwr_xy}", {})

    best_xy, new_angle, pwr_segs, gnd_segs = best_placement

    # Build updated COMPONENT record preserving original attrs
    raw_comp = tx.record_payload("COMPONENT", cap_id)
    if raw_comp is None:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], "Raw component record not found", {})

    raw_comp["x"] = best_xy[0]
    raw_comp["y"] = best_xy[1]
    raw_comp["angle"] = new_angle
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [("COMPONENT", cap_id, raw_comp)]

    for segs, net_n in ((pwr_segs, power_net), (gnd_segs, gnd_net)):
        for p0, p1 in segs:
            records.append(
                (
                    "LINE",
                    new_element_id(),
                    make_line_payload(
                        net_name=net_n,
                        layer_id=comp.layer_id,
                        start_x=p0[0],
                        start_y=p0[1],
                        end_x=p1[0],
                        end_y=p1[1],
                        width=10.0,
                    ),
                )
            )
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="relocate_decoupling_cap",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Relocated {comp.designator} from ({comp.x:.1f},{comp.y:.1f}) to {best_xy} (rot={new_angle}°) with collision-free A* ties",
        details={"cap_designator": comp.designator, "old_xy": (comp.x, comp.y), "new_xy": best_xy, "new_angle": new_angle},
    )


def op_tune_impedance_width(
    tx: HardwareTransactionManager,
    *,
    track_ids: List[str],
    target_width_mil: float,
    min_clearance_mil: float = 5.0,
) -> OperatorOutput:
    """Tier 1: Precisely retune controlled-impedance trace width (widen or narrow) to match JLCPCB stackup."""
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    tuned: Dict[str, Tuple[float, float]] = {}

    # For co-tuned differential pairs, compute per-track local pair pitch cap so fine-pitch
    # fanout stubs do not block main coupled trunk segments from reaching target width
    pair_tracks = [tx.project.tracks[tid] for tid in track_ids if tid in tx.project.tracks and not tx.project.tracks[tid].locked]
    pair_id_set = {tr.line_id for tr in pair_tracks}
    seg_cache = {tr.line_id: LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)]) for tr in pair_tracks}

    for tr in pair_tracks:
        tid = tr.line_id
        sa = seg_cache[tid]
        local_pair_cap = 120.0
        for tb in pair_tracks:
            if tb.net_name != tr.net_name and tb.layer_id == tr.layer_id:
                center_d = sa.distance(seg_cache[tb.line_id])
                if 1.0 < center_d < 80.0:
                    local_pair_cap = min(local_pair_cap, max(4.0, center_d - min_clearance_mil - 0.2))
        max_safe = min(
            _corridor_max_width(tx.project, tr, min_clearance_mil=min_clearance_mil, exclude_track_ids=pair_id_set),
            local_pair_cap,
        )
        new_w = round(max(4.0, min(target_width_mil, max_safe)), 2)
        if abs(new_w - tr.width) < 0.25:
            continue
        records.append(
            (
                "LINE",
                tr.line_id,
                make_line_payload(
                    net_name=tr.net_name,
                    layer_id=tr.layer_id,
                    start_x=tr.start_x,
                    start_y=tr.start_y,
                    end_x=tr.end_x,
                    end_y=tr.end_y,
                    width=new_w,
                    locked=tr.locked,
                    partition_id=tr.partition_id,
                    group_id=tr.group_id,
                    z_index=tr.z_index,
                ),
            )
        )
        tuned[tid] = (tr.width, new_w)

    if not records:
        return OperatorOutput(False, "tune_impedance_width", 0, [], "No impedance tracks eligible or corridor blocked", {})
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="tune_impedance_width",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Tuned impedance width on {len(tuned)} track(s): {tuned}",
        details={"tuned": tuned, "target_width_mil": target_width_mil},
    )


def _route_anchors(copper: CopperModel, tr: TrackModel) -> list[tuple[float, float]]:
    """Retain mid-span T, crossing, pad and via contacts in order along the old line."""
    start, end = copper.track_ends[tr.line_id]
    axis = LineString([start, end])
    idx = next(i for i, item in enumerate(copper.items)
               if item.kind == "TRACK" and item.element_id == tr.line_id)
    anchors = {0.0: start, axis.length: end}
    for other in sorted(copper.neighbors[idx]):
        item = copper.items[other]
        if item.kind == "TRACK":
            target = LineString(copper.track_ends[item.element_id])
        elif item.kind in ("PAD", "VIA"):
            target = Point(item.xy)
        else:
            # A contact to a plane is checked by the graph after rerouting.
            continue
        point, _ = nearest_points(axis, target)
        distance = axis.project(point)
        if 0.1 <= distance <= axis.length - 0.1:
            anchors[distance] = (round(point.x, 4), round(point.y, 4))
    return [anchors[k] for k in sorted(anchors)]


def op_local_astar_reroute(
    tx: HardwareTransactionManager,
    *,
    track_id: str,
    min_clearance_mil: float = 6.5,
    grid_step_mil: float = 10.0,
) -> OperatorOutput:
    """Tier 2: Replace a clearance-violating trace with a collision-free 45-degree A* routed polyline."""
    tr = tx.project.tracks.get(track_id)
    if not tr or tr.locked:
        return OperatorOutput(False, "local_astar_reroute", 0, [], f"Track {track_id} missing or locked", {})

    copper = CopperModel(tx.project)
    anchors = _route_anchors(copper, tr)
    segments = []
    expanded = 0
    for a, b in zip(anchors, anchors[1:]):
        route = astar_route_45deg(
            tx.project, net_name=tr.net_name, layer_id=tr.layer_id,
            start_xy=a, end_xy=b, trace_width_mil=tr.width,
            min_clearance_mil=min_clearance_mil, grid_step_mil=grid_step_mil,
            ignore_track_ids=[tr.line_id], copper=copper,
        )
        if not route.ok or not route.segments:
            return OperatorOutput(False, "local_astar_reroute", 0, [], f"A* reroute failed: {route.reason}", {})
        segments.extend(route.segments)
        expanded += route.nodes_expanded

    # Delete original violating segment via V3 tombstone (inner=None) & append clean 45-deg segments
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [("LINE", tr.line_id, None)]
    new_ids: List[str] = []
    for p0, p1 in segments:
        nid = new_element_id()
        new_ids.append(nid)
        records.append(
            (
                "LINE",
                nid,
                make_line_payload(
                    net_name=tr.net_name,
                    layer_id=tr.layer_id,
                    start_x=p0[0],
                    start_y=p0[1],
                    end_x=p1[0],
                    end_y=p1[1],
                    width=tr.width,
                    locked=False,
                    partition_id=tr.partition_id,
                    group_id=tr.group_id,
                    z_index=tr.z_index,
                ),
            )
        )
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="local_astar_reroute",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"A* rerouted {track_id} into {len(new_ids)} segments through {len(anchors)} anchors",
        details={"replaced_track": track_id, "new_track_ids": new_ids, "nodes_expanded": expanded, "anchors": anchors},
    )


def _shove_track_45deg(
    project: PcbProjectModel,
    blk: TrackModel,
    target_line: LineString,
    target_half_w: float,
    delta_mil: float,
    nx: float,
    ny: float,
    *,
    drc_gap_mil: float = 6.0,
    target_gap_mil: float = 7.0,
    target_is_widened: bool = False,
    exclude_track_ids: Optional[set[str]] = None,
    board_safe: Optional[Polygon] = None,
    extra_obstacles: Optional[List[Polygon]] = None,
) -> Optional[List[Tuple[Tuple[float, float], Tuple[float, float]]]]:
    """Construct a KiCad PNS-style 45-degree 3-segment shoved polyline preserving exact endpoints."""
    blen = blk.length_mil
    if blen < 12.0 or delta_mil <= 0.2:
        return None
    ux = (blk.end_x - blk.start_x) / blen
    uy = (blk.end_y - blk.start_y) / blen

    margin = abs(delta_mil) + blk.width + 35.0
    near_b = (
        min(blk.start_x, blk.end_x) - margin,
        min(blk.start_y, blk.end_y) - margin,
        max(blk.start_x, blk.end_x) + margin,
        max(blk.start_y, blk.end_y) + margin,
    )
    ex = set(exclude_track_ids or set())
    ex.add(blk.line_id)
    foreign_obs = _foreign_obstacles(project, blk.net_name, blk.layer_id, near_bounds=near_b, exclude_track_ids=ex)
    if extra_obstacles:
        foreign_obs.extend(extra_obstacles)
    obs_tree = STRtree(foreign_obs) if foreign_obs else None

    target_env_drc = target_line.buffer(target_half_w, cap_style="round")
    p0 = (round(blk.start_x, 2), round(blk.start_y, 2))
    p3 = (round(blk.end_x, 2), round(blk.end_y, 2))

    # Try exact delta and slight extra clearance bumps with 45-deg chamfer (and steeper fallback)
    for extra_d in (0.0, 4.0, 10.0):
        d = delta_mil + extra_d
        for ch_scale in (1.0, 0.55):
            chamfer = min(d * ch_scale, blen * 0.38)
            if chamfer < 2.0 or blen - 2.0 * chamfer < 4.0:
                continue
            p1 = (round(blk.start_x + ux * chamfer + nx * d, 2), round(blk.start_y + uy * chamfer + ny * d, 2))
            p2 = (round(blk.end_x - ux * chamfer + nx * d, 2), round(blk.end_y - uy * chamfer + ny * d, 2))
            segs = [(p0, p1), (p1, p2), (p2, p3)]

            ok = True
            for seg_idx, (a, b) in enumerate(segs):
                ls = LineString([a, b])
                spoly = ls.buffer(blk.width * 0.5, cap_style="round")
                if board_safe is not None and not board_safe.contains(spoly):
                    ok = False
                    break
                # Check against all other foreign obstacles using manufacturing DRC gap
                if obs_tree is not None:
                    qpoly = ls.buffer(blk.width * 0.5 + drc_gap_mil - 0.15, cap_style="round")
                    if len(obs_tree.query(qpoly, predicate="intersects")) > 0:
                        ok = False
                        break
                # Check against target trace envelope
                dist_to_target = spoly.distance(target_env_drc)
                if target_is_widened:
                    # Widened power corridor requires every shoved segment to clear the widened target
                    if dist_to_target < max(drc_gap_mil, target_gap_mil) - 0.25:
                        ok = False
                        break
                else:
                    # Crosstalk/creepage separation: middle parallel trunk must achieve full target_gap_mil,
                    # while 45-deg entry/exit legs must preserve legal clearance without moving closer.
                    if seg_idx == 1 and dist_to_target < target_gap_mil - 0.25:
                        ok = False
                        break
                    if seg_idx in (0, 2) and dist_to_target < 4.2:
                        ok = False
                        break
            if ok:
                return segs
    return None


def op_push_shove_corridor(
    tx: HardwareTransactionManager,
    *,
    target_track_id: str,
    required_width_mil: Optional[float] = None,
    min_edge_gap_mil: float = 7.0,
    blocker_track_ids: Optional[List[str]] = None,
    max_shove_mil: float = 120.0,
) -> OperatorOutput:
    """Tier 1.5 (KiCad PNS-inspired): Local 45° push-and-shove corridor clearance / crosstalk separation.

    Two modes:
    - Mode A (`required_width_mil` set): Shoves unlocked foreign neighbor tracks outward along their
      normal with 45-degree chamfered jog ends so `target_track_id` can be widened on the same layer
      without breaking endpoint connectivity or triggering DRC.
    - Mode B (`required_width_mil` is None): Keeps `target_track_id` width intact and shoves unlocked
      parallel victim/neighbor track(s) outward to achieve `min_edge_gap_mil` (for NEXT crosstalk 3H
      or IPC-2221B high-voltage clearance).
    """
    target = tx.project.tracks.get(target_track_id)
    if not target:
        return OperatorOutput(False, "push_shove_corridor", 0, [], f"Target track {target_track_id} not found", {})
    if required_width_mil is not None and (target.locked or tx.lock.forbid_trace_widening):
        return OperatorOutput(False, "push_shove_corridor", 0, [], f"Target track {target_track_id} locked or widening forbidden", {})

    target_w = float(required_width_mil) if required_width_mil is not None else target.width
    target_line = LineString([(target.start_x, target.start_y), (target.end_x, target.end_y)])
    if target_line.length < 1.0:
        return OperatorOutput(False, "push_shove_corridor", 0, [], "Target track too short", {})

    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-10.0) if board_poly and board_poly.is_valid else None

    # Identify candidate blocker/victim tracks on the same layer
    env_poly = target_line.buffer(target_w * 0.5 + min_edge_gap_mil + 0.5, cap_style="round")
    candidates: List[TrackModel] = []
    if blocker_track_ids:
        for bid in blocker_track_ids:
            tr = tx.project.tracks.get(bid)
            if tr and tr.line_id != target.line_id and tr.layer_id == target.layer_id and tr.net_name != target.net_name:
                candidates.append(tr)
    else:
        for tr in tx.project.tracks.values():
            if tr.line_id == target.line_id or tr.layer_id != target.layer_id or tr.net_name == target.net_name:
                continue
            if track_polygon(tr).intersects(env_poly):
                candidates.append(tr)

    if not candidates:
        return OperatorOutput(False, "push_shove_corridor", 0, [], "No obstructing neighbor tracks to shove", {})

    # Strictly respect locked tracks (never push locked critical traces)
    locked_blockers = [c.line_id for c in candidates if c.locked]
    if locked_blockers:
        return OperatorOutput(
            False,
            "push_shove_corridor",
            0,
            [],
            f"Blocked by locked track(s): {locked_blockers}",
            {"locked_blockers": locked_blockers},
        )

    # In widening mode, confirm non-track obstacles (pads/vias/holes) allow target_w
    cand_ids = {c.line_id for c in candidates}
    if required_width_mil is not None:
        max_w_after_clear = _corridor_max_width(
            tx.project, target, min_clearance_mil=min_edge_gap_mil, max_cap_mil=max(120.0, target_w), exclude_track_ids=cand_ids
        )
        target_w = round(min(target_w, max_w_after_clear), 2)
        if target_w <= target.width + 1.5:
            return OperatorOutput(
                False,
                "push_shove_corridor",
                0,
                [],
                f"Even after shoving {sorted(cand_ids)}, non-track obstacles cap width at {max_w_after_clear:.1f} mil",
                {},
            )

    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    shoved_info: Dict[str, Any] = {}
    placed_polys: List[Polygon] = []

    tx_len = target.length_mil
    tux = (target.end_x - target.start_x) / tx_len
    tuy = (target.end_y - target.start_y) / tx_len

    for blk in candidates:
        blen = blk.length_mil
        if blen < 12.0:
            return OperatorOutput(False, "push_shove_corridor", 0, [], f"Blocker {blk.line_id} too short to jog", {})
        bux = (blk.end_x - blk.start_x) / blen
        buy = (blk.end_y - blk.start_y) / blen
        # Choose unit normal perpendicular to blocker pointing away from target centerline
        n1x, n1y = -buy, bux
        bmx = 0.5 * (blk.start_x + blk.end_x)
        bmy = 0.5 * (blk.start_y + blk.end_y)
        # Signed distance of blocker midpoint from target centerline
        signed = (bmx - target.start_x) * (-tuy) + (bmy - target.start_y) * tux
        # Vector from nearest point on target to blocker midpoint
        proj = max(0.0, min(tx_len, (bmx - target.start_x) * tux + (bmy - target.start_y) * tuy))
        near_x = target.start_x + proj * tux
        near_y = target.start_y + proj * tuy
        vx, vy = bmx - near_x, bmy - near_y
        if vx * n1x + vy * n1y < 0.0 or (abs(vx * n1x + vy * n1y) < 1e-6 and signed < 0.0):
            nx, ny = -n1x, -n1y
        else:
            nx, ny = n1x, n1y

        cur_center_dist = target_line.distance(LineString([(blk.start_x, blk.start_y), (blk.end_x, blk.end_y)]))
        need_center_dist = 0.5 * (target_w + blk.width) + min_edge_gap_mil + 0.8
        delta = need_center_dist - cur_center_dist
        if delta <= 0.25:
            continue
        if delta > max_shove_mil:
            return OperatorOutput(False, "push_shove_corridor", 0, [], f"Required shove {delta:.1f} mil exceeds limit {max_shove_mil}", {})

        segs = _shove_track_45deg(
            tx.project,
            blk,
            target_line=target_line,
            target_half_w=target_w * 0.5,
            delta_mil=delta,
            nx=nx,
            ny=ny,
            drc_gap_mil=6.0,
            target_gap_mil=min_edge_gap_mil,
            target_is_widened=(required_width_mil is not None),
            exclude_track_ids=cand_ids | {target.line_id},
            board_safe=board_safe,
            extra_obstacles=placed_polys,
        )
        if not segs:
            return OperatorOutput(
                False,
                "push_shove_corridor",
                0,
                [],
                f"Cannot shove blocker {blk.line_id} by {delta:.1f} mil without colliding with surrounding obstacles or board edge",
                {"blocker": blk.line_id, "delta_mil": round(delta, 2)},
            )

        # Tombstone original blocker track & emit 3 clean 45-deg segments preserving endpoints
        records.append(("LINE", blk.line_id, None))
        new_ids: List[str] = []
        for a, b in segs:
            nid = new_element_id()
            new_ids.append(nid)
            records.append(
                (
                    "LINE",
                    nid,
                    make_line_payload(
                        net_name=blk.net_name,
                        layer_id=blk.layer_id,
                        start_x=a[0],
                        start_y=a[1],
                        end_x=b[0],
                        end_y=b[1],
                        width=blk.width,
                        locked=False,
                        partition_id=blk.partition_id,
                        group_id=blk.group_id,
                        z_index=blk.z_index,
                    ),
                )
            )
            placed_polys.append(LineString([a, b]).buffer(blk.width * 0.5, cap_style="round"))
        shoved_info[blk.line_id] = {"delta_mil": round(delta, 2), "new_track_ids": new_ids, "net": blk.net_name}

    if not shoved_info:
        return OperatorOutput(False, "push_shove_corridor", 0, [], "Tracks already meet target corridor/separation", {})

    if required_width_mil is not None:
        records.append(
            (
                "LINE",
                target.line_id,
                make_line_payload(
                    net_name=target.net_name,
                    layer_id=target.layer_id,
                    start_x=target.start_x,
                    start_y=target.start_y,
                    end_x=target.end_x,
                    end_y=target.end_y,
                    width=target_w,
                    locked=target.locked,
                    partition_id=target.partition_id,
                    group_id=target.group_id,
                    z_index=target.z_index,
                ),
            )
        )

    lines = tx.append_records(records)
    mode_desc = (
        f"widened {target.line_id} ({target.width}->{target_w} mil)"
        if required_width_mil is not None
        else f"separated from {target.line_id} to >= {min_edge_gap_mil:.1f} mil gap"
    )
    return OperatorOutput(
        ok=True,
        operator="push_shove_corridor",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"PNS shoved {len(shoved_info)} neighbor track(s) with 45° jogs and {mode_desc}",
        details={
            "target_track_id": target.line_id,
            "new_target_width_mil": target_w,
            "shoved_tracks": shoved_info,
            "min_edge_gap_mil": min_edge_gap_mil,
        },
    )
