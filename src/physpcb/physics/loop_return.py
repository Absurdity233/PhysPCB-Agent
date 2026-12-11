"""Engine 2: Decoupling Loop Inductance (A_loop) & Split-Plane Return Path Analyzer."""

from __future__ import annotations

import heapq
import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
from shapely import contains_xy as shapely_contains_xy
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import unary_union

from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_MULTI,
    LAYER_TOP,
    MIL_TO_MM,
    ComponentModel,
    PadModel,
    PcbProjectModel,
    PhysicsFinding,
)

POWER_NET_RE = re.compile(r"^(vcc|vdd|vdda|vbus|vbat|vin|pvdd|avdd|dvdd|\+?3v3|\+?5v|\+?12v|\+?24v)", re.IGNORECASE)
GND_NET_RE = re.compile(r"^(gnd|agnd|dgnd|pgnd|vss)$", re.IGNORECASE)
CRITICAL_SIG_RE = re.compile(r"(clk|sck|sw|pwm|usb|dp|dm|can|tx|rx|mosi|miso|sda|scl|hs)", re.IGNORECASE)


@dataclass
class DecouplingLoopMetric:
    cap_id: str
    cap_designator: str
    ic_designator: str
    power_net: str
    distance_mm: float
    loop_area_mm2: float
    est_inductance_nh: float
    cap_xy: Tuple[float, float]
    ic_power_pad_xy: Tuple[float, float]
    ic_gnd_pad_xy: Tuple[float, float]


@dataclass
class FloatingGndIsland:
    island_id: str
    layer_id: int
    area_mm2: float
    centroid_mil: Tuple[float, float]
    connected_via_count: int
    gnd_pad_count: int


@dataclass
class GeodesicReturnMetric:
    track_id: str
    net_name: str
    sig_layer: int
    ref_layer: int
    direct_len_mm: float
    geodesic_len_mm: float
    detour_ratio: float
    extra_inductance_nh: float
    disconnected_planes: bool
    path_mil: List[Tuple[float, float]] = field(default_factory=list)


@dataclass
class LoopReturnReport:
    decoupling_loops: List[DecouplingLoopMetric] = field(default_factory=list)
    avg_loop_area_mm2: float = 0.0
    split_crossing_count: int = 0
    floating_gnd_islands: List[FloatingGndIsland] = field(default_factory=list)
    geodesic_detours: List[GeodesicReturnMetric] = field(default_factory=list)
    return_path_svg: str = ""
    findings: List[PhysicsFinding] = field(default_factory=list)


def _is_power_net(net: str) -> bool:
    return bool(POWER_NET_RE.search(net or ""))


def _is_gnd_net(net: str) -> bool:
    return bool(GND_NET_RE.search(net or ""))


def _is_decoupling_cap(comp: ComponentModel) -> bool:
    if not comp.designator.upper().startswith("C"):
        return False
    nets = {p.net_name for p in comp.pads if p.net_name}
    has_pwr = any(_is_power_net(n) for n in nets)
    has_gnd = any(_is_gnd_net(n) for n in nets)
    return len(comp.pads) == 2 and has_pwr and has_gnd


def _is_ic(comp: ComponentModel) -> bool:
    des = comp.designator.upper()
    return des.startswith(("U", "IC")) or len(comp.pads) >= 4


