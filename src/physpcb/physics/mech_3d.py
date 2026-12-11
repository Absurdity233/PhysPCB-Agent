"""Engine 5: 3D Mechanical Height-Envelope & Enclosure Keepout Interference Checker (ECAD-MCAD).

Extracts real component 3D dimensions (L x W x H in mm) from JLCEDA Pro embedded
`3D Model Title` metadata (e.g., `R0201_L0.6-W0.3-H0.3`, `USB-C_L8.9-W7.4-H3.2`)
with transparent footprint-class fallbacks, and computes exact 3D interference
volumes (mm^3) against user-defined enclosure height keepout zones.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from shapely.geometry import box

from physpcb.models import LAYER_BOTTOM, LAYER_TOP, MIL_TO_MM, ComponentModel, PcbProjectModel, PhysicsFinding

_TITLE_LWH_RE = re.compile(
    r"L([0-9]+(?:\.[0-9]+)?)[-_]W([0-9]+(?:\.[0-9]+)?)[-_]H([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_TITLE_H_ONLY_RE = re.compile(r"[_-]H([0-9]+(?:\.[0-9]+)?)(?:\b|[^0-9.])", re.IGNORECASE)

# Standard industrial package fallback dimensions (L_mm, W_mm, H_mm)
_FOOTPRINT_FALLBACK_MM: List[Tuple[re.Pattern[str], Tuple[float, float, float]]] = [
    (re.compile(r"0201", re.IGNORECASE), (0.6, 0.3, 0.30)),
    (re.compile(r"0402", re.IGNORECASE), (1.0, 0.5, 0.40)),
    (re.compile(r"0603", re.IGNORECASE), (1.6, 0.8, 0.55)),
    (re.compile(r"0805", re.IGNORECASE), (2.0, 1.25, 0.90)),
    (re.compile(r"1206", re.IGNORECASE), (3.2, 1.6, 1.10)),
    (re.compile(r"sot-?23", re.IGNORECASE), (2.9, 2.4, 1.15)),
    (re.compile(r"sot-?223", re.IGNORECASE), (6.5, 7.0, 1.80)),
    (re.compile(r"qfn|dfn", re.IGNORECASE), (5.0, 5.0, 0.90)),
    (re.compile(r"lqfp|tqfp|qfp", re.IGNORECASE), (9.0, 9.0, 1.60)),
    (re.compile(r"soic|sop|ssop|tssop", re.IGNORECASE), (5.0, 6.0, 1.75)),
    (re.compile(r"type-?c|usb-?c", re.IGNORECASE), (8.9, 7.4, 3.25)),
    (re.compile(r"micro-?usb", re.IGNORECASE), (7.5, 5.0, 2.85)),
    (re.compile(r"to-?252|dpak", re.IGNORECASE), (6.6, 10.0, 2.35)),
    (re.compile(r"to-?263|d2pak", re.IGNORECASE), (10.2, 15.0, 4.50)),
    (re.compile(r"sw|key|button|tact", re.IGNORECASE), (4.5, 4.5, 2.50)),
    (re.compile(r"inductor|cdrh|srn|l\d{4}", re.IGNORECASE), (4.0, 4.0, 2.00)),
    (re.compile(r"electrolytic|cap-?d|ecap", re.IGNORECASE), (6.3, 6.3, 6.50)),
    (re.compile(r"pinheader|hdr|xh|ph|jst|kf", re.IGNORECASE), (8.0, 5.0, 6.00)),
]


@dataclass
class HeightKeepoutZone:
    name: str
    layer_id: int  # LAYER_TOP (1) or LAYER_BOTTOM (2)
    x_min_mil: float
    y_min_mil: float
    x_max_mil: float
    y_max_mil: float
    max_height_mm: float


@dataclass
class Component3DEnvelope:
    comp_id: str
    designator: str
    layer_id: int
    x_mil: float
    y_mil: float
    length_mm: float
    width_mm: float
    height_mm: float
    source: str  # "3d_model_title" | "footprint_heuristic" | "default_smd"


@dataclass
class Interference3DItem:
    zone_name: str
    comp_id: str
    designator: str
    comp_height_mm: float
    zone_limit_mm: float
    excess_height_mm: float
    overlap_area_mm2: float
    interference_volume_mm3: float
    source: str


@dataclass
class Mech3DReport:
    total_components: int
    max_top_height_mm: float
    max_bottom_height_mm: float
    total_interference_volume_mm3: float
    envelopes: List[Component3DEnvelope] = field(default_factory=list)
    interferences: List[Interference3DItem] = field(default_factory=list)
    findings: List[PhysicsFinding] = field(default_factory=list)


def extract_component_3d_envelope(comp: ComponentModel) -> Component3DEnvelope:
    """Resolve component L x W x H (mm) from JLCEDA 3D Model Title or footprint heuristics."""
    title_3d = str(comp.attrs.get("3D Model Title") or "")
    fp_sig = f"{comp.footprint_name} {comp.device_name} {title_3d}"

    m = _TITLE_LWH_RE.search(title_3d)
    if m:
        l_mm, w_mm, h_mm = float(m.group(1)), float(m.group(2)), float(m.group(3))
        return Component3DEnvelope(comp.comp_id, comp.designator, comp.layer_id, comp.x, comp.y, l_mm, w_mm, h_mm, "3d_model_title")

    mh = _TITLE_H_ONLY_RE.search(title_3d)
    if mh:
        h_mm = float(mh.group(1))
        # Estimate footprint XY from pad bounds if available
        l_mm, w_mm = _estimate_xy_from_pads(comp)
        return Component3DEnvelope(comp.comp_id, comp.designator, comp.layer_id, comp.x, comp.y, l_mm, w_mm, h_mm, "3d_model_title")

    for pat, (l_mm, w_mm, h_mm) in _FOOTPRINT_FALLBACK_MM:
        if pat.search(fp_sig):
            return Component3DEnvelope(comp.comp_id, comp.designator, comp.layer_id, comp.x, comp.y, l_mm, w_mm, h_mm, "footprint_heuristic")

    l_mm, w_mm = _estimate_xy_from_pads(comp)
    return Component3DEnvelope(comp.comp_id, comp.designator, comp.layer_id, comp.x, comp.y, l_mm, w_mm, 1.2, "default_smd")


def _estimate_xy_from_pads(comp: ComponentModel) -> Tuple[float, float]:
    if not comp.pads:
        return (2.0, 1.5)
    xs = [p.x for p in comp.pads]
    ys = [p.y for p in comp.pads]
    dx = max((max(xs) - min(xs)) * MIL_TO_MM + 0.8, 1.2)
    dy = max((max(ys) - min(ys)) * MIL_TO_MM + 0.8, 1.0)
    return (round(dx, 2), round(dy, 2))


def analyze_3d_mechanical_clearance(
    project: PcbProjectModel,
    keepout_zones: Optional[List[HeightKeepoutZone]] = None,
) -> Mech3DReport:
    """Compute board 3D height profile and exact 3D interference volumes against enclosure keepout zones."""
    zones = keepout_zones or []
    envelopes = [extract_component_3d_envelope(c) for c in project.components.values()]

    max_top = max((e.height_mm for e in envelopes if e.layer_id == LAYER_TOP), default=0.0)
    max_bot = max((e.height_mm for e in envelopes if e.layer_id == LAYER_BOTTOM), default=0.0)

    interferences: List[Interference3DItem] = []
    findings: List[PhysicsFinding] = []
    total_vol = 0.0

    for z in zones:
        z_box_mm = box(z.x_min_mil * MIL_TO_MM, z.y_min_mil * MIL_TO_MM, z.x_max_mil * MIL_TO_MM, z.y_max_mil * MIL_TO_MM)
        for env in envelopes:
            if env.layer_id != z.layer_id:
                continue
            if env.height_mm <= z.max_height_mm + 1e-4:
                continue
            cx_mm = env.x_mil * MIL_TO_MM
            cy_mm = env.y_mil * MIL_TO_MM
            c_box_mm = box(cx_mm - env.length_mm / 2.0, cy_mm - env.width_mm / 2.0, cx_mm + env.length_mm / 2.0, cy_mm + env.width_mm / 2.0)
            inter = z_box_mm.intersection(c_box_mm)
            if inter.is_empty or inter.area <= 1e-4:
                continue
            excess = round(env.height_mm - z.max_height_mm, 3)
            area_mm2 = round(inter.area, 3)
            vol_mm3 = round(area_mm2 * excess, 3)
            total_vol += vol_mm3
            item = Interference3DItem(
                zone_name=z.name,
                comp_id=env.comp_id,
                designator=env.designator,
                comp_height_mm=env.height_mm,
                zone_limit_mm=z.max_height_mm,
                excess_height_mm=excess,
                overlap_area_mm2=area_mm2,
                interference_volume_mm3=vol_mm3,
                source=env.source,
            )
            interferences.append(item)
            findings.append(
                PhysicsFinding(
                    finding_id=f"MECH3D_{env.designator}_{z.name}",
                    engine="DFM_GEOM",
                    severity="CRITICAL" if excess >= 1.0 else "HIGH",
                    code="MECH_3D_HEIGHT_COLLISION",
                    title=(
                        f"3D 外壳限高干涉：{env.designator} 高度 {env.height_mm:.2f}mm 超出禁区 '{z.name}' 上限 {z.max_height_mm:.2f}mm"
                        f"（干涉体积 {vol_mm3:.2f} mm³）"
                    ),
                    target_ids=[env.comp_id],
                    location_mil=(env.x_mil, env.y_mil),
                    measured_value=vol_mm3,
                    limit_value=0.0,
                    unit="mm³",
                    evidence=(
                        f"3D envelope ({env.length_mm}x{env.width_mm}x{env.height_mm}mm, src={env.source}) "
                        f"overlaps keepout '{z.name}' (limit {z.max_height_mm}mm) by {area_mm2}mm² × {excess}mm = {vol_mm3}mm³"
                    ),
                    recommended_ops=["relocate_decoupling_cap"],
                )
            )

    return Mech3DReport(
        total_components=len(envelopes),
        max_top_height_mm=round(max_top, 2),
        max_bottom_height_mm=round(max_bot, 2),
        total_interference_volume_mm3=round(total_vol, 3),
        envelopes=envelopes,
        interferences=interferences,
        findings=findings,
    )
