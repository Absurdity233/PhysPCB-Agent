"""Engine 2: Decoupling Loop Inductance (A_loop), Return-Path Integrity & EMI Screening Analyzer."""

from __future__ import annotations

import hashlib
import heapq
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
    LAYER_BOTTOM,
    LAYER_TOP,
    MIL_TO_MM,
    MM_TO_MIL,
    ComponentModel,
    PadModel,
    PcbProjectModel,
    PhysicsFinding,
)
from physpcb.physics.emi_spectrum import (
    EmiSpectrumReport,
    EmiWaveform,
    compute_emi_spectrum,
    render_cispr32_spectrum_svg,
    twin_via_inductance_nh,
)

POWER_NET_RE = re.compile(
    r"(?:^(?:vcc|vdd|vdda|vbus|vbat|vin|vm|pvdd|avdd|dvdd|vcore|vsys|\+?\d+(?:v\d+|\.\d+v|v)\b)"
    r"|(?:^|[^a-z0-9])(?:vcc|vdd|vdda|vbus|vbat|pvdd|avdd|dvdd|vcore|vsys|\+?\d+v\d+|\+?\d+\.\d+v|\+?(?:3v3|5v|12v|24v|1v8|1v2|2v5))(?:$|[^a-z0-9]))",
    re.IGNORECASE,
)
GND_NET_RE = re.compile(
    r"^(?:gnd|agnd|dgnd|pgnd|sgnd|gnda|gndd|vss|gnd\d+|gnd[_-](?:iso|sys|pwr|ana|dig|chassis|shield)|(?:iso|sys|pwr|ana|dig)[_-]gnd)$",
    re.IGNORECASE,
)