def analyze_loop_and_return(
    project: PcbProjectModel,
    *,
    max_decoupling_dist_mm: float = 4.0,
    max_loop_area_mm2: float = 18.0,
    max_return_via_dist_mm: float = 3.0,
) -> LoopReturnReport:
    """Compute physical decoupling loop areas and high-speed split-plane crossings."""
    ics = [c for c in project.components.values() if _is_ic(c)]
    caps = [c for c in project.components.values() if _is_decoupling_cap(c)]

    loops: List[DecouplingLoopMetric] = []
    findings: List[PhysicsFinding] = []

    for cap in caps:
        pwr_pad = next((p for p in cap.pads if _is_power_net(p.net_name)), None)
        gnd_pad = next((p for p in cap.pads if _is_gnd_net(p.net_name)), None)
        if not pwr_pad or not gnd_pad:
            continue

        # Pair with nearest IC sharing the exact same power net
        best_ic: Optional[ComponentModel] = None
        best_ic_pwr: Optional[PadModel] = None
        best_ic_gnd: Optional[PadModel] = None
        best_dist_mil = 1e18

        for ic in ics:
            ic_pwrs = [p for p in ic.pads if p.net_name == pwr_pad.net_name]
            ic_gnds = [p for p in ic.pads if _is_gnd_net(p.net_name)]
            if not ic_pwrs or not ic_gnds:
                continue
            for ip in ic_pwrs:
                d = math.hypot(ip.x - pwr_pad.x, ip.y - pwr_pad.y)
                if d < best_dist_mil:
                    best_dist_mil = d
                    best_ic = ic
                    best_ic_pwr = ip
                    best_ic_gnd = min(ic_gnds, key=lambda gp: math.hypot(gp.x - gnd_pad.x, gp.y - gnd_pad.y))

        if not best_ic or not best_ic_pwr or not best_ic_gnd:
            continue

        dist_mm = best_dist_mil * MIL_TO_MM
        # Build physical return polygon: IC_PWR -> CAP_PWR -> CAP_GND -> IC_GND
        pts = [
            (best_ic_pwr.x * MIL_TO_MM, best_ic_pwr.y * MIL_TO_MM),
            (pwr_pad.x * MIL_TO_MM, pwr_pad.y * MIL_TO_MM),
            (gnd_pad.x * MIL_TO_MM, gnd_pad.y * MIL_TO_MM),
            (best_ic_gnd.x * MIL_TO_MM, best_ic_gnd.y * MIL_TO_MM),
        ]
        poly = Polygon(pts).convex_hull
        # Even collinear long paths enclose effective loop width (~trace separation ~1.0mm)
        loop_area_mm2 = max(poly.area, dist_mm * 1.1)
        # First-order rectangular loop inductance estimate (~1.0 nH/mm perimeter factor)
        est_l_nh = round(1.25 * math.sqrt(loop_area_mm2) * 2.2, 2)

        metric = DecouplingLoopMetric(
            cap_id=cap.comp_id,
            cap_designator=cap.designator,
            ic_designator=best_ic.designator,
            power_net=pwr_pad.net_name,
            distance_mm=round(dist_mm, 2),
            loop_area_mm2=round(loop_area_mm2, 2),
            est_inductance_nh=est_l_nh,
            cap_xy=(cap.x, cap.y),
            ic_power_pad_xy=(best_ic_pwr.x, best_ic_pwr.y),
            ic_gnd_pad_xy=(best_ic_gnd.x, best_ic_gnd.y),
        )
        loops.append(metric)

        if dist_mm > max_decoupling_dist_mm or loop_area_mm2 > max_loop_area_mm2:
            findings.append(
                PhysicsFinding(
                    finding_id=f"LOOP_{cap.designator}",
                    engine="LOOP_RETURN",
                    severity="HIGH" if loop_area_mm2 > max_loop_area_mm2 * 1.8 else "MEDIUM",
                    code="DECOUPLING_LOOP_TOO_LARGE",
                    title=f"去耦电容 {cap.designator} 远离 {best_ic.designator}（距离 {dist_mm:.1f}mm，环路面积 {loop_area_mm2:.1f}mm²）",
                    net_name=pwr_pad.net_name,
                    target_ids=[cap.comp_id],
                    location_mil=(cap.x, cap.y),
                    measured_value=round(loop_area_mm2, 2),
                    limit_value=max_loop_area_mm2,
                    unit="mm²",
                    evidence=(
                        f"{cap.designator}({cap.value}) to {best_ic.designator} pin {best_ic_pwr.num}({pwr_pad.net_name}): "
                        f"dist={dist_mm:.2f}mm, A_loop={loop_area_mm2:.2f}mm^2, L_est~{est_l_nh:.1f}nH"
                    ),
                    recommended_ops=["relocate_decoupling_cap"],
                )
            )

    # Split-plane crossing check for critical signals against reference GND pours on adjacent layer
    gnd_polys_by_layer: Dict[int, List[Polygon]] = {}
    for pour in project.pours.values():
        if _is_gnd_net(pour.net_name):
            filled_valid: List[Polygon] = []
            for ring in pour.filled_polygons:
                if len(ring) >= 4:
                    p = Polygon(ring)
                    if not p.is_valid:
                        p = p.buffer(0)
                    if not p.is_empty and p.area > 10.0:
                        filled_valid.append(p)
            outline_valid: List[Polygon] = []
            for ring in pour.outline_polygons:
                if len(ring) >= 4:
                    p = Polygon(ring)
                    if not p.is_valid:
                        p = p.buffer(0)
                    if not p.is_empty and p.area > 10.0:
                        outline_valid.append(p)
            max_f = max((g.area for g in filled_valid), default=0.0)
            max_o = max((g.area for g in outline_valid), default=0.0)
            # If POURED outer ring was arc-segmented/missing (max filled << outline), use the true pour outline
            chosen = filled_valid if (filled_valid and (max_o == 0.0 or max_f >= max_o * 0.25)) else outline_valid
            for g in chosen:
                gnd_polys_by_layer.setdefault(pour.layer_id, []).append(g)

    gnd_union_by_layer = {lid: unary_union(plist) for lid, plist in gnd_polys_by_layer.items() if plist}
    gnd_vias = [v for v in project.vias.values() if _is_gnd_net(v.net_name)]

    # 3D via-stitched GND plane connectivity -> detect truly floating dead-copper GND islands
    floating_islands = _detect_3d_floating_gnd_islands(project, gnd_union_by_layer, gnd_vias)
    for isl in floating_islands:
        findings.append(
            PhysicsFinding(
                finding_id=f"GND_ISL_{isl.island_id}",
                engine="LOOP_RETURN",
                severity="HIGH" if isl.gnd_pad_count > 0 or isl.area_mm2 >= 60.0 else "MEDIUM",
                code="GND_FLOATING_ISLAND",
                title=f"3D 悬空地平面孤岛：L{isl.layer_id} 面积 {isl.area_mm2:.1f}mm² 无缝合过孔连回主 GND",
                net_name="GND",
                target_ids=[isl.island_id],
                location_mil=isl.centroid_mil,
                measured_value=round(isl.area_mm2, 2),
                limit_value=15.0,
                unit="mm²",
                evidence=(
                    f"3D via-stitched GND graph: copper island on L{isl.layer_id} ({isl.area_mm2:.1f}mm², "
                    f"pads={isl.gnd_pad_count}, stitched_vias={isl.connected_via_count}) is electrically isolated from main GND"
                ),
                recommended_ops=["add_return_stitching_via"],
            )
        )

    # Build true physical copper stackup order: [Top(1), Inner1(15), Inner2(16), ..., Bottom(2)]
    inner_layers = sorted(
        {p.layer_id for p in project.pours.values() if p.layer_id >= 15}
        | {t.layer_id for t in project.tracks.values() if t.layer_id >= 15}
    )
    stack_order = [LAYER_TOP] + inner_layers + [LAYER_BOTTOM]

    def _nearest_ref_gnd_layer(sig_layer: int) -> Optional[int]:
        if not gnd_union_by_layer:
            return None
        if sig_layer in stack_order:
            idx = stack_order.index(sig_layer)
            candidates = [lid for lid in gnd_union_by_layer if lid != sig_layer and lid in stack_order]
            if candidates:
                return min(candidates, key=lambda lid: abs(stack_order.index(lid) - idx))
        fallback = LAYER_BOTTOM if sig_layer == LAYER_TOP else LAYER_TOP
        return fallback if fallback in gnd_union_by_layer else None

    split_count = 0
    geodesic_detours: List[GeodesicReturnMetric] = []
    for tr in project.tracks.values():
        if not CRITICAL_SIG_RE.search(tr.net_name or ""):
            continue
        ref_layer = _nearest_ref_gnd_layer(tr.layer_id)
        ref_copper = gnd_union_by_layer.get(ref_layer) if ref_layer is not None else None
        if ref_copper is None:
            continue
        seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        uncovered = seg.difference(ref_copper)
        uncovered_len_mm = uncovered.length * MIL_TO_MM
        if uncovered_len_mm >= 1.5:
            # Check if a nearby stitching GND via exists near the crossing midpoint
            mid = uncovered.interpolate(0.5, normalized=True)
            min_via_mm = min(
                (math.hypot(v.x - mid.x, v.y - mid.y) * MIL_TO_MM for v in gnd_vias),
                default=999.0,
            )
            if min_via_mm > max_return_via_dist_mm:
                split_count += 1
                gdet = _compute_geodesic_return_detour(
                    tr_id=tr.line_id,
                    net_name=tr.net_name,
                    sig_layer=tr.layer_id,
                    ref_layer=ref_layer,
                    start_xy=(tr.start_x, tr.start_y),
                    end_xy=(tr.end_x, tr.end_y),
                    ref_copper=ref_copper,
                )
                if gdet is not None:
                    geodesic_detours.append(gdet)
                det_txt = (
                    f"; 8-neighbor geodesic return detour={gdet.geodesic_len_mm:.1f}mm "
                    f"({gdet.detour_ratio:.2f}x, +{gdet.extra_inductance_nh:.1f}nH)"
                    if (gdet and not gdet.disconnected_planes)
                    else ("; reference planes completely disconnected!" if gdet else "")
                )
                findings.append(
                    PhysicsFinding(
                        finding_id=f"SPLIT_{tr.line_id[:8]}",
                        engine="LOOP_RETURN",
                        severity="HIGH",
                        code="SPLIT_PLANE_CROSSING",
                        title=f"关键信号 {tr.net_name} 跨参考地分割槽 {uncovered_len_mm:.1f}mm 且缺少近端回流过孔",
                        net_name=tr.net_name,
                        target_ids=[tr.line_id],
                        location_mil=(round(mid.x, 2), round(mid.y, 2)),
                        measured_value=round(uncovered_len_mm, 2),
                        limit_value=1.5,
                        unit="mm",
                        evidence=(
                            f"Track {tr.line_id} on L{tr.layer_id} crosses {uncovered_len_mm:.2f}mm gap in L{ref_layer} GND pour; "
                            f"nearest GND return via is {min_via_mm:.1f}mm away (limit {max_return_via_dist_mm:.1f}mm){det_txt}"
                        ),
                        recommended_ops=["add_return_stitching_via"],
                    )
                )

    avg_area = round(sum(m.loop_area_mm2 for m in loops) / len(loops), 2) if loops else 0.0
    ret_svg = _render_return_path_svg(project, gnd_union_by_layer, floating_islands, geodesic_detours) if (floating_islands or geodesic_detours) else ""
    return LoopReturnReport(
        decoupling_loops=loops,
        avg_loop_area_mm2=avg_area,
        split_crossing_count=split_count,
        floating_gnd_islands=floating_islands,
        geodesic_detours=geodesic_detours,
        return_path_svg=ret_svg,
        findings=findings,
    )


