"""Engine 3: JLCPCB Manufacturing DFM & Shapely STRtree Spatial Geometry Kernel."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from shapely.affinity import rotate as shapely_rotate
from shapely.geometry import Polygon, box
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from physpcb.copper import CopperModel, track_shape
from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_TOP,
    LAYER_TOP_SILK,
    MIL_TO_MM,
    PadModel,
    PcbProjectModel,
    PhysicsFinding,
    SilkTextModel,
    TrackModel,
)


MIN_TRACE_WIDTH_MIL = 5.0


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
    return track_shape(tr)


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
    copper: CopperModel | None = None,
    min_clearance_mil: float = 5.0,
    min_edge_clearance_mil: float = 12.0,
    min_trace_width_mil: float = MIN_TRACE_WIDTH_MIL,
) -> DfmReport:
    """Run JLCPCB-aligned geometric DFM & clearance checks using STRtree."""
    findings: List[PhysicsFinding] = []
    clearance_cnt = 0
    edge_cnt = 0
    silk_cnt = 0
    acid_cnt = 0

    copper = copper if copper is not None else CopperModel(project)
    tracks = sorted(project.tracks.values(), key=lambda tr: tr.line_id)
    pad_by_id = {pad.pad_id: pad for pad in project.all_pads()}
    pad_top_entries: List[Tuple[PadModel, Polygon]] = []
    pad_bot_entries: List[Tuple[PadModel, Polygon]] = []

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

    # Each pair is queried by its higher-voltage side. Equal radii are
    # interchangeable. Compare only real copper on the same physical layer.
    items = copper.items
    radii = {net: ipc2221_min_clearance_mil(net, "", min_clearance_mil)[0] for net in {item.net_name for item in items}}
    worst: Dict[Tuple[str, str], Tuple[float, int, int]] = {}
    for i, a in enumerate(items):
        if a.kind == "PAD":
            pad = pad_by_id[a.element_id]
            if a.layer_id == LAYER_TOP:
                pad_top_entries.append((pad, a.shape))
            elif a.layer_id == LAYER_BOTTOM:
                pad_bot_entries.append((pad, a.shape))

        radius = radii[a.net_name]
        x0, y0, x1, y1 = a.shape.bounds
        query_box = box(x0 - radius, y0 - radius, x1 + radius, y1 + radius)
        for j in copper.query(a.layer_id, query_box):
            b = items[j]
            if (radius, i) <= (radii[b.net_name], j):
                continue
            if a.net_name and a.net_name == b.net_name:
                continue
            if a.kind == b.kind == "PAD" and not (a.net_name and b.net_name):
                owner = pad_by_id[a.element_id].component_id
                if owner and owner == pad_by_id[b.element_id].component_id:
                    continue
            distance = a.shape.distance(b.shape)
            if distance >= radius - 1e-3:
                continue
            # A via has an annulus on every contacted layer and a pour can
            # contain many islands. Keep the tightest clearance per pair.
            left, right = (i, j) if a.element_id <= b.element_id else (j, i)
            key = items[left].element_id, items[right].element_id
            if key not in worst or distance < worst[key][0]:
                worst[key] = distance, left, right

    for (id_a, id_b), (dist_mil, i, j) in sorted(worst.items()):
        a, b = items[i], items[j]
        net_a, net_b = a.net_name, b.net_name
        req_clr_mil, hv_v = ipc2221_min_clearance_mil(net_a, net_b, min_clearance_mil)
        clearance_cnt += 1
        is_hv = req_clr_mil > min_clearance_mil + 0.1
        loc, _ = nearest_points(a.shape, b.shape)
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
                location_mil=(round(loc.x, 4), round(loc.y, 4)),
                measured_value=round(dist_mil, 2),
                limit_value=req_clr_mil,
                unit="mil",
                evidence=(
                    f"L{a.layer_id} distance={dist_mil:.2f}mil ({dist_mil*MIL_TO_MM:.3f}mm) < "
                    f"{req_clr_mil:.1f}mil between {a.kind} {id_a} and {b.kind} {id_b}"
                ),
                recommended_ops=["push_shove_corridor", "local_astar_reroute"],
            )
        )

    # 2. Board-edge clearance check
    if len(project.board_outline) >= 4:
        board_poly = Polygon(project.board_outline)
        if board_poly.is_valid and board_poly.area > 0:
            by_id: Dict[str, Tuple[float, int]] = {}
            for i, item in enumerate(items):
                if item.kind not in ("TRACK", "FILL", "POUR"):
                    continue
                dist = item.shape.distance(board_poly.exterior) if board_poly.contains(item.shape) else 0.0
                if dist >= min_edge_clearance_mil - 1e-3:
                    continue
                if item.element_id not in by_id or dist < by_id[item.element_id][0]:
                    by_id[item.element_id] = dist, i
            for item_id, (d_edge, i) in sorted(by_id.items()):
                item = items[i]
                loc, _ = nearest_points(item.shape, board_poly.exterior)
                edge_cnt += 1
                findings.append(
                    PhysicsFinding(
                        finding_id=f"DFM_EDGE_{item_id[:8]}",
                        engine="DFM_GEOM",
                        severity="HIGH",
                        code="BOARD_EDGE_VIOLATION",
                        title=f"{item.kind} {item_id[:8]} 距板边仅 {d_edge:.1f}mil（要求 ≥ {min_edge_clearance_mil:.1f}mil）",
                        net_name=item.net_name,
                        target_ids=[item_id],
                        location_mil=(round(loc.x, 4), round(loc.y, 4)),
                        measured_value=round(d_edge, 2),
                        limit_value=min_edge_clearance_mil,
                        unit="mil",
                        evidence=f"{item.kind} {item_id} edge clearance={d_edge:.2f}mil < {min_edge_clearance_mil:.1f}mil",
                        recommended_ops=["fix_silkscreen_and_dfm"] if item.kind == "TRACK" else [],
                    )
                )

    # 3. Silkscreen-on-Pad check (STRtree accelerated for 300+ component boards)
    top_pad_tree = STRtree([pp for _, pp in pad_top_entries]) if pad_top_entries else None
    bot_pad_tree = STRtree([pp for _, pp in pad_bot_entries]) if pad_bot_entries else None
    for silk in sorted(project.silk_texts.values(), key=lambda silk: silk.item_id):
        sbox = silk_bbox(silk)
        is_top_silk = silk.layer_id == LAYER_TOP_SILK
        target_copper = LAYER_TOP if is_top_silk else LAYER_BOTTOM
        ptree = top_pad_tree if is_top_silk else bot_pad_tree
        pentries = pad_top_entries if is_top_silk else pad_bot_entries
        if ptree is None:
            continue
        hits = ptree.query(sbox, predicate="intersects")
        for hit_idx in sorted(hits, key=lambda i: pentries[i][0].pad_id):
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
                if 2.0 < ang_deg < 45.0 - 0.05:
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
