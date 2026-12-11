"""Engine 2: Decoupling Loop Inductance (A_loop) & Split-Plane Return Path Analyzer."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from physpcb.models import (
    LAYER_BOTTOM,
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
class LoopReturnReport:
    decoupling_loops: List[DecouplingLoopMetric] = field(default_factory=list)
    avg_loop_area_mm2: float = 0.0
    split_crossing_count: int = 0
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
                            f"nearest GND return via is {min_via_mm:.1f}mm away (limit {max_return_via_dist_mm:.1f}mm)"
                        ),
                        recommended_ops=["add_return_stitching_via"],
                    )
                )

    avg_area = round(sum(m.loop_area_mm2 for m in loops) / len(loops), 2) if loops else 0.0
    return LoopReturnReport(
        decoupling_loops=loops,
        avg_loop_area_mm2=avg_area,
        split_crossing_count=split_count,
        findings=findings,
    )