def _extract_polygons(geom: object) -> List[Polygon]:
    if isinstance(geom, Polygon):
        return [geom] if not geom.is_empty else []
    if isinstance(geom, MultiPolygon):
        return [g for g in geom.geoms if isinstance(g, Polygon) and not g.is_empty]
    geoms = getattr(geom, "geoms", None)
    if geoms is not None:
        return [g for g in geoms if isinstance(g, Polygon) and not g.is_empty]
    return []


def _detect_3d_floating_gnd_islands(
    project: PcbProjectModel,
    gnd_union_by_layer: Dict[int, object],
    gnd_vias: List[object],
    *,
    min_island_area_mm2: float = 15.0,
) -> List[FloatingGndIsland]:
    """Build 3D via/through-pad stitched GND copper connectivity graph and find isolated floating islands."""
    nodes: List[Tuple[int, Polygon, float]] = []  # (layer_id, poly, area_mm2)
    for lid, geom in sorted(gnd_union_by_layer.items()):
        for poly in _extract_polygons(geom):
            area_mm2 = poly.area * (MIL_TO_MM ** 2)
            if area_mm2 >= 5.0:
                nodes.append((lid, poly, area_mm2))

    n = len(nodes)
    if n <= 1:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    via_touch_counts = [0] * n
    pad_touch_counts = [0] * n

    # 1. Through-hole GND vias stitch all copper islands they touch across all layers
    for v in gnd_vias:
        pt = Point(v.x, v.y)
        touched = [idx for idx, (_, poly, _) in enumerate(nodes) if poly.distance(pt) <= 22.0]
        for idx in touched:
            via_touch_counts[idx] += 1
        for k in range(1, len(touched)):
            union(touched[0], touched[k])

    # 2. GND pads (multi-layer pads stitch across layers; single-layer pads count ground pins)
    for pad in project.all_pads():
        if not _is_gnd_net(pad.net_name):
            continue
        pt = Point(pad.x, pad.y)
        touched = []
        for idx, (lid, poly, _) in enumerate(nodes):
            if pad.layer_id in (lid, LAYER_MULTI) and poly.distance(pt) <= 22.0:
                pad_touch_counts[idx] += 1
                touched.append(idx)
        if pad.layer_id == LAYER_MULTI and len(touched) >= 2:
            for k in range(1, len(touched)):
                union(touched[0], touched[k])

    # 3. Same-layer GND tracks bridging two copper islands
    for tr in project.tracks.values():
        if not _is_gnd_net(tr.net_name):
            continue
        p0, p1 = Point(tr.start_x, tr.start_y), Point(tr.end_x, tr.end_y)
        hit0 = [idx for idx, (lid, poly, _) in enumerate(nodes) if lid == tr.layer_id and poly.distance(p0) <= 18.0]
        hit1 = [idx for idx, (lid, poly, _) in enumerate(nodes) if lid == tr.layer_id and poly.distance(p1) <= 18.0]
        if hit0 and hit1:
            union(hit0[0], hit1[0])

    # Identify main GND connected component (most GND pads, tie-break by total area)
    comp_stats: Dict[int, Tuple[int, float]] = {}
    for idx, (_, _, area_mm2) in enumerate(nodes):
        r = find(idx)
        p_cnt, a_tot = comp_stats.get(r, (0, 0.0))
        comp_stats[r] = (p_cnt + pad_touch_counts[idx], a_tot + area_mm2)
    main_root = max(comp_stats, key=lambda r: (comp_stats[r][0], comp_stats[r][1]))

    floating: List[FloatingGndIsland] = []
    for idx, (lid, poly, area_mm2) in enumerate(nodes):
        if find(idx) == main_root:
            continue
        if area_mm2 >= min_island_area_mm2 or pad_touch_counts[idx] > 0:
            c = poly.representative_point()
            floating.append(
                FloatingGndIsland(
                    island_id=f"L{lid}_{idx}",
                    layer_id=lid,
                    area_mm2=round(area_mm2, 2),
                    centroid_mil=(round(c.x, 2), round(c.y, 2)),
                    connected_via_count=via_touch_counts[idx],
                    gnd_pad_count=pad_touch_counts[idx],
                )
            )
    floating.sort(key=lambda x: x.area_mm2, reverse=True)
    return floating


