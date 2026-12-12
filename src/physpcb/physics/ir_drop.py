"""Engine 1: 2D Nodal Admittance Matrix DC IR-Drop & IPC-2152 Thermal Solver.

Zero commercial EDA software dependencies (pure NumPy + SciPy).
Physical constants transparently exposed for engineering auditability:
- Copper resistivity rho_20 = 1.724e-8 ohm*m, temp coeff alpha = 0.00393 /C
- Copper thickness: 1 oz = 35 um (1.378 mil), 2 oz = 70 um (2.756 mil)
- Via plating thickness: JLCPCB standard 20 um, default board thickness 1.6 mm
- IPC-2152 / IPC-2221 external trace ampacity: I = 0.048 * dT^0.44 * A_mil2^0.725
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from html import escape
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import spsolve
from shapely.affinity import rotate, scale
from shapely.geometry import LineString, Point, Polygon, box
from shapely.geometry.base import BaseGeometry
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_MULTI,
    LAYER_TOP,
    MIL_TO_MM,
    ConstraintLock,
    PadModel,
    PcbProjectModel,
    PhysicsFinding,
    PowerEndpoint,
    PowerSpec,
    TrackModel,
)

RHO_CU_20C = 1.724e-8  # Ohm * m
ALPHA_CU = 0.00393  # 1 / degC
OZ_TO_M = 35e-6  # 1 oz copper = 35 um
OZ_TO_MIL = 1.37795  # 35 um in mil
VIA_PLATING_M = 20e-6  # JLCPCB standard 20 um hole copper plating
MIL_TO_M = 2.54e-5


@dataclass
class BranchMetrics:
    element_id: str
    kind: str  # "TRACK" or "VIA"
    layer_id: int
    start_xy: Tuple[float, float]
    end_xy: Tuple[float, float]
    width_mil: float
    resistance_ohm: float
    current_a: float
    voltage_drop_mv: float
    current_density_a_mm2: float
    temp_rise_c: float


@dataclass
class IrDropReport:
    net_name: str
    copper_oz: float
    nominal_voltage_v: float
    total_load_a: float
    max_drop_mv: float
    max_temp_rise_c: float
    min_node_voltage_v: float
    branch_metrics: List[BranchMetrics] = field(default_factory=list)
    node_voltages: Dict[Tuple[int, float, float], float] = field(default_factory=dict)
    findings: List[PhysicsFinding] = field(default_factory=list)
    feasible: bool = True
    feasibility_notes: List[str] = field(default_factory=list)
    heatmap_svg: str = ""
    constants: Dict[str, Any] = field(
        default_factory=lambda: {
            "rho_cu_20c_ohm_m": RHO_CU_20C,
            "alpha_cu_per_c": ALPHA_CU,
            "via_plating_um": VIA_PLATING_M * 1e6,
            "ipc_k_external": 0.048,
            "ipc_k_internal": 0.024,
        }
    )
    connectivity_verified: bool = True
    endpoints: List[PowerEndpoint] = field(default_factory=list)


def ipc_min_width_mil(current_a: float, max_temp_rise_c: float, copper_oz: float, external: bool = True) -> float:
    """Compute IPC-2221/2152 minimum trace width (mil) for given current and temperature rise."""
    if current_a <= 0 or max_temp_rise_c <= 0:
        return 5.0
    k = 0.048 if external else 0.024
    area_mil2 = (current_a / (k * (max_temp_rise_c ** 0.44))) ** (1.0 / 0.725)
    thickness_mil = copper_oz * OZ_TO_MIL
    return area_mil2 / thickness_mil


def ipc_temp_rise_c(current_a: float, width_mil: float, copper_oz: float, external: bool = True) -> float:
    """Estimate steady-state copper temperature rise (degC) above ambient via IPC model."""
    i_abs = abs(current_a)
    if i_abs < 1e-6:
        return 0.0
    k = 0.048 if external else 0.024
    area_mil2 = max(width_mil * copper_oz * OZ_TO_MIL, 1e-3)
    ratio = i_abs / (k * (area_mil2 ** 0.725))
    return min(ratio ** (1.0 / 0.44), 350.0)


def track_resistance_ohm(length_mil: float, width_mil: float, copper_oz: float, temp_c: float = 25.0) -> float:
    length_m = max(length_mil, 0.1) * MIL_TO_M
    width_m = max(width_mil, 0.5) * MIL_TO_M
    thick_m = max(copper_oz, 0.5) * OZ_TO_M
    rho = RHO_CU_20C * (1.0 + ALPHA_CU * (temp_c - 20.0))
    return rho * length_m / (width_m * thick_m)


def via_resistance_ohm(hole_diam_mil: float, board_thick_mm: float = 1.6, temp_c: float = 25.0) -> float:
    h_m = max(board_thick_mm, 0.4) * 1e-3
    d_m = max(hole_diam_mil, 6.0) * MIL_TO_M
    cross_area = math.pi * max(d_m - VIA_PLATING_M, VIA_PLATING_M) * VIA_PLATING_M
    rho = RHO_CU_20C * (1.0 + ALPHA_CU * (temp_c - 20.0))
    return rho * h_m / cross_area


def _poured_copper(rings: list[list[tuple[float, float]]]) -> BaseGeometry:
    """Interpret nested closed rings by parity and keep separate copper islands."""
    shells = [Polygon(ring) for ring in rings if len(ring) >= 3]
    if any(not shell.is_valid for shell in shells):
        # A guessed repair to an invalid contour can close a real gap.
        return Polygon()
    copper = Polygon()
    for shell in sorted(shells, key=lambda geom: geom.area, reverse=True):
        if shell.area > 0.0:
            copper = copper.symmetric_difference(shell)
    return copper


def _solid_components(geom: BaseGeometry) -> list[Polygon]:
    if isinstance(geom, Polygon):
        return [] if geom.is_empty else [geom]
    return [poly for part in getattr(geom, "geoms", ()) for poly in _solid_components(part)]


def _pad_shape(pad: PadModel) -> BaseGeometry:
    center = Point(pad.x, pad.y)
    w, h = pad.width, pad.height
    if pad.pad_type.upper() in {"ELLIPSE", "CIRCLE"}:
        copper = scale(center.buffer(1.0), w / 2.0, h / 2.0)
    elif pad.pad_type.upper() == "OVAL" and w != h:
        span = abs(w - h) / 2.0
        if w >= h:
            axis = LineString([(pad.x - span, pad.y), (pad.x + span, pad.y)])
        else:
            axis = LineString([(pad.x, pad.y - span), (pad.x, pad.y + span)])
        copper = axis.buffer(min(w, h) / 2.0)
    elif pad.pad_type.upper() == "OVAL":
        copper = center.buffer(w / 2.0)
    elif pad.pad_type.upper() == "RECT":
        copper = box(pad.x - w / 2.0, pad.y - h / 2.0, pad.x + w / 2.0, pad.y + h / 2.0)
    else:
        return Polygon()
    copper = rotate(copper, pad.angle, origin=(pad.x, pad.y))
    if pad.hole_diameter > 0:
        copper = copper.difference(center.buffer(pad.hole_diameter / 2.0))
    return copper


@dataclass
class _CopperElement:
    element_id: str
    kind: str
    layer_id: int
    shape: BaseGeometry
    xy: tuple[float, float]
    track: TrackModel | None = None


def _dist_pt_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> Tuple[float, float, float]:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 < 1e-9:
        return (math.hypot(px - x1, py - y1), x1, y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    qx, qy = x1 + t * dx, y1 + t * dy
    return (math.hypot(px - qx, py - qy), qx, qy)


def _color_for_ratio(r: float) -> str:
    """Blue -> Cyan -> Green -> Yellow -> Red heatmap palette."""
    r = max(0.0, min(1.0, r))
    if r < 0.25:
        t = r / 0.25
        R, G, B = 30, int(100 + 155 * t), 240
    elif r < 0.5:
        t = (r - 0.25) / 0.25
        R, G, B = int(30 + 30 * t), 235, int(240 - 180 * t)
    elif r < 0.75:
        t = (r - 0.5) / 0.25
        R, G, B = int(60 + 190 * t), int(235 - 35 * t), 40
    else:
        t = (r - 0.75) / 0.25
        R, G, B = 250, int(200 - 165 * t), 35
    return f"#{R:02x}{G:02x}{B:02x}"


def _ordered_active_copper_layers(project: PcbProjectModel, layer_ids: set[int]) -> List[int]:
    """Order copper layers by stack position, falling back to layer IDs."""
    active = set(layer_ids) | {LAYER_TOP, LAYER_BOTTOM}

    def stack_key(layer_id: int) -> Tuple[int, int, int]:
        if layer_id == LAYER_TOP:
            return (0, 0, layer_id)
        if layer_id == LAYER_BOTTOM:
            return (2, 0, layer_id)
        layer = project.layers.get(layer_id)
        return (1, int(layer.z_index) if layer is not None else int(layer_id), layer_id)

    return sorted(active, key=stack_key)


def render_ir_heatmap_svg(
    project: PcbProjectModel,
    branches: List[BranchMetrics],
    title: str,
    max_drop_mv: float,
    max_temp_c: float,
    limit_temp_c: float,
    endpoints: Optional[List[PowerEndpoint]] = None,
    *,
    verified: bool = True,
) -> str:
    """Render an inline self-contained SVG overlay of board outline, pads, and thermal/IR branches."""
    xs: List[float] = [p[0] for p in project.board_outline]
    ys: List[float] = [p[1] for p in project.board_outline]
    for b in branches:
        xs.extend([b.start_xy[0], b.end_xy[0]])
        ys.extend([b.start_xy[1], b.end_xy[1]])
    for endpoint in endpoints or ():
        xs.append(endpoint.xy_mil[0])
        ys.append(endpoint.xy_mil[1])
    if not xs or not ys:
        return "<svg xmlns='http://www.w3.org/2000/svg' width='600' height='300'></svg>"

    min_x, max_x = min(xs) - 60, max(xs) + 60
    min_y, max_y = min(ys) - 60, max(ys) + 60
    span_x = max(max_x - min_x, 100.0)
    span_y = max(max_y - min_y, 100.0)
    svg_w, svg_h = 720, 420
    pad_l, pad_t, pad_r, pad_b = 30, 44, 30, 48
    scale = min((svg_w - pad_l - pad_r) / span_x, (svg_h - pad_t - pad_b) / span_y)

    def tx(x: float) -> float:
        return pad_l + (x - min_x) * scale

    def ty(y: float) -> float:
        # Flip Y so EasyEDA Y-up renders naturally top-to-bottom
        return svg_h - pad_b - (y - min_y) * scale

    subtitle = f"Max Drop: {max_drop_mv:.1f} mV | Peak dT: +{max_temp_c:.1f} C" if verified else "未验证"
    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="20" y="26" fill="#f8fafc" font-size="14" font-weight="600">{escape(title)} '
        f'| {subtitle}</text>',
    ]

    # Board outline
    if project.board_outline:
        pts = " ".join(f"{tx(x):.1f},{ty(y):.1f}" for x, y in project.board_outline)
        parts.append(f'<polygon points="{pts}" fill="#1e293b" stroke="#64748b" stroke-width="1.5"/>')

    # Dim background non-target tracks
    branch_ids = {b.element_id for b in branches}
    for tr in project.tracks.values():
        if tr.line_id in branch_ids:
            continue
        sw = max(1.0, tr.width * scale)
        parts.append(
            f'<line x1="{tx(tr.start_x):.1f}" y1="{ty(tr.start_y):.1f}" '
            f'x2="{tx(tr.end_x):.1f}" y2="{ty(tr.end_y):.1f}" '
            f'stroke="#334155" stroke-width="{sw:.1f}" stroke-linecap="round"/>'
        )

    # Component pads
    for pad in project.all_pads():
        pw = max(4.0, pad.width * scale)
        ph = max(4.0, pad.height * scale)
        parts.append(
            f'<rect x="{tx(pad.x)-pw/2:.1f}" y="{ty(pad.y)-ph/2:.1f}" '
            f'width="{pw:.1f}" height="{ph:.1f}" rx="1.5" fill="#475569" stroke="#94a3b8" stroke-width="0.6"/>'
        )

    # Colored physical branches
    denom = max(limit_temp_c * 1.4, max_temp_c, 10.0)
    hottest: Optional[BranchMetrics] = None
    for b in branches:
        ratio = b.temp_rise_c / denom
        col = _color_for_ratio(ratio)
        if b.kind == "TRACK":
            sw = max(2.8, b.width_mil * scale)
            dash = ' stroke-dasharray="6,3"' if b.layer_id == LAYER_BOTTOM else ""
            parts.append(
                f'<line x1="{tx(b.start_xy[0]):.1f}" y1="{ty(b.start_xy[1]):.1f}" '
                f'x2="{tx(b.end_xy[0]):.1f}" y2="{ty(b.end_xy[1]):.1f}" '
                f'stroke="{col}" stroke-width="{sw:.1f}" stroke-linecap="round"{dash}/>'
            )
        else:
            r_px = max(3.5, b.width_mil * 0.5 * scale)
            parts.append(
                f'<circle cx="{tx(b.start_xy[0]):.1f}" cy="{ty(b.start_xy[1]):.1f}" '
                f'r="{r_px:.1f}" fill="{col}" stroke="#ffffff" stroke-width="1"/>'
            )
        if hottest is None or b.temp_rise_c > hottest.temp_rise_c:
            hottest = b

    # Callout on hottest segment
    if hottest and hottest.temp_rise_c > 1.0:
        mx = (hottest.start_xy[0] + hottest.end_xy[0]) / 2.0
        my = (hottest.start_xy[1] + hottest.end_xy[1]) / 2.0
        parts.append(
            f'<circle cx="{tx(mx):.1f}" cy="{ty(my):.1f}" r="11" fill="none" '
            'stroke="#ef4444" stroke-width="2" stroke-dasharray="3,2"/>'
        )
        parts.append(
            f'<text x="{tx(mx)+14:.1f}" y="{ty(my)+4:.1f}" fill="#fca5a5" font-size="11" font-weight="600">'
            f'HOTSPOT +{hottest.temp_rise_c:.1f}C ({hottest.width_mil:.0f}mil, {hottest.current_a:.2f}A)</text>'
        )

    # Terminal labels use the confirmed contact location, including when
    # contacts are known and the path between them is open.
    for terminal in endpoints or ():
        x, y = tx(terminal.xy_mil[0]), ty(terminal.xy_mil[1])
        role = "供电" if terminal.role == "source" else "负载"
        color = "#60a5fa" if terminal.role == "source" else "#fbbf24"
        label = escape(f"{role} {terminal.label} · {terminal.current_a:g} A")
        align_to_right = x <= svg_w * 0.6
        label_x = x + 9 if align_to_right else x - 9
        anchor = "start" if align_to_right else "end"
        parts.append(
            f'<g><title>{label} · L{terminal.layer_id}</title>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" stroke="#0f172a" stroke-width="1.5"/>'
            f'<text x="{label_x:.1f}" y="{y-8:.1f}" text-anchor="{anchor}" fill="{color}" font-size="11">'
            f'{label}</text></g>'
        )

    # Legend gradient bar
    bar_x, bar_y, bar_w = 20, svg_h - 24, 200
    for i in range(20):
        c = _color_for_ratio(i / 19.0)
        parts.append(f'<rect x="{bar_x + i * (bar_w/20):.1f}" y="{bar_y}" width="{bar_w/20 + 0.5:.1f}" height="8" fill="{c}"/>')
    parts.append(f'<text x="{bar_x}" y="{bar_y - 4}" fill="#94a3b8" font-size="10">0 C</text>')
    parts.append(f'<text x="{bar_x + bar_w - 28}" y="{bar_y - 4}" fill="#fca5a5" font-size="10">+{denom:.0f} C</text>')
    parts.append('<text x="245" y="' + str(bar_y + 7) + '" fill="#94a3b8" font-size="10">Solid: Top Layer | Dashed: Bottom Shunt | Circle: Via</text>')
    parts.append("</svg>")
    return "".join(parts)


def solve_ir_drop(
    project: PcbProjectModel,
    spec: PowerSpec,
    lock: Optional[ConstraintLock] = None,
) -> IrDropReport:
    """Solve 2D DC IR-Drop & steady-state IPC-2152 thermal profile on target power net."""
    copper_oz = spec.copper_oz or project.copper_oz or 1.0
    net_tracks = sorted((t for t in project.tracks.values() if t.net_name == spec.net_name),
                        key=lambda t: t.line_id)
    net_vias = sorted((v for v in project.vias.values() if v.net_name == spec.net_name),
                      key=lambda v: v.via_id)
    net_pads = sorted((p for p in project.all_pads() if p.net_name == spec.net_name), key=lambda p: p.pad_id)
    endpoints: list[PowerEndpoint] = []

    try:
        load_currents = [float(ld.get("current_a", 0.0)) for ld in spec.loads]
        load_heat = [float(ld.get("heat_w", 0.0)) for ld in spec.loads]
    except (TypeError, ValueError, OverflowError):
        load_currents, load_heat = [math.nan], [math.nan]
    valid_currents = all(math.isfinite(current) and current >= 0.0 for current in load_currents)
    total_load_a = sum(load_currents) if valid_currents else 0.0

    # Feasibility pre-check (e.g., Case 5: physically impossible current under hard lock)
    feas_notes: List[str] = []
    findings: List[PhysicsFinding] = []
    req_w_mil = ipc_min_width_mil(total_load_a, spec.max_temp_rise_c, copper_oz, external=True)
    max_existing_w = max((t.width for t in net_tracks), default=0.0)
    feasible = True
    if lock and lock.forbid_trace_widening and lock.forbid_layer_change and total_load_a > 0:
        if max_existing_w < req_w_mil * 0.7:
            feasible = False
            feas_notes = [
                f"IPC-2152 minimum required width for {total_load_a:.1f}A at +{spec.max_temp_rise_c:.0f}C ({copper_oz}oz) "
                f"is {req_w_mil:.1f} mil ({req_w_mil * MIL_TO_MM:.2f} mm), but existing max width is "
                f"{max_existing_w:.1f} mil ({max_existing_w * MIL_TO_MM:.2f} mm) and both widening & layer-change are locked.",
                "Option 1: Upgrade copper thickness to 2 oz or 3 oz at JLCPCB.",
                "Option 2: Release layer-change lock to allow parallel bottom-layer shunt + via array.",
                "Option 3: Expose solder mask window (open-window tinning) or add copper busbar.",
            ]
            findings.append(
                PhysicsFinding(
                    finding_id="FEAS_001",
                    engine="FEASIBILITY",
                    severity="CRITICAL",
                    code="PHYSICALLY_INFEASIBLE",
                    title=f"物理极限无解：{spec.net_name} 需 {req_w_mil:.1f} mil 线宽但约束锁禁止加宽与换层",
                    net_name=spec.net_name,
                    target_ids=[t.line_id for t in net_tracks],
                    measured_value=round(max_existing_w, 2),
                    limit_value=round(req_w_mil, 2),
                    unit="mil",
                    evidence=" | ".join(feas_notes),
                    recommended_ops=["REJECT_INFEASIBLE"],
                )
            )

    def unverified_report(code: str, message: str) -> IrDropReport:
        return IrDropReport(
            net_name=spec.net_name,
            copper_oz=copper_oz,
            nominal_voltage_v=spec.nominal_voltage_v,
            total_load_a=total_load_a,
            max_drop_mv=0.0,
            max_temp_rise_c=0.0,
            min_node_voltage_v=0.0,
            findings=[*findings, PhysicsFinding(
                finding_id=f"IR_{spec.net_name}_{code}",
                engine="IR_DROP",
                severity="CRITICAL",
                code=code,
                title=message,
                net_name=spec.net_name,
                evidence=message,
            )],
            feasible=feasible,
            connectivity_verified=False,
            feasibility_notes=feas_notes,
            endpoints=endpoints,
            heatmap_svg=render_ir_heatmap_svg(
                project, [], f"DC IR-Drop ({spec.net_name})", 0, 0, spec.max_temp_rise_c, endpoints, verified=False,
            ) if endpoints else "",
        )

    if not valid_currents:
        return unverified_report("POWER_LOAD_INVALID", "负载电流必须为有限的非负数")
    if not all(math.isfinite(heat) and heat >= 0.0 for heat in load_heat):
        return unverified_report("POWER_LOAD_INVALID", "负载耗散功率必须为有限的非负数")

    net_planes = [
        (pour.pour_id, pour.layer_id, poly)
        for _, pour in sorted(project.pours.items()) if pour.net_name == spec.net_name
        for poly in _solid_components(_poured_copper(
            pour.filled_polygons if pour.connectivity_polygons is None else pour.connectivity_polygons,
        ))
    ] + [
        (fill.fill_id, fill.layer_id, poly)
        for _, fill in sorted(project.fill_regions.items()) if fill.net_name == spec.net_name
        for poly in _solid_components(_poured_copper(
            fill.polygons if fill.connectivity_polygons is None else fill.connectivity_polygons,
        ))
    ]

    if not net_tracks and not net_vias and not net_pads and not net_planes:
        code = "POWER_NET_COPPER_MISSING"
        message = f"目标电源网 {spec.net_name} 缺少可验证的铜几何"
        return unverified_report(code, message)

    node_idx: Dict[Tuple[int, float, float, str], int] = {}
    node_list: List[Tuple[int, float, float]] = []

    def get_node(layer_id: int, xy: tuple[float, float], terminal: str) -> int:
        # A node key is local to a copper element. Sharing coordinates does not
        # imply an electrical connection, including on a single copper layer.
        x, y = round(xy[0], 7), round(xy[1], 7)
        key = (layer_id, x, y, terminal)
        idx = node_idx.get(key)
        if idx is None:
            idx = len(node_list)
            node_idx[key] = idx
            node_list.append((layer_id, x, y))
        return idx

    def add_branch(kind: str, element: _CopperElement, u: int, v: int, *, width_mil: float = 0.0,
                   length_mil: float | None = None, resistance: float | None = None) -> None:
        if u == v:
            return
        start_xy = node_list[u][1:]
        end_xy = node_list[v][1:]
        raw_branches.append({
            "element_id": element.element_id,
            "kind": kind,
            "layer_id": element.layer_id,
            "u": u,
            "v": v,
            "start_xy": start_xy,
            "end_xy": end_xy,
            "length_mil": math.dist(start_xy, end_xy) if length_mil is None else length_mil,
            "width_mil": width_mil,
            "r_override": resistance,
            "temp_c": 25.0,
        })

    raw_branches: List[Dict[str, Any]] = []
    active_layers = _ordered_active_copper_layers(
        project, {t.layer_id for t in net_tracks} | {p.layer_id for p in net_pads if p.layer_id != LAYER_MULTI}
        | {layer_id for _, layer_id, _ in net_planes},
    )
    elements: List[_CopperElement] = []
    elements_by_layer: dict[int, list[int]] = {lid: [] for lid in active_layers}
    element_nodes: dict[int, set[int]] = {}
    pad_elements: dict[str, list[int]] = {}
    plated_contacts: dict[tuple[float, float], list[set[int]]] = {}

    def add_element(element: _CopperElement) -> int:
        idx = len(elements)
        elements.append(element)
        elements_by_layer[element.layer_id].append(idx)
        element_nodes[idx] = set()
        return idx

    def attach(idx: int, point: Point) -> int:
        element = elements[idx]
        if element.track is not None:
            tr = element.track
            _, nx, ny = _dist_pt_seg(point.x, point.y, tr.start_x, tr.start_y, tr.end_x, tr.end_y)
        else:
            nx, ny = (point.x, point.y) if element.kind == "PLANE" else element.xy
        node = get_node(element.layer_id, (nx, ny), str(idx))
        element_nodes[idx].add(node)
        return node

    for tr in net_tracks:
        line = LineString([(tr.start_x, tr.start_y), (tr.end_x, tr.end_y)])
        idx = add_element(
            _CopperElement(tr.line_id, "TRACK", tr.layer_id, line.buffer(tr.width / 2), (tr.start_x, tr.start_y), tr)
        )
        attach(idx, Point(tr.start_x, tr.start_y))
        attach(idx, Point(tr.end_x, tr.end_y))

    for pad in net_pads:
        shape = _pad_shape(pad)
        if shape.is_empty:
            continue
        layers = active_layers if pad.layer_id == LAYER_MULTI and pad.hole_diameter > 0 else [pad.layer_id]
        nums: list[int] = []
        for lid in layers:
            if lid not in elements_by_layer:
                continue
            nums.append(add_element(_CopperElement(pad.pad_id, "PAD", lid, shape, (pad.x, pad.y))))
        pad_elements[pad.pad_id] = nums
        if len(nums) > 1:
            plated_contacts.setdefault((pad.x, pad.y), []).append({elements[idx].layer_id for idx in nums})
        for a, b in zip(nums, nums[1:]):
            p = Point(pad.x, pad.y)
            add_branch("VIA", elements[a], attach(a, p), attach(b, p), width_mil=pad.hole_diameter)

    for via in net_vias:
        # Only through vias have an unambiguous barrel span in this model.
        if via.via_type.upper() != "NORMAL":
            continue
        center = Point(via.x, via.y)
        unused = {str(layer) for layer in via.raw.get("unusedInnerLayers") or []}
        ring = center.buffer(via.via_diameter / 2).difference(center.buffer(via.hole_diameter / 2))
        attachable = [lid for lid in active_layers if str(lid) not in unused]
        nums = [add_element(_CopperElement(via.via_id, "VIA", lid, ring, (via.x, via.y))) for lid in attachable]
        if len(nums) > 1 and not ring.is_empty:
            plated_contacts.setdefault((via.x, via.y), []).append(set(attachable))
        for a, b in zip(nums, nums[1:]):
            add_branch("VIA", elements[a], attach(a, center), attach(b, center), width_mil=via.hole_diameter)

    for region_id, lid, poly in net_planes:
        point = poly.representative_point()
        add_element(_CopperElement(region_id, "PLANE", lid, poly, (point.x, point.y)))

    tree_by_layer = {lid: STRtree([elements[idx].shape for idx in indices])
                     for lid, indices in elements_by_layer.items()}
    for lid, indices in elements_by_layer.items():
        tree = tree_by_layer[lid]
        for local_idx, idx in enumerate(indices):
            element = elements[idx]
            for other_local_idx in tree.query(element.shape, predicate="intersects"):
                if other_local_idx <= local_idx:
                    continue
                other_idx = indices[other_local_idx]
                other = elements[other_idx]
                overlap = element.shape.intersection(other.shape)
                if overlap.is_empty or (overlap.area == 0.0 and overlap.length == 0.0):
                    # A single ideal tangent point has no conductive cross-section.
                    continue
                if element.track is not None and other.track is not None:
                    # Nearest centerline points approximate the two places where
                    # overlapping routed tracks exchange current.
                    first_line = LineString([(element.track.start_x, element.track.start_y),
                                             (element.track.end_x, element.track.end_y)])
                    second_line = LineString([(other.track.start_x, other.track.start_y),
                                              (other.track.end_x, other.track.end_y)])
                    first_contact, second_contact = nearest_points(first_line, second_line)
                else:
                    first_contact = second_contact = overlap.representative_point()
                u = attach(idx, first_contact)
                v = attach(other_idx, second_contact)
                add_branch("BOND", element, u, v)

    def coord_nodes(xy: tuple[float, float], lid: int | None = None) -> list[int]:
        try:
            x, y = map(float, xy)
            layer_filter = int(lid) if lid is not None else None
        except (TypeError, ValueError, OverflowError):
            return []
        if not math.isfinite(x) or not math.isfinite(y):
            return []
        pt = Point(x, y)
        nodes: list[int] = []
        for layer, indices in elements_by_layer.items():
            if layer_filter is not None and layer != layer_filter:
                continue
            intersecting = {indices[local_idx] for local_idx in tree_by_layer[layer].query(pt, predicate="intersects")}
            # Coordinates often use a drill center to identify a plated terminal.
            intersecting.update(
                idx for idx in indices if elements[idx].kind in {"PAD", "VIA"} and elements[idx].xy == (x, y)
            )
            nodes.extend(attach(idx, pt) for idx in sorted(intersecting))
        return nodes

    def resolve_terminal(
        role: str, current: float, *, xy: tuple[float, float] | None = None, layer_id: int | None = None,
        designator: str | None = None, pin: str | None = None, pad_id: str | None = None,
        heat_w: float = 0.0,
    ) -> tuple[list[int], tuple[str, str] | None]:
        role_name = "供电端" if role == "source" else "负载端"
        code_prefix = f"POWER_{role.upper()}"
        label = str(pad_id or designator or xy or "")
        pad = None
        if xy is not None and (pad_id or designator or pin is not None):
            return [], (f"{code_prefix}_CONFIRMATION_REQUIRED",
                        f"电源网 {spec.net_name} 的{role_name}同时指定了焊盘与坐标，请保留一种")
        if pad_id or designator:
            # A designator can identify the terminal only when it has a
            # unique matching pad on this net. Routing order carries no role.
            matches = [
                candidate for candidate in net_pads
                if (not pad_id or candidate.pad_id == pad_id)
                and (not designator or candidate.designator.strip().upper() == str(designator).strip().upper())
                and (pin is None or candidate.num == str(pin))
            ]
            if len(matches) > 1:
                choices = "、".join(f"{p.designator}.{p.num} [{p.pad_id}]" for p in matches[:8])
                if len(matches) > 8:
                    choices += f" 等 {len(matches)} 项"
                return [], (f"{code_prefix}_CONFIRMATION_REQUIRED",
                            f"请确认电源网 {spec.net_name} 的{role_name}焊盘，候选为 {choices}")
            if matches:
                pad = matches[0]
            nodes = [
                attach(idx, Point(pad.x, pad.y))
                for idx in pad_elements.get(pad.pad_id, [])
                if layer_id is None or elements[idx].layer_id == layer_id
            ] if pad else []
        elif xy is not None:
            nodes = coord_nodes(xy, layer_id)
            layers = sorted({node_list[node][0] for node in nodes})
            if len(layers) > 1:
                contacts = plated_contacts.get(tuple(map(float, xy)), [])
                if len(contacts) != 1 or not set(layers) <= contacts[0]:
                    return [], (f"{code_prefix}_CONFIRMATION_REQUIRED",
                                f"电源网 {spec.net_name} 的{role_name}坐标 {label} 命中多个铜层 {layers}，请指定层或焊盘")
        else:
            return [], (f"{code_prefix}_CONFIRMATION_REQUIRED",
                        f"请确认电源网 {spec.net_name} 的{role_name}焊盘或铜坐标")
        if not nodes:
            return [], (f"{code_prefix}_UNRESOLVED", f"找不到电源网 {spec.net_name} 上{role_name} {label} 的铜接点")
        if pad:
            label = f"{pad.designator}.{pad.num}" if pad.component_id else pad.pad_id
            terminal_xy = (pad.x, pad.y)
        else:
            terminal_xy = (float(xy[0]), float(xy[1]))
            label = f"({terminal_xy[0]:g}, {terminal_xy[1]:g}) mil"
        endpoint_role = "source" if role == "source" else "load"
        endpoints.append(PowerEndpoint(endpoint_role, label, terminal_xy, node_list[nodes[0]][0], current,
                                       pad.pad_id if pad else "", heat_w))
        return nodes, None

    source_nodes, error = resolve_terminal(
        "source", total_load_a, xy=spec.source_xy, layer_id=spec.source_layer_id,
        designator=spec.source_designator, pin=spec.source_pin, pad_id=spec.source_pad_id,
    )
    if error is not None:
        return unverified_report(*error)
    src_node = source_nodes[0]
    src_xy = node_list[src_node][1:]

    load_targets: list[tuple[str, float, list[int]]] = []
    for ld, current, heat in zip(spec.loads, load_currents, load_heat):
        if current == heat == 0:
            continue
        targets, error = resolve_terminal(
            "load", current, xy=ld.get("xy"), layer_id=ld.get("layer_id"), designator=ld.get("designator"),
            pin=ld.get("pin"), pad_id=ld.get("pad_id"), heat_w=heat,
        )
        if error is not None:
            return unverified_report(*error)
        if current > 0:
            load_targets.append((endpoints[-1].label, current, targets))
    if not load_targets:
        return unverified_report("POWER_LOAD_UNSPECIFIED", f"电源网 {spec.net_name} 缺少正电流负载")

    # Build branches between the verified copper contacts of each trace and plane.
    sheet_resistance = RHO_CU_20C / (max(copper_oz, 0.5) * OZ_TO_M)
    for idx, element in enumerate(elements):
        nodes = element_nodes[idx]
        if element.track is not None:
            tr = element.track
            dx, dy = tr.end_x - tr.start_x, tr.end_y - tr.start_y
            sequence = sorted(nodes, key=lambda n: (node_list[n][1] - tr.start_x) * dx
                              + (node_list[n][2] - tr.start_y) * dy)
            for a, b in zip(sequence, sequence[1:]):
                add_branch("TRACK", element, a, b, width_mil=tr.width)
        elif element.kind == "PLANE" and len(nodes) >= 2:
            hub = get_node(element.layer_id, element.xy, str(idx))
            for terminal in sorted(nodes):
                distance = max(math.dist(node_list[terminal][1:], element.xy), 10.0)
                spreading = max(0.0005, sheet_resistance / math.pi * math.log(max(distance / 12.0, 2.0)))
                add_branch("PLANE", element, hub, terminal, resistance=spreading)

    neighbors: dict[int, set[int]] = {}
    for branch in raw_branches:
        neighbors.setdefault(branch["u"], set()).add(branch["v"])
        neighbors.setdefault(branch["v"], set()).add(branch["u"])
    reachable = {src_node}
    queue = deque([src_node])
    while queue:
        node = queue.popleft()
        for neighbor in neighbors.get(node, set()) - reachable:
            reachable.add(neighbor)
            queue.append(neighbor)
    if not set(source_nodes) <= reachable:
        return unverified_report("POWER_SOURCE_AMBIGUOUS", f"电源网 {spec.net_name} 的候选供电点位于不同铜岛")

    load_injections: Dict[int, float] = {}
    for label, current, targets in load_targets:
        if not set(targets) <= reachable:
            return unverified_report(
                "POWER_LOAD_DISCONNECTED", f"电源网 {spec.net_name} 的负载 {label} 与供电起点没有可验证的铜连接",
            )
        target = next((node for node in targets if node_list[node] != node_list[src_node]), None)
        if target is None:
            return unverified_report("POWER_LOAD_AT_SOURCE", f"负载 {label} 与电源网 {spec.net_name} 的起点落在同一求解节点")
        load_injections[target] = load_injections.get(target, 0.0) + current

    # Solve only the connected component containing the source. Discarded
    # floating components receive no invented leakage or load currents.
    index_map = {node: idx for idx, node in enumerate(sorted(reachable))}
    node_list = [node_list[node] for node in sorted(reachable)]
    src_node = index_map[src_node]
    load_injections = {index_map[node]: value for node, value in load_injections.items()}
    raw_branches = [branch for branch in raw_branches if branch["u"] in reachable and branch["v"] in reachable]
    for branch in raw_branches:
        branch["u"] = index_map[branch["u"]]
        branch["v"] = index_map[branch["v"]]

    n_nodes = len(node_list)
    voltages = np.full(n_nodes, spec.nominal_voltage_v, dtype=float)

    # 2-pass electro-thermal coupled solve
    for _ in range(2):
        G = lil_matrix((n_nodes, n_nodes), dtype=float)
        I_vec = np.zeros(n_nodes, dtype=float)

        for br in raw_branches:
            if br["kind"] == "TRACK":
                r = track_resistance_ohm(br["length_mil"], br["width_mil"], copper_oz, br["temp_c"])
            elif br["kind"] == "VIA":
                r = via_resistance_ohm(br["width_mil"], project.board_thickness_mm, br["temp_c"])
            elif br["kind"] == "PLANE":
                r = float(br.get("r_override", 0.002))
            else:
                r = 1e-4  # ideal pad/via bond
            br["r_ohm"] = max(r, 1e-6)
            g = 1.0 / br["r_ohm"]
            u, v = br["u"], br["v"]
            G[u, u] += g
            G[v, v] += g
            G[u, v] -= g
            G[v, u] -= g

        for lnode, curr in load_injections.items():
            I_vec[lnode] -= curr

        # Dirichlet boundary condition at voltage source node
        G[src_node, :] = 0.0
        G[src_node, src_node] = 1.0
        I_vec[src_node] = spec.nominal_voltage_v

        voltages = spsolve(G.tocsr(), I_vec)
        if not np.isfinite(voltages).all():
            return unverified_report("POWER_SOLVE_INCOMPLETE", f"电源网 {spec.net_name} 的压降矩阵没有得到有限解")

        for br in raw_branches:
            dv = abs(float(voltages[br["u"]] - voltages[br["v"]]))
            curr = dv / br["r_ohm"]
            if br["kind"] == "TRACK":
                ext = br["layer_id"] in (LAYER_TOP, LAYER_BOTTOM)
                dt = ipc_temp_rise_c(curr, br["width_mil"], copper_oz, external=ext)
            elif br["kind"] == "VIA":
                # Approximate equivalent trace width for plated barrel circumference
                eq_w = math.pi * br["width_mil"] * (VIA_PLATING_M / (copper_oz * OZ_TO_M))
                dt = ipc_temp_rise_c(curr, eq_w, copper_oz, external=False)
            else:
                dt = 0.0
            br["temp_c"] = 25.0 + dt
            br["current_a"] = curr
            br["dv_mv"] = dv * 1000.0
            br["dt_c"] = dt

    # Aggregate branch metrics (combine split sub-segments back per track ID for reporting)
    branch_metrics: List[BranchMetrics] = []
    max_temp_c = 0.0
    for br in raw_branches:
        if br["kind"] in ("BOND", "PLANE"):
            continue
        area_mm2 = (
            (br["width_mil"] * MIL_TO_MM) * (copper_oz * 0.035)
            if br["kind"] == "TRACK"
            else math.pi * (br["width_mil"] * MIL_TO_MM) * 0.020
        )
        j_val = br["current_a"] / max(area_mm2, 1e-5)
        max_temp_c = max(max_temp_c, br["dt_c"])
        branch_metrics.append(
            BranchMetrics(
                element_id=br["element_id"],
                kind=br["kind"],
                layer_id=br["layer_id"],
                start_xy=br["start_xy"],
                end_xy=br["end_xy"],
                width_mil=br["width_mil"],
                resistance_ohm=round(br["r_ohm"], 6),
                current_a=round(br["current_a"], 4),
                voltage_drop_mv=round(br["dv_mv"], 3),
                current_density_a_mm2=round(j_val, 2),
                temp_rise_c=round(br["dt_c"], 2),
            )
        )

    # The solve is restricted to the source-connected component and loaded terminals.
    min_v = min(float(voltages[node]) for node in load_injections)
    max_drop_mv = max(0.0, (spec.nominal_voltage_v - min_v) * 1000.0)

    # Emit actionable physics findings
    if max_drop_mv > spec.max_drop_mv:
        worst_tracks = sorted(
            [b for b in branch_metrics if b.kind == "TRACK"],
            key=lambda x: x.voltage_drop_mv,
            reverse=True,
        )[:3]
        if worst_tracks:
            worst = worst_tracks[0]
            bottleneck = f"{worst.element_id} ({worst.width_mil:.1f}mil, dV={worst.voltage_drop_mv:.1f}mV)"
        else:
            bottleneck = "N/A"
        findings.append(
            PhysicsFinding(
                finding_id=f"IR_{spec.net_name}_DROP",
                engine="IR_DROP",
                severity="CRITICAL" if max_drop_mv > spec.max_drop_mv * 2 else "HIGH",
                code="IR_DROP_EXCEEDED",
                title=f"电源网 {spec.net_name} 压降超标：{max_drop_mv:.1f} mV > 上限 {spec.max_drop_mv:.1f} mV",
                net_name=spec.net_name,
                target_ids=list(dict.fromkeys(b.element_id for b in worst_tracks)),
                location_mil=worst_tracks[0].start_xy if worst_tracks else src_xy,
                measured_value=round(max_drop_mv, 2),
                limit_value=spec.max_drop_mv,
                unit="mV",
                evidence=(
                    f"Nodal G*V=I ({copper_oz}oz Cu, total load {total_load_a:.2f}A): "
                    f"V_min={min_v:.3f}V vs V_nom={spec.nominal_voltage_v:.2f}V; "
                    f"top bottleneck track={bottleneck}"
                ),
                recommended_ops=["widen_trace_in_corridor", "add_parallel_layer_shunt", "add_via_array"],
            )
        )

    for b in sorted(branch_metrics, key=lambda x: x.temp_rise_c, reverse=True):
        if b.temp_rise_c > spec.max_temp_rise_c:
            code = "VIA_CURRENT_OVERLOAD" if b.kind == "VIA" else "TRACE_THERMAL_HOTSPOT"
            ops = ["add_via_array"] if b.kind == "VIA" else ["widen_trace_in_corridor", "add_parallel_layer_shunt"]
            findings.append(
                PhysicsFinding(
                    finding_id=f"TH_{b.element_id[:8]}",
                    engine="IR_DROP",
                    severity="CRITICAL" if b.temp_rise_c > spec.max_temp_rise_c * 1.8 else "HIGH",
                    code=code,
                    title=f"{'过孔' if b.kind=='VIA' else '走线'} {b.element_id[:8]} 温升超标：+{b.temp_rise_c:.1f}°C（电流 {b.current_a:.2f}A）",
                    net_name=spec.net_name,
                    target_ids=[b.element_id],
                    location_mil=b.start_xy,
                    measured_value=b.temp_rise_c,
                    limit_value=spec.max_temp_rise_c,
                    unit="°C",
                    evidence=(
                        f"IPC-2152 thermal rise +{b.temp_rise_c:.1f}C > +{spec.max_temp_rise_c:.0f}C "
                        f"on {b.kind} {b.element_id} (width/hole={b.width_mil:.1f}mil, I={b.current_a:.2f}A, "
                        f"J={b.current_density_a_mm2:.1f}A/mm^2)"
                    ),
                    recommended_ops=ops,
                )
            )
            if len(findings) >= 6:
                break

    svg = render_ir_heatmap_svg(
        project=project,
        branches=branch_metrics,
        title=f"DC IR-Drop & Thermal Field ({spec.net_name}, {copper_oz}oz)",
        max_drop_mv=max_drop_mv,
        max_temp_c=max_temp_c,
        limit_temp_c=spec.max_temp_rise_c,
        endpoints=endpoints,
    )

    return IrDropReport(
        net_name=spec.net_name,
        copper_oz=copper_oz,
        nominal_voltage_v=spec.nominal_voltage_v,
        total_load_a=round(total_load_a, 3),
        max_drop_mv=round(max_drop_mv, 2),
        max_temp_rise_c=round(max_temp_c, 2),
        min_node_voltage_v=round(min_v, 4),
        branch_metrics=branch_metrics,
        node_voltages={node_list[i]: round(float(voltages[i]), 5) for i in range(n_nodes)},
        findings=findings,
        feasible=feasible,
        feasibility_notes=feas_notes,
        heatmap_svg=svg,
        endpoints=endpoints,
    )
