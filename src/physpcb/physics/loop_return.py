"""Engine 2: Decoupling Loop Inductance (A_loop) & Split-Plane Return Path Analyzer."""

from __future__ import annotations

import heapq
import hashlib
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from html import escape
from typing import Dict, List, Optional, Tuple

import numpy as np
from shapely import contains_xy as shapely_contains_xy, covers, linestrings
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from physpcb.copper import CopperModel, solid_components
from physpcb.models import (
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
    net_name: str = "GND"


@dataclass
class GeodesicReturnMetric:
    track_id: str
    net_name: str
    sig_layer: int
    ref_layer: int
    direct_len_mm: float
    geodesic_len_mm: Optional[float]
    detour_ratio: Optional[float]
    extra_inductance_nh: Optional[float]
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
    copper: CopperModel | None = None,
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

    copper = copper if copper is not None else CopperModel(project)
    planes, stitches, floating_islands = _ground_planes(copper)
    for issue in copper.unverified:
        if _is_gnd_net(issue.split(" ", 1)[0]):
            findings.append(
                PhysicsFinding(
                    finding_id=f"GND_UNVERIFIED_{issue}",
                    engine="LOOP_RETURN",
                    severity="MEDIUM",
                    code="GND_GEOMETRY_UNVERIFIED",
                    title=f"参考地铜形状未验证，已排除 {issue}",
                    net_name=issue.split(" ", 1)[0],
                    evidence=f"Missing physical copper geometry for {issue}",
                )
            )

    for isl in floating_islands:
        findings.append(
            PhysicsFinding(
                finding_id=f"GND_ISL_{isl.island_id}",
                engine="LOOP_RETURN",
                severity="HIGH" if isl.gnd_pad_count > 0 or isl.area_mm2 >= 60.0 else "MEDIUM",
                code="GND_FLOATING_ISLAND",
                title=f"3D 悬空地平面孤岛：L{isl.layer_id} 面积 {isl.area_mm2:.1f}mm² 未连回主 {isl.net_name}",
                net_name=isl.net_name,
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

    layer_rank = {layer: rank for rank, layer in enumerate(copper.layers)}
    split_count = 0
    geodesic_detours: List[GeodesicReturnMetric] = []
    for tr in sorted(project.tracks.values(), key=lambda track: track.line_id):
        if not CRITICAL_SIG_RE.search(tr.net_name or ""):
            continue
        candidates = [layer for layer in planes if layer != tr.layer_id]
        if not candidates:
            continue
        ref_layer = min(candidates, key=lambda lid: (abs(layer_rank[lid] - layer_rank[tr.layer_id]), lid))
        seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        # Separate ground domains must not accidentally cover each other's voids.
        refs = planes[ref_layer]
        ref_net = max(sorted(refs), key=lambda net: seg.intersection(refs[net]).length) if len(refs) > 1 else next(iter(refs))
        ref_copper = refs[ref_net]
        uncovered = seg.difference(ref_copper)
        uncovered_len_mm = uncovered.length * MIL_TO_MM
        if uncovered_len_mm >= 1.5:
            # Check if a nearby stitching GND via exists near the crossing midpoint
            mid = uncovered.interpolate(0.5, normalized=True)
            min_via_mm = min(
                (math.hypot(x - mid.x, y - mid.y) * MIL_TO_MM for x, y in stitches.get((ref_layer, ref_net), ())),
                default=None,
            )
            if min_via_mm is None or min_via_mm > max_return_via_dist_mm:
                via_info = (
                    f"nearest {ref_net} return via is {min_via_mm:.1f}mm away (limit {max_return_via_dist_mm:.1f}mm)"
                    if min_via_mm is not None else f"no verified {ref_net} return via"
                )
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
                    else ("; no verified path across the reference plane" if gdet else "")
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
                            f"Track {tr.line_id} on L{tr.layer_id} crosses {uncovered_len_mm:.2f}mm gap in L{ref_layer} "
                            f"{ref_net} plane; {via_info}{det_txt}"
                        ),
                        recommended_ops=["add_return_stitching_via"],
                    )
                )

    avg_area = round(sum(m.loop_area_mm2 for m in loops) / len(loops), 2) if loops else 0.0
    ret_svg = ""
    if floating_islands or geodesic_detours:
        visible: Dict[int, List[BaseGeometry]] = defaultdict(list)
        for item in copper.items:
            if item.kind in ("POUR", "FILL") and _is_gnd_net(item.net_name):
                visible[item.layer_id].append(item.shape)
        ret_svg = _render_return_path_svg(project, {lid: unary_union(group) for lid, group in visible.items()},
                                          floating_islands, geodesic_detours)
    return LoopReturnReport(
        decoupling_loops=loops,
        avg_loop_area_mm2=avg_area,
        split_crossing_count=split_count,
        floating_gnd_islands=floating_islands,
        geodesic_detours=geodesic_detours,
        return_path_svg=ret_svg,
        findings=findings,
    )