def _compute_geodesic_return_detour(
    *,
    tr_id: str,
    net_name: str,
    sig_layer: int,
    ref_layer: int,
    start_xy: Tuple[float, float],
    end_xy: Tuple[float, float],
    ref_copper: object,
    grid_n: int = 38,
) -> Optional[GeodesicReturnMetric]:
    """Compute exact 8-neighbor shortest geodesic return path around a split-plane slot on ref_copper."""
    direct_mil = math.hypot(end_xy[0] - start_xy[0], end_xy[1] - start_xy[1])
    if direct_mil < 10.0:
        return None
    direct_mm = direct_mil * MIL_TO_MM

    bminx, bminy, bmaxx, bmaxy = getattr(ref_copper, "bounds", (0.0, 0.0, 0.0, 0.0))
    if bmaxx <= bminx or bmaxy <= bminy:
        return None
    # Use full reference copper bounding box (capped safely on huge boards) so deep C-slots are never clipped
    pad = max(direct_mil * 2.0, 500.0)
    x0 = max(bminx, min(start_xy[0], end_xy[0]) - pad)
    x1 = min(bmaxx, max(start_xy[0], end_xy[0]) + pad)
    y0 = max(bminy, min(start_xy[1], end_xy[1]) - pad)
    y1 = min(bmaxy, max(start_xy[1], end_xy[1]) + pad)
    if x1 <= x0 + 5.0 or y1 <= y0 + 5.0:
        return None

    step = max((x1 - x0) / grid_n, (y1 - y0) / grid_n, 8.0)
    xs = np.arange(x0 + step * 0.5, x1, step)
    ys = np.arange(y0 + step * 0.5, y1, step)
    nx, ny = len(xs), len(ys)
    if nx < 3 or ny < 3:
        return None

    xx, yy = np.meshgrid(xs, ys)
    mask = np.asarray(shapely_contains_xy(ref_copper, xx, yy), dtype=bool)
    ys_a, xs_a = np.nonzero(mask)
    if len(ys_a) < 4:
        return None

    def nearest_copper(xy: Tuple[float, float]) -> Tuple[int, int]:
        d2 = (xs[xs_a] - xy[0]) ** 2 + (ys[ys_a] - xy[1]) ** 2
        best = int(np.argmin(d2))
        return int(ys_a[best]), int(xs_a[best])

    src = nearest_copper(start_xy)
    dst = nearest_copper(end_xy)

    # 8-neighbor Dijkstra on valid reference-plane copper cells
    pq: List[Tuple[float, int, int]] = [(0.0, src[0], src[1])]
    dist: Dict[Tuple[int, int], float] = {src: 0.0}
    prev: Dict[Tuple[int, int], Tuple[int, int]] = {}
    nbrs = (
        (-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
        (-1, -1, 1.41421356), (-1, 1, 1.41421356), (1, -1, 1.41421356), (1, 1, 1.41421356),
    )

    found = False
    while pq:
        d_cur, cy, cx = heapq.heappop(pq)
        if d_cur > dist.get((cy, cx), 1e18):
            continue
        if (cy, cx) == dst:
            found = True
            break
        for dy, dx, cost in nbrs:
            ny_i, nx_i = cy + dy, cx + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx and mask[ny_i, nx_i]:
                nd = d_cur + cost * step
                if nd < dist.get((ny_i, nx_i), 1e18):
                    dist[(ny_i, nx_i)] = nd
                    prev[(ny_i, nx_i)] = (cy, cx)
                    heapq.heappush(pq, (nd, ny_i, nx_i))

    if not found:
        return GeodesicReturnMetric(
            track_id=tr_id,
            net_name=net_name,
            sig_layer=sig_layer,
            ref_layer=ref_layer,
            direct_len_mm=round(direct_mm, 2),
            geodesic_len_mm=999.0,
            detour_ratio=99.0,
            extra_inductance_nh=99.0,
            disconnected_planes=True,
            path_mil=[],
        )

    # Backtrack grid coordinates
    path: List[Tuple[float, float]] = []
    cur = dst
    while True:
        path.append((round(float(xs[cur[1]]), 1), round(float(ys[cur[0]]), 1)))
        if cur == src:
            break
        cur = prev[cur]
    path.reverse()

    geo_mm = max(dist[dst] * MIL_TO_MM, direct_mm)
    detour_ratio = geo_mm / max(direct_mm, 0.1)
    # First-order return-detour inductance (~0.85 nH per extra mm of uncoupled return loop)
    extra_l = max(0.0, (geo_mm - direct_mm) * 0.85)
    return GeodesicReturnMetric(
        track_id=tr_id,
        net_name=net_name,
        sig_layer=sig_layer,
        ref_layer=ref_layer,
        direct_len_mm=round(direct_mm, 2),
        geodesic_len_mm=round(geo_mm, 2),
        detour_ratio=round(detour_ratio, 2),
        extra_inductance_nh=round(extra_l, 2),
        disconnected_planes=False,
        path_mil=path,
    )


def _render_return_path_svg(
    project: PcbProjectModel,
    gnd_union_by_layer: Dict[int, object],
    floating_islands: List[FloatingGndIsland],
    detours: List[GeodesicReturnMetric],
) -> str:
    """Render 3D GND islands + 8-neighbor geodesic split-plane return path overlay SVG."""
    all_pts: List[Tuple[float, float]] = list(project.board_outline)
    for g in gnd_union_by_layer.values():
        b = getattr(g, "bounds", None)
        if b and len(b) == 4:
            all_pts.extend([(b[0], b[1]), (b[2], b[3])])
    if not all_pts:
        return ""
    minx = min(p[0] for p in all_pts) - 25.0
    maxx = max(p[0] for p in all_pts) + 25.0
    miny = min(p[1] for p in all_pts) - 25.0
    maxy = max(p[1] for p in all_pts) + 25.0
    w, h = 720, 340
    pl, pt, pr, pb = 28, 36, 20, 26
    pw, ph = w - pl - pr, h - pt - pb
    scale = min(pw / max(maxx - minx, 1.0), ph / max(maxy - miny, 1.0))

    def sx(x: float) -> float:
        return pl + (x - minx) * scale

    def sy(y: float) -> float:
        return pt + (maxy - y) * scale

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="23" fill="#f8fafc" font-size="12.5" font-weight="600">'
        f'3D 地平面缝合孤岛 ({len(floating_islands)} 处) 与 8 邻域测地回流绕行 ({len(detours)} 条)</text>',
    ]
    # Draw reference GND pours
    for lid, geom in sorted(gnd_union_by_layer.items()):
        for poly in _extract_polygons(geom):
            pts_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(poly.exterior.coords)[::2])
            parts.append(f'<polygon points="{pts_str}" fill="#064e3b" fill-opacity="0.45" stroke="#10b981" stroke-width="0.9"/>')
            for hole in poly.interiors:
                h_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(hole.coords)[::2])
                parts.append(f'<polygon points="{h_str}" fill="#0f172a" stroke="#475569" stroke-width="0.7" stroke-dasharray="3,2"/>')

    # Highlight floating islands
    for isl in floating_islands[:6]:
        cx, cy = sx(isl.centroid_mil[0]), sy(isl.centroid_mil[1])
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="12" fill="none" stroke="#ef4444" stroke-width="2" stroke-dasharray="4,2"/>')
        parts.append(f'<text x="{cx+14:.1f}" y="{cy+4:.1f}" fill="#fca5a5" font-size="10" font-weight="600">悬空孤岛 L{isl.layer_id} ({isl.area_mm2:.0f}mm²)</text>')

    # Overlay signal traces & 8-neighbor geodesic return detour paths
    for det in detours[:5]:
        tr = project.tracks.get(det.track_id)
        if tr:
            parts.append(
                f'<line x1="{sx(tr.start_x):.1f}" y1="{sy(tr.start_y):.1f}" x2="{sx(tr.end_x):.1f}" y2="{sy(tr.end_y):.1f}" '
                'stroke="#38bdf8" stroke-width="2.5"/>'
            )
        if det.path_mil:
            p_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in det.path_mil)
            parts.append(f'<polyline points="{p_str}" fill="none" stroke="#facc15" stroke-width="2.0" stroke-dasharray="6,3"/>')
            mid_p = det.path_mil[len(det.path_mil) // 2]
            parts.append(
                f'<text x="{sx(mid_p[0])+6:.1f}" y="{sy(mid_p[1])-5:.1f}" fill="#fde047" font-size="10" font-weight="600">'
                f'{det.net_name} 测地回流 {det.geodesic_len_mm:.1f}mm ({det.detour_ratio:.1f}×, +{det.extra_inductance_nh:.1f}nH)</text>'
            )

    parts.append("</svg>")
    return "".join(parts)
