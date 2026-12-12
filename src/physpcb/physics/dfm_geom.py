"""Engine 3: JLCPCB Manufacturing DFM & Shapely STRtree Spatial Geometry Kernel."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from shapely.affinity import rotate as shapely_rotate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_BOTTOM_SILK,
    LAYER_MULTI,
    LAYER_TOP,
    LAYER_TOP_SILK,
    MIL_TO_MM,
    PcbProjectModel,
    PhysicsFinding,
    SilkTextModel,
    TrackModel,
)


@dataclass
class DfmReport:
    total_violations: int
    clearance_violations: int
    edge_violations: int
    silk_on_pad_violations: int
    acid_trap_violations: int
    findings: List[PhysicsFinding] = field(default_factory=list)


def silk_bbox(silk: SilkTextModel) -> Polygon:
    """Approximate bounding rectangle of silkscreen text in mil."""
    w = max(len(silk.text) * silk.font_size * 0.62, silk.font_size * 0.7)
    h = max(silk.font_size, 25.0)
    if int(round(silk.angle)) % 180 == 90:
        w, h = h, w
    return box(silk.x, silk.y, silk.x + w, silk.y + h)


def track_polygon(tr: TrackModel) -> Polygon:
    return LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)]).buffer(tr.width / 2.0, cap_style=1)


_HV_NET_RE = re.compile(r"(?:^|[_+-])(24|36|48|60|110|220|230|380|400)V\b|(?:^|_)(HV|AC_L|AC_N|MAINS|BUS_HV)", re.IGNORECASE)


def ipc2221_min_clearance_mil(net_a: str, net_b: str, base_clearance_mil: float = 5.0) -> Tuple[float, float]:
    """IPC-2221B Table 6-1 external coated electrical spacing [mil] by peak voltage domain."""
    peak_v = 0.0
    for net in (net_a, net_b):
        if not net:
            continue
        m = _HV_NET_RE.search(net)
        if m:
            if m.group(1):
                peak_v = max(peak_v, float(m.group(1)))
            else:
                peak_v = max(peak_v, 250.0)
    if peak_v <= 15.0:
        return base_clearance_mil, peak_v
    if peak_v <= 30.0:
        return max(base_clearance_mil, 6.0), peak_v
    if peak_v <= 50.0:
        return max(base_clearance_mil, 10.0), peak_v
    if peak_v <= 100.0:
        return max(base_clearance_mil, 16.0), peak_v
    if peak_v <= 170.0:
        return max(base_clearance_mil, 32.0), peak_v
    if peak_v <= 250.0:
        return max(base_clearance_mil, 50.0), peak_v
    return max(base_clearance_mil, 100.0), peak_v


def pad_polygon(x: float, y: float, w: float, h: float, angle_deg: float = 0.0) -> Polygon:
    rect = box(x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
    if abs(angle_deg % 180.0) > 0.1:
        return shapely_rotate(rect, angle_deg, origin=(x, y))
    return rect


def analyze_dfm_geometry(
    project: PcbProjectModel,
    *,
    min_clearance_mil: float = 5.0,
    min_edge_clearance_mil: float = 12.0,
    min_trace_width_mil: float = 5.0,
) -> DfmReport:
    """Run JLCPCB-aligned geometric DFM & clearance checks using STRtree."""
    findings: List[PhysicsFinding] = []
    clearance_cnt = 0
    edge_cnt = 0
    silk_cnt = 0
    acid_cnt = 0

    all_pads = project.all_pads()
    tracks = list(project.tracks.values())
    vias = list(project.vias.values())

    # 1. Minimum trace width & cross-net clearance (tracks vs tracks / vias / pads on same copper layer)
    copper_items: List[Tuple[str, str, int, Polygon, Tuple[float, float]]] = []
    track_polys_map: Dict[str, Polygon] = {}
    pad_top_entries: List[Tuple[Any, Polygon]] = []
    pad_bot_entries: List[Tuple[Any, Polygon]] = []

    for tr in tracks:
        if tr.width < min_trace_width_mil:
            clearance_cnt += 1
            findings.append(
                PhysicsFinding(
                    finding_id=f"DFM_W_{tr.line_id[:8]}",
                    engine="DFM_GEOM",
                    severity="HIGH",
                    code="TRACE_WIDTH_BELOW_MIN",
                    title=f"走线 {tr.line_id[:8]} 线宽 {tr.width:.1f}mil 低于嘉立创工艺下限 {min_trace_width_mil:.1f}mil",
                    net_name=tr.net_name,
                    target_ids=[tr.line_id],
                    location_mil=(tr.start_x, tr.start_y),
                    measured_value=tr.width,
                    limit_value=min_trace_width_mil,
                    unit="mil",
                    evidence=f"Track width {tr.width:.2f}mil < {min_trace_width_mil:.2f}mil",
                    recommended_ops=["widen_trace_in_corridor"],
                )
            )
        tp = track_polygon(tr)
        track_polys_map[tr.line_id] = tp
        copper_items.append((tr.line_id, tr.net_name, tr.layer_id, tp, (tr.start_x, tr.start_y)))

    for via in vias:
        vp = Point(via.x, via.y).buffer(via.via_diameter / 2.0, quad_segs=6)
        copper_items.append((via.via_id, via.net_name, LAYER_MULTI, vp, (via.x, via.y)))

    for pad in all_pads:
        pp = pad_polygon(pad.x, pad.y, pad.width, pad.height, pad.angle)
        copper_items.append((pad.pad_id, pad.net_name, pad.layer_id, pp, (pad.x, pad.y)))
        if pad.layer_id in (LAYER_TOP, LAYER_MULTI):
            pad_top_entries.append((pad, pp))
        if pad.layer_id in (LAYER_BOTTOM, LAYER_MULTI):
            pad_bot_entries.append((pad, pp))

    if copper_items:
        geoms = [item[3] for item in copper_items]
        tree = STRtree(geoms)
        seen_pairs = set()
        for i, (id_a, net_a, layer_a, geom_a, loc_a) in enumerate(copper_items):
            minx, miny, maxx, maxy = geom_a.bounds
            req_search = ipc2221_min_clearance_mil(net_a, "", min_clearance_mil)[0]
            query_box = box(minx - req_search, miny - req_search, maxx + req_search, maxy + req_search)
            candidates = tree.query(query_box)
            for j in candidates:
                j = int(j)
                if j <= i:
                    continue
                id_b, net_b, layer_b, geom_b, _ = copper_items[j]
                if net_a and net_b and net_a == net_b:
                    continue
                # Ignore same-component adjacent unnamed pads
                if ":" in id_a and ":" in id_b and id_a.split(":")[0] == id_b.split(":")[0]:
                    continue
                # Must share at least one copper layer
                if layer_a != LAYER_MULTI and layer_b != LAYER_MULTI and layer_a != layer_b:
                    continue
                req_clr_mil, hv_v = ipc2221_min_clearance_mil(net_a, net_b, min_clearance_mil)
                dist_mil = geom_a.distance(geom_b)
                if dist_mil < req_clr_mil - 1e-3:
                    pair_key = tuple(sorted((id_a, id_b)))
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)
                    clearance_cnt += 1
                    is_hv = req_clr_mil > min_clearance_mil + 0.1
                    findings.append(
                        PhysicsFinding(
                            finding_id=f"DFM_{'HV' if is_hv else 'CLR'}_{clearance_cnt:03d}",
                            engine="DFM_GEOM",
                            severity="CRITICAL" if (dist_mil < 0.5 or is_hv) else "HIGH",
                            code="HV_CREEPAGE_VIOLATION" if is_hv else "CLEARANCE_VIOLATION",
                            title=(
                                f"IPC-2221B 高压安规间距违例({hv_v:.0f}V)：{net_a or id_a[:6]} 与 {net_b or id_b[:6]} 仅 {dist_mil:.1f}mil < {req_clr_mil:.0f}mil"
                                if is_hv
                                else f"异网间距违例：{net_a or id_a[:6]} 与 {net_b or id_b[:6]} 仅 {dist_mil:.1f}mil"
                            ),
                            net_name=net_a or net_b,
                            target_ids=[id_a, id_b],
                            location_mil=loc_a,
                            measured_value=round(dist_mil, 2),
                            limit_value=req_clr_mil,
                            unit="mil",
                            evidence=f"Distance={dist_mil:.2f}mil ({dist_mil*MIL_TO_MM:.3f}mm) < {req_clr_mil:.1f}mil ({'IPC-2221B ' + str(int(hv_v)) + 'V' if is_hv else 'JLCPCB'}) between {id_a} and {id_b}",
                            recommended_ops=["push_shove_corridor", "local_astar_reroute"],
                        )
                    )

    # 2. Board-edge clearance check
    if len(project.board_outline) >= 4:
        board_poly = Polygon(project.board_outline)
        if board_poly.is_valid and board_poly.area > 0:
            edge_ring = board_poly.exterior
            b_minx, b_miny, b_maxx, b_maxy = board_poly.bounds
            safe_inner = box(
                b_minx + min_edge_clearance_mil + 1.0,
                b_miny + min_edge_clearance_mil + 1.0,
                b_maxx - min_edge_clearance_mil - 1.0,
                b_maxy - min_edge_clearance_mil - 1.0,
            )
            is_rect_board = abs(board_poly.area - box(b_minx, b_miny, b_maxx, b_maxy).area) < 1.0
            for tr in tracks:
                tp = track_polys_map[tr.line_id]
                if is_rect_board:
                    tx0, ty0, tx1, ty1 = tp.bounds
                    if tx0 >= safe_inner.bounds[0] and ty0 >= safe_inner.bounds[1] and tx1 <= safe_inner.bounds[2] and ty1 <= safe_inner.bounds[3]:
                        continue
                d_edge = tp.distance(edge_ring) if board_poly.contains(tp) else 0.0
                if d_edge < min_edge_clearance_mil - 1e-3:
                    edge_cnt += 1
                    findings.append(
                        PhysicsFinding(
                            finding_id=f"DFM_EDGE_{tr.line_id[:8]}",
                            engine="DFM_GEOM",
                            severity="HIGH",
                            code="BOARD_EDGE_VIOLATION",
                            title=f"走线 {tr.line_id[:8]} 距板边仅 {d_edge:.1f}mil（嘉立创要求 ≥ {min_edge_clearance_mil:.0f}mil）",
                            net_name=tr.net_name,
                            target_ids=[tr.line_id],
                            location_mil=(tr.start_x, tr.start_y),
                            measured_value=round(d_edge, 2),
                            limit_value=min_edge_clearance_mil,
                            unit="mil",
                            evidence=f"Track {tr.line_id} edge clearance={d_edge:.2f}mil < {min_edge_clearance_mil:.1f}mil",
                            recommended_ops=["fix_silkscreen_and_dfm"],
                        )
                    )

    # 3. Silkscreen-on-Pad check (STRtree accelerated for 300+ component boards)
    top_pad_tree = STRtree([pp for _, pp in pad_top_entries]) if pad_top_entries else None
    bot_pad_tree = STRtree([pp for _, pp in pad_bot_entries]) if pad_bot_entries else None
    for silk in project.silk_texts.values():
        sbox = silk_bbox(silk)
        is_top_silk = silk.layer_id == LAYER_TOP_SILK
        target_copper = LAYER_TOP if is_top_silk else LAYER_BOTTOM
        ptree = top_pad_tree if is_top_silk else bot_pad_tree
        pentries = pad_top_entries if is_top_silk else pad_bot_entries
        if ptree is None:
            continue
        for hit_idx in ptree.query(sbox, predicate="intersects"):
            pad, pp = pentries[int(hit_idx)]
            silk_cnt += 1
            findings.append(
                PhysicsFinding(
                    finding_id=f"DFM_SILK_{silk.item_id[:8]}",
                    engine="DFM_GEOM",
                    severity="MEDIUM",
                    code="SILKSCREEN_ON_PAD",
                    title=f"丝印 '{silk.text}' 压覆焊盘 {pad.designator}.{pad.num}",
                    net_name=pad.net_name,
                    target_ids=[silk.item_id, pad.pad_id],
                    location_mil=(silk.x, silk.y),
                    measured_value=round(sbox.intersection(pp).area, 2),
                    limit_value=0.0,
                    unit="mil²",
                    evidence=f"Silkscreen {silk.item_id} ('{silk.text}') overlaps pad {pad.pad_id} on L{target_copper}",
                    recommended_ops=["fix_silkscreen_and_dfm"],
                )
            )
            break

    # 4. Acute acid-trap angle check (< 45 deg between connected same-net tracks)
    by_endpoint: Dict[Tuple[int, str, int, int], List[Tuple[TrackModel, Tuple[float, float]]]] = {}
    for tr in tracks:
        vx, vy = tr.end_x - tr.start_x, tr.end_y - tr.start_y
        k1 = (tr.layer_id, tr.net_name, round(tr.start_x), round(tr.start_y))
        k2 = (tr.layer_id, tr.net_name, round(tr.end_x), round(tr.end_y))
        by_endpoint.setdefault(k1, []).append((tr, (vx, vy)))
        by_endpoint.setdefault(k2, []).append((tr, (-vx, -vy)))

    for (_, net_n, px, py), entries in by_endpoint.items():
        if len(entries) < 2:
            continue
        for idx_a in range(len(entries)):
            for idx_b in range(idx_a + 1, len(entries)):
                ta, (ax, ay) = entries[idx_a]
                tb, (bx, by) = entries[idx_b]
                la, lb = math.hypot(ax, ay), math.hypot(bx, by)
                if la < 1.0 or lb < 1.0:
                    continue
                cos_t = max(-1.0, min(1.0, (ax * bx + ay * by) / (la * lb)))
                ang_deg = math.degrees(math.acos(cos_t))
                if 2.0 < ang_deg < 45.0:
                    acid_cnt += 1
                    findings.append(
                        PhysicsFinding(
                            finding_id=f"DFM_ACID_{acid_cnt:03d}",
                            engine="DFM_GEOM",
                            severity="MEDIUM",
                            code="ACUTE_ACID_TRAP",
                            title=f"锐角酸角风险：网络 {net_n} 在 ({px},{py}) 夹角仅 {ang_deg:.1f}°",
                            net_name=net_n,
                            target_ids=[ta.line_id, tb.line_id],
                            location_mil=(float(px), float(py)),
                            measured_value=round(ang_deg, 1),
                            limit_value=45.0,
                            unit="deg",
                            evidence=f"Tracks {ta.line_id} & {tb.line_id} meet at acute angle {ang_deg:.1f} deg < 45 deg",
                            recommended_ops=["fix_silkscreen_and_dfm"],
                        )
                    )

    return DfmReport(
        total_violations=len(findings),
        clearance_violations=clearance_cnt,
        edge_violations=edge_cnt,
        silk_on_pad_violations=silk_cnt,
        acid_trap_violations=acid_cnt,
        findings=findings,
    )
