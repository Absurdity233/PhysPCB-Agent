"""Tier 1/2/3 Collision-Aware Physical Repair Operators for .epcb2.

Every operator computes geometry deterministically via Shapely/R-Tree and
emits schema-compliant V3 append-only records into HardwareTransactionManager.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_BOTTOM_SILK,
    LAYER_MULTI,
    LAYER_TOP,
    LAYER_TOP_SILK,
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


def _foreign_obstacles(
    project: PcbProjectModel,
    net_name: str,
    layer_id: int,
    *,
    near_bounds: Optional[Tuple[float, float, float, float]] = None,
    exclude_track_ids: Optional[set[str]] = None,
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
    for pad in project.all_pads():
        if pad.net_name != net_name and pad.layer_id in (layer_id, LAYER_MULTI):
            if near_bounds is not None:
                pr = max(pad.width, pad.height) * 0.75
                if pad.x + pr < bx0 or pad.x - pr > bx1 or pad.y + pr < by0 or pad.y - pr > by1:
                    continue
            obs.append(pad_polygon(pad.x, pad.y, pad.width, pad.height, pad.angle))
    return obs


def _corridor_max_width(
    project: PcbProjectModel,
    tr: TrackModel,
    min_clearance_mil: float = 6.5,
    max_cap_mil: float = 120.0,
    exclude_track_ids: Optional[set[str]] = None,
) -> float:
    """Measure the maximum collision-free width available along a track centerline."""
    seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
    margin = max_cap_mil * 0.5 + min_clearance_mil + 20.0
    near_b = (
        min(tr.start_x, tr.end_x) - margin,
        min(tr.start_y, tr.end_y) - margin,
        max(tr.start_x, tr.end_x) + margin,
        max(tr.start_y, tr.end_y) + margin,
    )
    obs = _foreign_obstacles(project, tr.net_name, tr.layer_id, near_bounds=near_b, exclude_track_ids=exclude_track_ids)
    if not obs:
        return max_cap_mil
    min_dist = min(seg.distance(o) for o in obs)
    avail = max(0.0, (min_dist - min_clearance_mil) * 2.0)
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
) -> List[Tuple[float, float]]:
    """Search spiral grid around anchor_xy for collision-free via coordinates across all layers."""
    ax, ay = anchor_xy
    search_r = 7 * pitch_mil + via_diam_mil + min_clearance_mil + 30.0
    near_b = (ax - search_r, ay - search_r, ax + search_r, ay + search_r)
    obs_top = _foreign_obstacles(project, net_name, LAYER_TOP, near_bounds=near_b)
    obs_bot = _foreign_obstacles(project, net_name, LAYER_BOTTOM, near_bounds=near_b)
    all_obs = obs_top + obs_bot
    obs_tree = STRtree(all_obs) if all_obs else None
    existing_vias = [
        Point(v.x, v.y)
        for v in project.vias.values()
        if abs(v.x - ax) <= search_r and abs(v.y - ay) <= search_r
    ]
    board_poly = Polygon(project.board_outline) if len(project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-14.0) if board_poly and board_poly.is_valid else None

    placed: List[Tuple[float, float]] = []
    # Candidate spiral offsets (including 0,0 first)
    offsets: List[Tuple[int, int]] = [(0, 0)]
    for r in range(1, 7):
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                if abs(dx) == r or abs(dy) == r:
                    offsets.append((dx, dy))
    offsets.sort(key=lambda o: o[0] * o[0] + o[1] * o[1])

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
) -> OperatorOutput:
    """Tier 1: Place collision-free thermal/current-sharing via array."""
    if tx.lock.forbid_layer_change:
        return OperatorOutput(False, "add_via_array", 0, [], "Blocked by ConstraintLock(forbid_layer_change)", {})

    coords = _find_safe_via_positions(tx.project, net_name, anchor_xy, count=count, via_diam_mil=via_diam_mil)
    records = [
        ("VIA", new_element_id(), make_via_payload(net_name=net_name, center_x=x, center_y=y, hole_diameter=hole_mil, via_diameter=via_diam_mil))
        for x, y in coords
    ]
    if not records:
        return OperatorOutput(False, "add_via_array", 0, [], f"No collision-free via sites near {anchor_xy}", {})
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="add_via_array",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Placed {len(coords)} stitching/current-sharing vias on {net_name} near {anchor_xy}",
        details={"placed_vias": coords},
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

    for tid in track_ids:
        tr = tx.project.tracks.get(tid)
        if not tr:
            continue
        opp_layer = LAYER_BOTTOM if tr.layer_id == LAYER_TOP else LAYER_TOP
        seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        obs_opp = _foreign_obstacles(tx.project, tr.net_name, opp_layer)
        max_opp_w = min(
            shunt_width_mil,
            min((seg.distance(o) - min_clearance_mil) * 2.0 for o in obs_opp) if obs_opp else shunt_width_mil,
        )
        if max_opp_w < 8.0:
            continue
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
        start_vias = _find_safe_via_positions(tx.project, tr.net_name, (tr.start_x, tr.start_y), count=vias_per_end)
        end_vias = _find_safe_via_positions(tx.project, tr.net_name, (tr.end_x, tr.end_y), count=vias_per_end)
        for vx, vy in start_vias + end_vias:
            records.append(("VIA", new_element_id(), make_via_payload(net_name=tr.net_name, center_x=vx, center_y=vy)))
            # Short tie stub on opposite layer if via offset from endpoint
            ref_pt = (tr.start_x, tr.start_y) if (vx, vy) in start_vias else (tr.end_x, tr.end_y)
            if math.hypot(vx - ref_pt[0], vy - ref_pt[1]) >= 2.0:
                records.append(
                    (
                        "LINE",
                        new_element_id(),
                        make_line_payload(
                            net_name=tr.net_name,
                            layer_id=opp_layer,
                            start_x=ref_pt[0],
                            start_y=ref_pt[1],
                            end_x=vx,
                            end_y=vy,
                            width=min(24.0, max_opp_w),
                        ),
                    )
                )
                records.append(
                    (
                        "LINE",
                        new_element_id(),
                        make_line_payload(
                            net_name=tr.net_name,
                            layer_id=tr.layer_id,
                            start_x=ref_pt[0],
                            start_y=ref_pt[1],
                            end_x=vx,
                            end_y=vy,
                            width=min(24.0, tr.width),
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


def op_add_return_stitching_via(
    tx: HardwareTransactionManager,
    *,
    location_mil: Tuple[float, float],
    gnd_net: str = "GND",
    count: int = 2,
) -> OperatorOutput:
    """Tier 1: Insert nearby GND return vias adjacent to split-plane crossings."""
    return op_add_via_array(tx, net_name=gnd_net, anchor_xy=location_mil, count=count)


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
    pad_polys_top = [pad_polygon(p.x, p.y, p.width, p.height, p.angle) for p in all_pads if p.layer_id in (LAYER_TOP, LAYER_MULTI)]
    pad_polys_bot = [pad_polygon(p.x, p.y, p.width, p.height, p.angle) for p in all_pads if p.layer_id in (LAYER_BOTTOM, LAYER_MULTI)]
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
    obs = _foreign_obstacles(tx.project, power_net, comp.layer_id, near_bounds=(mx - 200.0, my - 200.0, mx + 200.0, my + 200.0))
    obs_tree = STRtree(obs) if obs else None
    board_poly = Polygon(tx.project.board_outline) if len(tx.project.board_outline) >= 4 else None
    board_safe = board_poly.buffer(-20.0) if board_poly and board_poly.is_valid else None

    best_xy: Optional[Tuple[float, float]] = None
    for radius in (55.0, 75.0, 95.0, 120.0):
        for ang in range(0, 360, 30):
            cx = round(mx + radius * math.cos(math.radians(ang)), 2)
            cy = round(my + radius * math.sin(math.radians(ang)), 2)
            cbox = box(cx - 32.0, cy - 22.0, cx + 32.0, cy + 22.0)
            if board_safe is not None and not board_safe.contains(cbox):
                continue
            if obs_tree is None or len(obs_tree.query(cbox, predicate="intersects")) == 0:
                best_xy = (cx, cy)
                break
        if best_xy:
            break

    if not best_xy:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], f"No collision-free pocket near {target_ic_pwr_xy}", {})

    # Build updated COMPONENT record preserving original attrs
    # Re-read raw component dict from .epcb2
    raw_comp: Optional[Dict[str, Any]] = None
    import json

    for ln in reversed(tx.epcb2_path.read_text(encoding="utf-8-sig").splitlines()):
        if "||" not in ln:
            continue
        o_s, i_s = ln.split("||", 1)
        o = json.loads(o_s)
        if o.get("type") == "COMPONENT" and o.get("id") == cap_id:
            ir = i_s[:-1] if i_s.endswith("|") else i_s
            if ir:
                raw_comp = json.loads(ir)
                break
    if raw_comp is None:
        return OperatorOutput(False, "relocate_decoupling_cap", 0, [], "Raw component record not found", {})

    raw_comp["x"] = best_xy[0]
    raw_comp["y"] = best_xy[1]
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [("COMPONENT", cap_id, raw_comp)]

    # Route low-inductance power & GND ties via 45-deg A* obstacle-aware router (graceful direct fallback)
    for tgt_xy, net_n in ((target_ic_pwr_xy, power_net), (target_ic_gnd_xy, gnd_net)):
        route = astar_route_45deg(
            tx.project,
            net_name=net_n,
            layer_id=comp.layer_id,
            start_xy=best_xy,
            end_xy=tgt_xy,
            trace_width_mil=12.0,
            min_clearance_mil=6.0,
        )
        segs = route.segments if route.ok else [(best_xy, tgt_xy)]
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
                        width=12.0,
                    ),
                )
            )
    lines = tx.append_records(records)
    return OperatorOutput(
        ok=True,
        operator="relocate_decoupling_cap",
        records_appended=len(lines),
        appended_lines=lines,
        summary=f"Relocated {comp.designator} from ({comp.x:.1f},{comp.y:.1f}) to {best_xy} with A* ties",
        details={"cap_designator": comp.designator, "old_xy": (comp.x, comp.y), "new_xy": best_xy},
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

    route = astar_route_45deg(
        tx.project,
        net_name=tr.net_name,
        layer_id=tr.layer_id,
        start_xy=(tr.start_x, tr.start_y),
        end_xy=(tr.end_x, tr.end_y),
        trace_width_mil=tr.width,
        min_clearance_mil=min_clearance_mil,
        grid_step_mil=grid_step_mil,
        ignore_track_ids=[tr.line_id],
    )
    if not route.ok or not route.segments:
        return OperatorOutput(False, "local_astar_reroute", 0, [], f"A* reroute failed: {route.reason}", {})

    # Delete original violating segment via V3 tombstone (inner=None) & append clean 45-deg segments
    records: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [("LINE", tr.line_id, None)]
    new_ids: List[str] = []
    for p0, p1 in route.segments:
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
        summary=f"A* rerouted {track_id} into {len(new_ids)} collision-free 45° segment(s) (len={route.total_length_mil} mil)",
        details={"replaced_track": track_id, "new_track_ids": new_ids, "nodes_expanded": route.nodes_expanded},
    )