def _ground_planes(
    copper: CopperModel, *, min_island_area_mm2: float = 15.0,
) -> Tuple[
    Dict[int, Dict[str, BaseGeometry]],
    Dict[Tuple[int, str], List[Tuple[float, float]]],
    List[FloatingGndIsland],
]:
    """Use the same electrical components as the topology guard, preserving separate ground nets."""
    groups = defaultdict(lambda: defaultdict(list))
    pads = defaultdict(set)
    # A return via needs copper on at least two layers, not just its own other annuli.
    via_layers = defaultdict(set)
    for i, item in enumerate(copper.items):
        if not _is_gnd_net(item.net_name):
            continue
        component = copper.components[i]
        if item.kind in ("FILL", "POUR"):
            groups[item.net_name][component].append(i)
        elif item.kind == "PAD":
            pads[component].add(item.element_id)
        elif item.kind == "VIA" and any(
            copper.items[n].layer_id == item.layer_id and copper.items[n].kind != "VIA" for n in copper.neighbors[i]
        ):
            via_layers[item.element_id].add(item.layer_id)

    refs: Dict[int, Dict[str, BaseGeometry]] = defaultdict(dict)
    stitches = defaultdict(list)
    floating = []
    for net, components in sorted(groups.items()):
        regions = {}
        for root, indices in components.items():
            by_layer = defaultdict(list)
            for i in indices:
                item = copper.items[i]
                by_layer[item.layer_id].append(item.shape)
            regions[root] = {lid: unary_union(polys) for lid, polys in by_layer.items()}
        main = max(components, key=lambda root: (len(pads[root]), sum(g.area for g in regions[root].values())))
        for lid, geom in regions[main].items():
            refs[lid][net] = geom
        for root in sorted(components):
            if root == main:
                for i in components[root]:
                    for j in copper.neighbors[i]:
                        contact = copper.items[j]
                        if contact.kind == "VIA" and len(via_layers[contact.element_id]) >= 2:
                            stitches[contact.layer_id, net].append(contact.xy)
                continue
            for lid, geom in sorted(regions[root].items()):
                for poly in solid_components(geom):
                    area = poly.area * MIL_TO_MM ** 2
                    if area < min_island_area_mm2 and not pads[root]:
                        continue
                    contacts = [
                        copper.items[j] for j in copper.query(lid, poly)
                        if copper.components[j] == root and copper.items[j].kind in ("PAD", "VIA")
                        and poly.relate_pattern(copper.items[j].shape, "2********")
                    ]
                    pad_count = sum(p.kind == "PAD" for p in contacts)
                    if area < min_island_area_mm2 and not pad_count:
                        continue
                    point = poly.representative_point()
                    geometry_id = hashlib.sha256(poly.normalize().wkb).hexdigest()[:16]
                    floating.append(
                        FloatingGndIsland(
                            island_id=f"{net}_L{lid}_{geometry_id}",
                            layer_id=lid,
                            area_mm2=round(area, 2),
                            centroid_mil=(round(point.x, 2), round(point.y, 2)),
                            connected_via_count=sum(p.kind == "VIA" for p in contacts),
                            gnd_pad_count=pad_count,
                            net_name=net,
                        )
                    )
    floating.sort(key=lambda island: island.area_mm2, reverse=True)
    return refs, stitches, floating