# Explicit low-speed control/enable/status/CC/PWM/LED/reset/GPIO tokens take precedence
# over bus prefixes so nets like USB_EN, USB_CC1, RF_ENA, ETH_RST, PWM1 are never treated as fast.
_SLOW_CONTROL_RE = re.compile(
    r"(?:^|[^a-z0-9])("
    r"en|ena\d*|enb\d*|en\d+|enable|cc1|cc2|vconn|rst|reset|nrst|boot\d*|led\d*|btn\d*|button|key\d*|"
    r"pwm\d*|sense|adc\d*|ntc|temp|fault|stat\d*|int\d*|irq\d*|alert|wake|"
    r"pg|pgood|ce|shdn|stby|dir\d*|step\d*|gpio\d*"
    r")(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_SLOW_BUS_RE = re.compile(
    r"(?:^|[^a-z0-9])(uart\d*|usart\d*|i2c\d*|iic\d*|sda\d*|scl\d*|rs232|rs485|smbus|onewire)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_FAST_SIG_RE = re.compile(
    r"(?:clk|sck|sclk|mclk|bclk|lrclk|pclk|fclk|xtal|osc|"
    r"mipi|dsi|csi|hdmi|lvds|edp|pcie|sata|ddr\d*|sdram|dqs|dq\d+|"
    r"sdio|qspi|ospi|emmc|mmc|rgmii|rmii|eth|mdio|spi\d*|mosi|miso|"
    r"rf|ant|can[hl]?|usb(?:[_-]?(?:dp|dm|d\+|d-|hs|ss|tx|rx|clk))|"
    r"(?:^|[^a-z0-9])(?:dp|dm|d\+|d-|hs)(?:$|[^a-z0-9])|_hs$|^hs_)",
    re.IGNORECASE,
)
_PLAIN_UART_IO_RE = re.compile(
    r"(?:^|[^a-z0-9])(tx|rx|txd\d*|rxd\d*)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)

# Backwards-compatible alias for callers inspecting high-speed net matching.
CRITICAL_SIG_RE = _FAST_SIG_RE

SHORT_STUB_EXEMPT_MM = 1.2
SPARSE_LAYER_COVERAGE_RATIO = 0.10
EDGE_PROXIMITY_MIN_SPAN_MM = 2.0


def classify_signal_net(net_name: str) -> str:
    """Deterministically classify a net as 'fast', 'slow', 'power', or 'other'.

    Priority order prevents low-speed control/enable/CC/I2C/UART/PWM/LED lines
    (e.g. USB_EN, USB_CC1, UART_TX, I2C_SDA, PWM1, RST_N) from triggering
    high-speed return-path false positives.
    """
    name = (net_name or "").strip()
    if not name:
        return "other"
    if _is_gnd_net(name) or _is_power_net(name):
        return "power"
    if _SLOW_CONTROL_RE.search(name):
        return "slow"
    if _SLOW_BUS_RE.search(name):
        return "slow"
    if _FAST_SIG_RE.search(name):
        return "fast"
    if _PLAIN_UART_IO_RE.search(name):
        return "slow"
    return "other"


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
    ref_net: str = "GND"


@dataclass
class LayerTransitionMetric:
    via_id: str
    net_name: str
    from_layer: int
    to_layer: int
    ref_from_layer: int
    ref_to_layer: int
    ref_from_net: str
    ref_to_net: str
    via_xy_mil: Tuple[float, float]
    return_kind: str  # "stitching_via" | "decoupling_cap"
    nearest_return_mm: Optional[float]
    limit_mm: float
    plane_sep_mm: float
    delta_l_nh: float


@dataclass
class PlaneEdgeMetric:
    track_id: str
    net_name: str
    sig_layer: int
    ref_layer: int
    ref_net: str
    edge_clearance_mm: float
    required_3h_mm: float
    exposed_span_mm: float
    location_mil: Tuple[float, float]


@dataclass
class LoopReturnReport:
    decoupling_loops: List[DecouplingLoopMetric] = field(default_factory=list)
    avg_loop_area_mm2: float = 0.0
    split_crossing_count: int = 0
    floating_gnd_islands: List[FloatingGndIsland] = field(default_factory=list)
    geodesic_detours: List[GeodesicReturnMetric] = field(default_factory=list)
    layer_transitions: List[LayerTransitionMetric] = field(default_factory=list)
    plane_edge_metrics: List[PlaneEdgeMetric] = field(default_factory=list)
    worst_delta_l_nh: float = 0.0
    emi_spectrum: Optional[EmiSpectrumReport] = None
    emi_spectrum_svg: str = ""
    return_path_svg: str = ""
    findings: List[PhysicsFinding] = field(default_factory=list)
    # A split can lack a geodesic path. Keep the selected reference even then.
    split_references: Dict[str, Tuple[str, int, float]] = field(default_factory=dict)


def _is_power_net(net: str) -> bool:
    return bool(POWER_NET_RE.search((net or "").strip()))


def _is_gnd_net(net: str) -> bool:
    return bool(GND_NET_RE.search((net or "").strip()))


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


def _board_area_mil2(project: PcbProjectModel, planes: Dict[int, Dict[str, BaseGeometry]]) -> float:
    if len(project.board_outline) >= 4:
        poly = Polygon(project.board_outline)
        if poly.is_valid and poly.area > 0:
            return float(poly.area)
    all_areas = [sum(g.area for g in refs.values()) for refs in planes.values()]
    return max(all_areas, default=0.0)


def _layer_z_positions_mm(project: PcbProjectModel, layers: Tuple[int, ...]) -> Dict[int, float]:
    """Compute physical vertical z-coordinate [mm] of each active copper layer."""
    n = len(layers)
    if n <= 1:
        return {lid: 0.0 for lid in layers}
    thickness = max(float(getattr(project, "board_thickness_mm", 1.6) or 1.6), 0.4)
    # Use LAYER_PHYS thicknesses if full stackup entries are available
    if project.layers:
        ordered_phys = sorted(project.layers.values(), key=lambda x: x.z_index)
        z_cursor = 0.0
        z_map: Dict[int, float] = {}
        for entry in ordered_phys:
            t = max(float(entry.thickness_mm or 0.0), 0.0)
            if entry.layer_id in layers:
                z_map[entry.layer_id] = z_cursor + 0.5 * t
            z_cursor += t
        if all(lid in z_map for lid in layers):
            span = max(z_map.values()) - min(z_map.values())
            if span >= 0.05:
                return z_map

    # Standard JLCEDA 2/4/6-layer fallback stackup proportions
    if n == 2:
        return {layers[0]: 0.0, layers[1]: max(thickness - 0.07, 0.4)}
    if n == 4:
        pp = min(0.21, thickness * 0.2)
        return {
            layers[0]: 0.0,
            layers[1]: pp,
            layers[2]: max(thickness - pp, pp + 0.2),
            layers[3]: thickness,
        }
    return {lid: thickness * (idx / (n - 1)) for idx, lid in enumerate(layers)}


def _select_reference_plane(
    sig_layer: int,
    geom: BaseGeometry,
    planes: Dict[int, Dict[str, BaseGeometry]],
    layer_rank: Dict[int, int],
    board_area_mil2: float,
) -> Optional[Tuple[int, str, BaseGeometry]]:
    """Select the effective solid reference plane for a signal geometry.

    If the closest adjacent layer only contains sparse copper (<10% of board area)
    and does not cover the signal geometry, look outward to the next layer so
    mixed signal layers with small copper islands do not hide a real solid plane.
    """
    candidates = [lid for lid in planes if lid != sig_layer and planes[lid]]
    if not candidates:
        return None
    candidates.sort(key=lambda lid: (abs(layer_rank.get(lid, 99) - layer_rank.get(sig_layer, 0)), lid))

    def best_net_on_layer(lid: int) -> Tuple[str, BaseGeometry, float]:
        refs = planes[lid]
        if len(refs) == 1:
            net = next(iter(refs))
            return net, refs[net], _geom_overlap_ratio(geom, refs[net])
        best_n = max(sorted(refs), key=lambda net: _geom_overlap_score(geom, refs[net]))
        return best_n, refs[best_n], _geom_overlap_ratio(geom, refs[best_n])

    fallback: Optional[Tuple[int, str, BaseGeometry]] = None
    for idx, lid in enumerate(candidates):
        ref_net, ref_copper, overlap = best_net_on_layer(lid)
        if fallback is None:
            fallback = (lid, ref_net, ref_copper)
        total_layer_area = sum(g.area for g in planes[lid].values())
        is_sparse = (
            board_area_mil2 > 0.0
            and total_layer_area < SPARSE_LAYER_COVERAGE_RATIO * board_area_mil2
            and overlap < 0.15
        )
        if is_sparse and idx + 1 < len(candidates):
            # Only skip the sparse layer if an outer layer has a genuinely fuller plane or covers geom
            has_better_outer = any(
                sum(g.area for g in planes[outer].values()) >= SPARSE_LAYER_COVERAGE_RATIO * board_area_mil2
                or any(_geom_overlap_ratio(geom, g) >= 0.15 for g in planes[outer].values())
                for outer in candidates[idx + 1 :]
            )
            if has_better_outer:
                continue
        return lid, ref_net, ref_copper
    return fallback


def _geom_overlap_score(geom: BaseGeometry, copper: BaseGeometry) -> float:
    if geom.geom_type == "Point":
        return 1.0 if copper.covers(geom) else -geom.distance(copper)
    return float(geom.intersection(copper).length)


def _geom_overlap_ratio(geom: BaseGeometry, copper: BaseGeometry) -> float:
    if geom.geom_type == "Point":
        return 1.0 if copper.covers(geom) else 0.0
    total = float(geom.length)
    if total <= 1e-6:
        return 1.0 if copper.covers(geom) else 0.0
    return float(geom.intersection(copper).length) / total


def _all_reference_planes(
    copper: CopperModel,
    gnd_planes: Dict[int, Dict[str, BaseGeometry]],
    board_area_mil2: float,
) -> Dict[int, Dict[str, BaseGeometry]]:
    """Combine verified GND planes with substantial solid power planes for layer-transition analysis."""
    merged: Dict[int, Dict[str, BaseGeometry]] = {
        lid: dict(nets) for lid, nets in gnd_planes.items()
    }
    pwr_by_layer_net: Dict[Tuple[int, str], List[BaseGeometry]] = defaultdict(list)
    for item in copper.items:
        if item.kind in ("FILL", "POUR") and _is_power_net(item.net_name) and not _is_gnd_net(item.net_name):
            pwr_by_layer_net[(item.layer_id, item.net_name)].append(item.shape)
    min_area = max(0.15 * board_area_mil2, 15.0 / (MIL_TO_MM ** 2))
    for (lid, net), shapes in pwr_by_layer_net.items():
        u = unary_union(shapes)
        if u.area >= min_area:
            merged.setdefault(lid, {})[net] = u
    return merged


def _collect_stitch_vias_by_layers(copper: CopperModel) -> Dict[str, Dict[str, Tuple[Tuple[float, float], set[int]]]]:
    """Map net -> {via_id: (xy_mil, set_of_copper_layers_touched_by_via)}."""
    via_coords: Dict[Tuple[str, str], Tuple[float, float]] = {}
    via_layers: Dict[Tuple[str, str], set[int]] = defaultdict(set)
    for idx, item in enumerate(copper.items):
        if item.kind != "VIA" or not item.net_name:
            continue
        if any(
            copper.items[nb].layer_id == item.layer_id and copper.items[nb].kind != "VIA"
            for nb in copper.neighbors[idx]
        ):
            key = (item.net_name, item.element_id)
            via_coords[key] = item.xy
            via_layers[key].add(item.layer_id)
    out: Dict[str, Dict[str, Tuple[Tuple[float, float], set[int]]]] = defaultdict(dict)
    for (net, vid), lids in via_layers.items():
        if len(lids) >= 2:
            out[net][vid] = (via_coords[(net, vid)], lids)
    return out


def _collect_plane_bridge_caps(project: PcbProjectModel) -> List[Tuple[Tuple[str, str], Tuple[float, float]]]:
    """Return 2-pin capacitors as ((net_a, net_b), (cx, cy)) for inter-plane AC return coupling."""
    caps: List[Tuple[Tuple[str, str], Tuple[float, float]]] = []
    for comp in project.components.values():
        if not comp.designator.upper().startswith("C") or len(comp.pads) != 2:
            continue
        n0, n1 = (comp.pads[0].net_name or "").strip(), (comp.pads[1].net_name or "").strip()
        if n0 and n1 and n0 != n1:
            pair = (n0, n1) if n0 < n1 else (n1, n0)
            caps.append((pair, (comp.x, comp.y)))
    return caps


def analyze_loop_and_return(
    project: PcbProjectModel,
    *,
    copper: CopperModel | None = None,
    max_decoupling_dist_mm: float = 4.0,
    max_loop_area_mm2: float = 18.0,
    max_return_via_dist_mm: float = 3.0,
    emi_waveform: Optional[EmiWaveform] = None,
) -> LoopReturnReport:
    """Compute physical decoupling loops, split-plane crossings, layer-transition return vias & EMI screening."""
    ics = [c for c in project.components.values() if _is_ic(c)]
    caps = [c for c in project.components.values() if _is_decoupling_cap(c)]

    loops: List[DecouplingLoopMetric] = []
    findings: List[PhysicsFinding] = []
    pending_decoupling_loops: List[Tuple[Tuple[str, str], ComponentModel, DecouplingLoopMetric, PadModel, PadModel, PadModel, float]] = []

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
        pts = [
            (best_ic_pwr.x * MIL_TO_MM, best_ic_pwr.y * MIL_TO_MM),
            (pwr_pad.x * MIL_TO_MM, pwr_pad.y * MIL_TO_MM),
            (gnd_pad.x * MIL_TO_MM, gnd_pad.y * MIL_TO_MM),
            (best_ic_gnd.x * MIL_TO_MM, best_ic_gnd.y * MIL_TO_MM),
        ]
        poly = Polygon(pts).convex_hull
        loop_area_mm2 = max(poly.area, dist_mm * 1.1)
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
        n0, n1 = pwr_pad.net_name.strip(), gnd_pad.net_name.strip()
        pair = (n0, n1) if n0 < n1 else (n1, n0)
        pending_decoupling_loops.append((pair, cap, metric, pwr_pad, best_ic_pwr, best_ic_gnd, dist_mm))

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
    layer_z_mm = _layer_z_positions_mm(project, copper.layers)
    board_area = _board_area_mil2(project, planes)

    # 1. Split-plane crossing & plane-edge proximity (high-speed 'fast' tracks only)
    split_count = 0
    split_references = {}
    geodesic_detours: List[GeodesicReturnMetric] = []
    plane_edge_metrics: List[PlaneEdgeMetric] = []

    for tr in sorted(project.tracks.values(), key=lambda track: track.line_id):
        if classify_signal_net(tr.net_name) != "fast":
            continue
        track_len_mm = tr.length_mil * MIL_TO_MM
        if track_len_mm < SHORT_STUB_EXEMPT_MM:
            continue
        seg = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        ref_choice = _select_reference_plane(tr.layer_id, seg, planes, layer_rank, board_area)
        if ref_choice is None:
            continue
        ref_layer, ref_net, ref_copper = ref_choice

        uncovered = seg.difference(ref_copper)
        uncovered_len_mm = uncovered.length * MIL_TO_MM
        if uncovered_len_mm >= 1.5:
            mid = uncovered.interpolate(0.5, normalized=True)
            min_via_mm = min(
                (math.hypot(x - mid.x, y - mid.y) * MIL_TO_MM for x, y in stitches.get((ref_layer, ref_net), ())),
                default=None,
            )
            if min_via_mm is None or min_via_mm > max_return_via_dist_mm:
                via_info = (
                    f"nearest {ref_net} return via is {min_via_mm:.1f}mm away (limit {max_return_via_dist_mm:.1f}mm)"
                    if min_via_mm is not None
                    else f"no verified {ref_net} return via"
                )
                split_count += 1
                split_references[tr.line_id] = (ref_net, ref_layer, max_return_via_dist_mm)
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
                    gdet.ref_net = ref_net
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
            continue

        # Plane-edge proximity check (< 3H from reference plane boundary over sustained >= 2.0 mm span)
        if track_len_mm >= EDGE_PROXIMITY_MIN_SPAN_MM:
            covered = seg.intersection(ref_copper)
            covered_mm = covered.length * MIL_TO_MM
            if covered_mm >= EDGE_PROXIMITY_MIN_SPAN_MM:
                h_mm = abs(layer_z_mm.get(tr.layer_id, 0.0) - layer_z_mm.get(ref_layer, 0.21))
                if h_mm <= 0.02:
                    h_mm = 0.21 if len(copper.layers) >= 4 else 1.51
                req_3h_mm = 3.0 * h_mm
                req_3h_mil = req_3h_mm * MM_TO_MIL
                inner_safe = ref_copper.buffer(-req_3h_mil)
                if not inner_safe.is_empty:
                    near_edge = covered.difference(inner_safe)
                    exposed_mm = near_edge.length * MIL_TO_MM
                    if exposed_mm >= EDGE_PROXIMITY_MIN_SPAN_MM:
                        edge_clear_mm = float(near_edge.distance(ref_copper.boundary)) * MIL_TO_MM
                        mid_e = near_edge.interpolate(0.5, normalized=True)
                        em = PlaneEdgeMetric(
                            track_id=tr.line_id,
                            net_name=tr.net_name,
                            sig_layer=tr.layer_id,
                            ref_layer=ref_layer,
                            ref_net=ref_net,
                            edge_clearance_mm=round(edge_clear_mm, 3),
                            required_3h_mm=round(req_3h_mm, 3),
                            exposed_span_mm=round(exposed_mm, 2),
                            location_mil=(round(mid_e.x, 2), round(mid_e.y, 2)),
                        )
                        plane_edge_metrics.append(em)
                        findings.append(
                            PhysicsFinding(
                                finding_id=f"EDGE3H_{tr.line_id[:8]}",
                                engine="LOOP_RETURN",
                                severity="MEDIUM",
                                code="PLANE_EDGE_PROXIMITY",
                                title=(
                                    f"高速信号 {tr.net_name} 距参考平面边缘仅 {edge_clear_mm:.2f}mm"
                                    f"（低于 3H={req_3h_mm:.2f}mm，并行 {exposed_mm:.1f}mm）"
                                ),
                                net_name=tr.net_name,
                                target_ids=[tr.line_id],
                                location_mil=em.location_mil,
                                measured_value=round(edge_clear_mm, 3),
                                limit_value=round(req_3h_mm, 3),
                                unit="mm",
                                evidence=(
                                    f"Fast track {tr.line_id} on L{tr.layer_id} runs {exposed_mm:.2f}mm within "
                                    f"3H={req_3h_mm:.2f}mm (H={h_mm:.2f}mm) of L{ref_layer} {ref_net} boundary "
                                    f"(min clearance {edge_clear_mm:.2f}mm); pull trace inward >= {req_3h_mm:.2f}mm from plane edge"
                                ),
                                recommended_ops=["local_astar_reroute"],
                            )
                        )

    # 2. High-speed layer-transition missing return via detection (LAYER_TRANSITION_NO_RETURN_VIA)
    layer_transitions: List[LayerTransitionMetric] = []
    plane_bridge_sites: Dict[Tuple[str, str], List[Tuple[float, float]]] = defaultdict(list)
    all_ref_planes = _all_reference_planes(copper, planes, board_area)
    stitch_vias = _collect_stitch_vias_by_layers(copper)
    bridge_caps = _collect_plane_bridge_caps(project)

    # Map each signal via_id -> set of layers where same-net tracks touch that via
    via_track_layers: Dict[str, set[int]] = defaultdict(set)
    for idx, item in enumerate(copper.items):
        if item.kind != "VIA" or classify_signal_net(item.net_name) != "fast":
            continue
        for nb in copper.neighbors[idx]:
            other = copper.items[nb]
            if other.kind == "TRACK" and other.layer_id == item.layer_id and other.net_name == item.net_name:
                via_track_layers[item.element_id].add(item.layer_id)

    for vid in sorted(via_track_layers):
        sig_layers = sorted(via_track_layers[vid], key=lambda lid: (layer_rank.get(lid, 99), lid))
        if len(sig_layers) < 2:
            continue
        via = project.vias.get(vid)
        if via is None:
            continue
        vpt = Point(via.x, via.y)
        # Check outermost transition pair spanned by this signal via
        l_from, l_to = sig_layers[0], sig_layers[-1]
        ref_a = _select_reference_plane(l_from, vpt, all_ref_planes, layer_rank, board_area)
        ref_b = _select_reference_plane(l_to, vpt, all_ref_planes, layer_rank, board_area)
        if ref_a is None or ref_b is None:
            continue
        ref_from_layer, ref_from_net, _ = ref_a
        ref_to_layer, ref_to_net, _ = ref_b
        if ref_from_layer == ref_to_layer:
            continue

        plane_sep_mm = abs(layer_z_mm.get(ref_from_layer, 0.0) - layer_z_mm.get(ref_to_layer, 0.0))
        if plane_sep_mm < 0.05:
            plane_sep_mm = max(float(getattr(project, "board_thickness_mm", 1.6) or 1.6) * 0.6, 0.2)
        via_radius_mm = max(via.hole_diameter, 8.0) * 0.5 * MIL_TO_MM

        if ref_from_net == ref_to_net:
            return_kind = "stitching_via"
            candidates_xy = [
                xy
                for _svid, (xy, lids) in stitch_vias.get(ref_from_net, {}).items()
                if ref_from_layer in lids and ref_to_layer in lids
            ]
            nearest_mm = min(
                (math.hypot(x - via.x, y - via.y) * MIL_TO_MM for x, y in candidates_xy),
                default=None,
            )
        else:
            return_kind = "decoupling_cap"
            target_pair = (ref_from_net, ref_to_net) if ref_from_net < ref_to_net else (ref_to_net, ref_from_net)
            plane_bridge_sites[target_pair].append((via.x, via.y))
            candidates_xy = [xy for pair, xy in bridge_caps if pair == target_pair]
            nearest_mm = min(
                (math.hypot(x - via.x, y - via.y) * MIL_TO_MM for x, y in candidates_xy),
                default=None,
            )

        if nearest_mm is None or nearest_mm > max_return_via_dist_mm:
            eff_spacing_mm = nearest_mm if nearest_mm is not None else min(25.0, max_return_via_dist_mm * 5.0)
            delta_l = twin_via_inductance_nh(eff_spacing_mm, via_radius_mm, plane_sep_mm)
            ltm = LayerTransitionMetric(
                via_id=via.via_id,
                net_name=via.net_name,
                from_layer=l_from,
                to_layer=l_to,
                ref_from_layer=ref_from_layer,
                ref_to_layer=ref_to_layer,
                ref_from_net=ref_from_net,
                ref_to_net=ref_to_net,
                via_xy_mil=(round(via.x, 2), round(via.y, 2)),
                return_kind=return_kind,
                nearest_return_mm=round(nearest_mm, 3) if nearest_mm is not None else None,
                limit_mm=max_return_via_dist_mm,
                plane_sep_mm=round(plane_sep_mm, 3),
                delta_l_nh=round(delta_l, 3),
            )
            layer_transitions.append(ltm)
            if return_kind == "stitching_via":
                dist_txt = (
                    f"最近连接 L{ref_from_layer}/L{ref_to_layer} 的 {ref_from_net} 回流过孔距此 {nearest_mm:.2f}mm"
                    if nearest_mm is not None
                    else f"板内无同时连接 L{ref_from_layer}/L{ref_to_layer} 的 {ref_from_net} 回流过孔"
                )
                fix_txt = f"在距 ({via.x:.1f}, {via.y:.1f}) mil 1.0–1.5mm 处补打连接 L{ref_from_layer}/L{ref_to_layer} 的 {ref_from_net} 缝合过孔"
                rec_ops = ["add_return_stitching_via"]
            else:
                dist_txt = (
                    f"最近跨 {ref_from_net}/{ref_to_net} 去耦电容距此 {nearest_mm:.2f}mm"
                    if nearest_mm is not None
                    else f"缺少跨 {ref_from_net}/{ref_to_net} 的就近去耦电容"
                )
                fix_txt = f"在换层过孔旁 <= 2.0mm 处放置跨 {ref_from_net}/{ref_to_net} 去耦电容"
                rec_ops = ["relocate_decoupling_cap"]

            findings.append(
                PhysicsFinding(
                    finding_id=f"LTRANS_{via.via_id[:8]}",
                    engine="LOOP_RETURN",
                    severity="HIGH",
                    code="LAYER_TRANSITION_NO_RETURN_VIA",
                    title=(
                        f"高速信号 {via.net_name} 换层过孔(L{l_from}→L{l_to})缺少近端回流通道"
                        f"（ΔL=+{delta_l:.2f}nH）"
                    ),
                    net_name=via.net_name,
                    target_ids=[via.via_id],
                    location_mil=(round(via.x, 2), round(via.y, 2)),
                    measured_value=round(nearest_mm, 2) if nearest_mm is not None else round(eff_spacing_mm, 2),
                    limit_value=max_return_via_dist_mm,
                    unit="mm",
                    evidence=(
                        f"Fast via {via.via_id} transitions L{l_from}->L{l_to} "
                        f"(ref L{ref_from_layer}:{ref_from_net} -> L{ref_to_layer}:{ref_to_net}, t={plane_sep_mm:.2f}mm); "
                        f"{dist_txt} (limit {max_return_via_dist_mm:.1f}mm); "
                        f"twin-via delta_L={delta_l:.3f}nH; fix: {fix_txt}"
                    ),
                    recommended_ops=rec_ops,
                )
            )

    # Emit IC decoupling loop findings after classifying plane-return bridging capacitors:
    # a 2-pin capacitor bridging two reference planes right beside a fast signal transition via
    # serves that signal via's return path rather than an unrelated distant IC.
    decoupling_findings: List[PhysicsFinding] = []
    for pair, cap, metric, pwr_pad, best_ic_pwr, _best_ic_gnd, dist_mm in pending_decoupling_loops:
        bridge_targets = plane_bridge_sites.get(pair, ())
        nearest_bridge_mm = min(
            (math.hypot(cap.x - vx, cap.y - vy) * MIL_TO_MM for vx, vy in bridge_targets),
            default=None,
        )
        if nearest_bridge_mm is not None and nearest_bridge_mm <= max_return_via_dist_mm and nearest_bridge_mm < dist_mm:
            continue
        loops.append(metric)
        if dist_mm > max_decoupling_dist_mm or metric.loop_area_mm2 > max_loop_area_mm2:
            decoupling_findings.append(
                PhysicsFinding(
                    finding_id=f"LOOP_{cap.designator}",
                    engine="LOOP_RETURN",
                    severity="HIGH" if metric.loop_area_mm2 > max_loop_area_mm2 * 1.8 else "MEDIUM",
                    code="DECOUPLING_LOOP_TOO_LARGE",
                    title=f"去耦电容 {cap.designator} 远离 {metric.ic_designator}（距离 {dist_mm:.1f}mm，环路面积 {metric.loop_area_mm2:.1f}mm²）",
                    net_name=pwr_pad.net_name,
                    target_ids=[cap.comp_id],
                    location_mil=(cap.x, cap.y),
                    measured_value=round(metric.loop_area_mm2, 2),
                    limit_value=max_loop_area_mm2,
                    unit="mm²",
                    evidence=(
                        f"{cap.designator}({cap.value}) to {metric.ic_designator} pin {best_ic_pwr.num}({pwr_pad.net_name}): "
                        f"dist={dist_mm:.2f}mm, A_loop={metric.loop_area_mm2:.2f}mm^2, L_est~{metric.est_inductance_nh:.1f}nH"
                    ),
                    recommended_ops=["relocate_decoupling_cap"],
                )
            )
    findings = decoupling_findings + findings

    # 3. Quantitative worst-case return-path delta_L and CISPR 32 Class B 3 m EMI screening
    worst_delta_l = 0.0
    worst_loop_area = 0.0
    worst_net = ""
    worst_kind = "return_discontinuity"

    for det in geodesic_detours:
        if det.extra_inductance_nh is not None and det.extra_inductance_nh > worst_delta_l:
            worst_delta_l = float(det.extra_inductance_nh)
            extra_len = max(0.0, (det.geodesic_len_mm or det.direct_len_mm) - det.direct_len_mm)
            # Effective uncoupled slot-detour loop area: detour length * average slot span
            worst_loop_area = max(extra_len * max(det.direct_len_mm * 0.25, 0.5), 1.0)
            worst_net = det.net_name
            worst_kind = "split_plane_crossing"
        elif det.disconnected_planes and worst_delta_l <= 0.0:
            worst_delta_l = max(det.direct_len_mm * 1.2, 2.5)
            worst_loop_area = max(det.direct_len_mm * 2.0, 4.0)
            worst_net = det.net_name
            worst_kind = "split_plane_crossing"

    for lt in layer_transitions:
        if lt.delta_l_nh > worst_delta_l:
            worst_delta_l = float(lt.delta_l_nh)
            eff_s = lt.nearest_return_mm if lt.nearest_return_mm is not None else min(25.0, lt.limit_mm * 5.0)
            worst_loop_area = max(eff_s * lt.plane_sep_mm, 0.5)
            worst_net = lt.net_name
            worst_kind = "layer_transition_no_return_via"

    emi_spec: Optional[EmiSpectrumReport] = None
    emi_svg = ""
    if worst_delta_l > 0.0:
        emi_spec = compute_emi_spectrum(
            worst_delta_l,
            worst_loop_area,
            waveform=emi_waveform,
            net_name=worst_net,
            source_kind=worst_kind,
        )
        emi_svg = render_cispr32_spectrum_svg(emi_spec)

    avg_area = round(sum(m.loop_area_mm2 for m in loops) / len(loops), 2) if loops else 0.0
    ret_svg = ""
    if floating_islands or geodesic_detours or layer_transitions:
        visible: Dict[int, List[BaseGeometry]] = defaultdict(list)
        for item in copper.items:
            if item.kind in ("POUR", "FILL") and _is_gnd_net(item.net_name):
                visible[item.layer_id].append(item.shape)
        ret_svg = _render_return_path_svg(
            project,
            {lid: unary_union(group) for lid, group in visible.items()},
            floating_islands,
            geodesic_detours,
            layer_transitions=layer_transitions,
        )
    return LoopReturnReport(
        decoupling_loops=loops,
        avg_loop_area_mm2=avg_area,
        split_crossing_count=split_count,
        split_references=split_references,
        floating_gnd_islands=floating_islands,
        geodesic_detours=geodesic_detours,
        layer_transitions=layer_transitions,
        plane_edge_metrics=plane_edge_metrics,
        worst_delta_l_nh=round(worst_delta_l, 3),
        emi_spectrum=emi_spec,
        emi_spectrum_svg=emi_svg,
        return_path_svg=ret_svg,
        findings=findings,
    )


def _ground_planes(
    copper: CopperModel, *, min_island_area_mm2: float = 15.0, require_pad: bool = False,
    main_roots: dict | None = None,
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
        if not require_pad or pads[main]:
            if main_roots is not None:
                main_roots[net] = main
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
    """Compute a grid-constrained 8-neighbor path with every edge covered by copper.

    All orthogonal and diagonal edges are checked against the exact reference copper
    polygon via `covers(ref_copper, linestrings(segments))` so sub-grid narrow slots
    (e.g. 0.2-0.3 mm cutouts) cleanly sever graph transitions instead of being jumped.
    """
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

    links = {}
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        ay, ax = np.nonzero(mask & np.roll(mask, (-dy, -dx), axis=(0, 1)))
        inside = (ay + dy < ny) & (ax + dx < nx) & (ax + dx >= 0)
        ay, ax = ay[inside], ax[inside]
        by, bx = ay + dy, ax + dx
        segments = np.stack([np.column_stack((xs[ax], ys[ay])), np.column_stack((xs[bx], ys[by]))], axis=1)
        valid = np.zeros_like(mask)
        if len(segments):
            valid[ay, ax] = covers(ref_copper, linestrings(segments))
        links[dy, dx] = valid
        links[-dy, -dx] = np.roll(valid, (dy, dx), axis=(0, 1))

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
    *,
    layer_transitions: Optional[List[LayerTransitionMetric]] = None,
) -> str:
    """Render 3D GND islands, 8-neighbor geodesic return detours & unreturned layer-transition vias."""
    transitions = layer_transitions or []
    all_pts: List[Tuple[float, float]] = list(project.board_outline)
    for g in gnd_union_by_layer.values():
        b = getattr(g, "bounds", None)
        if b and len(b) == 4:
            all_pts.extend([(b[0], b[1]), (b[2], b[3])])
    for lt in transitions:
        all_pts.append(lt.via_xy_mil)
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
        f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Return Path Integrity Overlay" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="23" fill="#f8fafc" font-size="12.5" font-weight="600">'
        f'回流完整性分布：孤岛 {len(floating_islands)} 处 · 跨槽绕行 {len(detours)} 条 · 换层缺回流孔 {len(transitions)} 处</text>',
    ]
    for lid, geom in sorted(gnd_union_by_layer.items()):
        for poly in solid_components(geom):
            pts_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(poly.exterior.coords))
            parts.append(f'<polygon points="{pts_str}" fill="#064e3b" fill-opacity="0.45" stroke="#10b981" stroke-width="0.9"/>')
            for hole in poly.interiors:
                h_str = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in list(hole.coords))
                parts.append(f'<polygon points="{h_str}" fill="#0f172a" stroke="#475569" stroke-width="0.7" stroke-dasharray="3,2"/>')

    for isl in floating_islands[:6]:
        cx, cy = sx(isl.centroid_mil[0]), sy(isl.centroid_mil[1])
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="12" fill="none" stroke="#ef4444" stroke-width="2" stroke-dasharray="4,2"/>')
        parts.append(f'<text x="{cx+14:.1f}" y="{cy+4:.1f}" fill="#fca5a5" font-size="10" font-weight="600">悬空孤岛 L{isl.layer_id} ({isl.area_mm2:.0f}mm²)</text>')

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

    for lt in transitions[:6]:
        vx, vy = sx(lt.via_xy_mil[0]), sy(lt.via_xy_mil[1])
        parts.append(f'<circle cx="{vx:.1f}" cy="{vy:.1f}" r="8" fill="none" stroke="#fb923c" stroke-width="2"/>')
        parts.append(f'<line x1="{vx-5:.1f}" y1="{vy:.1f}" x2="{vx+5:.1f}" y2="{vy:.1f}" stroke="#fb923c" stroke-width="1.4"/>')
        parts.append(f'<line x1="{vx:.1f}" y1="{vy-5:.1f}" x2="{vx:.1f}" y2="{vy+5:.1f}" stroke="#fb923c" stroke-width="1.4"/>')
        parts.append(
            f'<text x="{vx+10:.1f}" y="{vy+4:.1f}" fill="#fdba74" font-size="9.5" font-weight="600">'
            f'{escape(lt.net_name)} L{lt.from_layer}→L{lt.to_layer} (+{lt.delta_l_nh:.2f}nH)</text>'
        )

    parts.append("</svg>")
    return "".join(parts)