def _compute_geodesic_return_detour(
    *,
    tr_id: str,
    net_name: str,
    sig_layer: int,
    ref_layer: int,
    start_xy: Tuple[float, float],
    end_xy: Tuple[float, float],
    ref_copper: BaseGeometry,
    grid_n: int = 38,
) -> Optional[GeodesicReturnMetric]:
    """Compute a grid-constrained 8-neighbor path with every edge covered by copper."""
    direct_mil = math.hypot(end_xy[0] - start_xy[0], end_xy[1] - start_xy[1])
    if direct_mil < 10.0:
        return None
    direct_mm = direct_mil * MIL_TO_MM

    def no_path() -> GeodesicReturnMetric:
        return GeodesicReturnMetric(
            track_id=tr_id, net_name=net_name, sig_layer=sig_layer, ref_layer=ref_layer,
            direct_len_mm=round(direct_mm, 2), geodesic_len_mm=None, detour_ratio=None,
            extra_inductance_nh=None, disconnected_planes=True,
        )

    # A signal endpoint over a cutout cannot be projected onto another island.
    islands = [
        poly for poly in solid_components(ref_copper)
        if poly.covers(Point(start_xy)) and poly.covers(Point(end_xy))
    ]
    if len(islands) != 1:
        return no_path()
    ref_copper = islands[0]
    bminx, bminy, bmaxx, bmaxy = ref_copper.bounds
    if bmaxx <= bminx or bmaxy <= bminy:
        return no_path()
    # Use full reference copper bounding box (capped safely on huge boards) so deep C-slots are never clipped
    pad = max(direct_mil * 2.0, 500.0)
    x0 = max(bminx, min(start_xy[0], end_xy[0]) - pad)
    x1 = min(bmaxx, max(start_xy[0], end_xy[0]) + pad)
    y0 = max(bminy, min(start_xy[1], end_xy[1]) - pad)
    y1 = min(bmaxy, max(start_xy[1], end_xy[1]) + pad)
    if x1 <= x0 + 5.0 or y1 <= y0 + 5.0:
        return no_path()

    step = max((x1 - x0) / grid_n, (y1 - y0) / grid_n, 8.0)
    xs = np.arange(x0 + step * 0.5, x1, step)
    ys = np.arange(y0 + step * 0.5, y1, step)
    nx, ny = len(xs), len(ys)
    if nx < 3 or ny < 3:
        return no_path()

    xx, yy = np.meshgrid(xs, ys)
    mask = np.asarray(shapely_contains_xy(ref_copper, xx, yy), dtype=bool)
    ys_a, xs_a = np.nonzero(mask)
    if len(ys_a) < 4:
        return no_path()

    def nearest_copper(xy: Tuple[float, float]) -> Optional[Tuple[int, int]]:
        d2 = (xs[xs_a] - xy[0]) ** 2 + (ys[ys_a] - xy[1]) ** 2
        for i in np.argsort(d2):
            if d2[i] > 2 * step ** 2:
                break
            iy, ix = int(ys_a[i]), int(xs_a[i])
            if d2[i] == 0 or ref_copper.covers(LineString([xy, (xs[ix], ys[iy])])):
                return iy, ix
        return None

    src = nearest_copper(start_xy)
    dst = nearest_copper(end_xy)
    if src is None or dst is None:
        return no_path()

    # Two samples inside a polygon can still lie on opposite sides of a
    # sub-grid slot. Test all horizontal, vertical and diagonal links.
    links = {}
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        ay, ax = np.nonzero(mask & np.roll(mask, (-dy, -dx), axis=(0, 1)))
        inside = (ay + dy < ny) & (ax + dx < nx) & (ax + dx >= 0)
        ay, ax = ay[inside], ax[inside]
        by, bx = ay + dy, ax + dx
        segments = np.stack([np.column_stack((xs[ax], ys[ay])), np.column_stack((xs[bx], ys[by]))], axis=1)
        valid = np.zeros_like(mask)
        valid[ay, ax] = covers(ref_copper, linestrings(segments))
        links[dy, dx] = valid
        links[-dy, -dx] = np.roll(valid, (dy, dx), axis=(0, 1))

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
            if links[dy, dx][cy, cx]:
                nd = d_cur + cost * step
                if nd < dist.get((ny_i, nx_i), 1e18):
                    dist[(ny_i, nx_i)] = nd
                    prev[(ny_i, nx_i)] = (cy, cx)
                    heapq.heappush(pq, (nd, ny_i, nx_i))

    if not found:
        return no_path()

    # Backtrack grid coordinates
    path: List[Tuple[float, float]] = []
    cur = dst
    while True:
        path.append((float(xs[cur[1]]), float(ys[cur[0]])))
        if cur == src:
            break
        cur = prev[cur]
    path.reverse()

    path = [start_xy, *path, end_xy]
    geo_mm = LineString(path).length * MIL_TO_MM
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
    gnd_union_by_layer: Dict[int, BaseGeometry],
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
        for poly in solid_components(geom):
            pts_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(poly.exterior.coords))
            parts.append(f'<polygon points="{pts_str}" fill="#064e3b" fill-opacity="0.45" stroke="#10b981" stroke-width="0.9"/>')
            for hole in poly.interiors:
                h_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(hole.coords))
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
                f'{escape(det.net_name)} 测地回流 {det.geodesic_len_mm:.1f}mm ({det.detour_ratio:.1f}×, +{det.extra_inductance_nh:.1f}nH)</text>'
            )

    parts.append("</svg>")
    return "".join(parts)
