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
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import spsolve

from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_TOP,
    MIL_TO_MM,
    ConstraintLock,
    PcbProjectModel,
    PhysicsFinding,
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


def _snap_key(layer_id: int, x: float, y: float, grid: float = 2.0) -> Tuple[int, float, float]:
    return (int(layer_id), round(x / grid) * grid, round(y / grid) * grid)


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


def render_ir_heatmap_svg(
    project: PcbProjectModel,
    branches: List[BranchMetrics],
    title: str,
    max_drop_mv: float,
    max_temp_c: float,
    limit_temp_c: float,
) -> str:
    """Render an inline self-contained SVG overlay of board outline, pads, and thermal/IR branches."""
    xs: List[float] = [p[0] for p in project.board_outline]
    ys: List[float] = [p[1] for p in project.board_outline]
    for b in branches:
        xs.extend([b.start_xy[0], b.end_xy[0]])
        ys.extend([b.start_xy[1], b.end_xy[1]])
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

    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="20" y="26" fill="#f8fafc" font-size="14" font-weight="600">{title} '
        f'| Max Drop: {max_drop_mv:.1f} mV | Peak dT: +{max_temp_c:.1f} C</text>',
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
    net_tracks = [t for t in project.tracks.values() if t.net_name == spec.net_name]
    net_vias = [v for v in project.vias.values() if v.net_name == spec.net_name]
    net_pads = [p for p in project.all_pads() if p.net_name == spec.net_name]

    total_load_a = sum(float(ld.get("current_a", 0.0)) for ld in spec.loads)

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

    if not net_tracks:
        return IrDropReport(
            net_name=spec.net_name,
            copper_oz=copper_oz,
            nominal_voltage_v=spec.nominal_voltage_v,
            total_load_a=total_load_a,
            max_drop_mv=0.0,
            max_temp_rise_c=0.0,
            min_node_voltage_v=spec.nominal_voltage_v,
            findings=findings,
            feasible=feasible,
            feasibility_notes=feas_notes,
        )

    # Collect nodes from track endpoints + split points where vias/pads touch track interiors
    node_idx: Dict[Tuple[int, float, float], int] = {}
    node_list: List[Tuple[int, float, float]] = []

    def get_node(layer_id: int, x: float, y: float) -> int:
        key = _snap_key(layer_id, x, y, grid=2.0)
        idx = node_idx.get(key)
        if idx is None:
            idx = len(node_list)
            node_idx[key] = idx
            node_list.append(key)
        return idx

    # Pre-register track endpoints and split tracks at touching vias/pads
    split_points_per_track: Dict[str, List[Tuple[float, float]]] = {t.line_id: [] for t in net_tracks}
    anchors: List[Tuple[float, float, Optional[int]]] = [(v.x, v.y, None) for v in net_vias]
    anchors.extend((p.x, p.y, p.layer_id) for p in net_pads)

    for tr in net_tracks:
        for ax, ay, alayer in anchors:
            if alayer is not None and alayer not in (tr.layer_id, 12):
                continue
            d, qx, qy = _dist_pt_seg(ax, ay, tr.start_x, tr.start_y, tr.end_x, tr.end_y)
            if d <= max(tr.width * 0.75, 14.0):
                if math.hypot(qx - tr.start_x, qy - tr.start_y) > 3.0 and math.hypot(qx - tr.end_x, qy - tr.end_y) > 3.0:
                    split_points_per_track[tr.line_id].append((qx, qy))

    # Build elementary electrical branches
    raw_branches: List[Dict[str, Any]] = []
    for tr in net_tracks:
        pts = [(tr.start_x, tr.start_y)] + split_points_per_track[tr.line_id] + [(tr.end_x, tr.end_y)]
        # Sort along track direction
        dx, dy = tr.end_x - tr.start_x, tr.end_y - tr.start_y
        pts.sort(key=lambda p: (p[0] - tr.start_x) * dx + (p[1] - tr.start_y) * dy)
        for p0, p1 in zip(pts[:-1], pts[1:]):
            seg_len = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
            if seg_len < 0.2:
                continue
            u = get_node(tr.layer_id, p0[0], p0[1])
            v = get_node(tr.layer_id, p1[0], p1[1])
            if u == v:
                continue
            raw_branches.append(
                {
                    "element_id": tr.line_id,
                    "kind": "TRACK",
                    "layer_id": tr.layer_id,
                    "u": u,
                    "v": v,
                    "start_xy": p0,
                    "end_xy": p1,
                    "length_mil": seg_len,
                    "width_mil": tr.width,
                    "temp_c": 25.0,
                }
            )

    # Connect vias across all copper layers present on this net
    active_layers = sorted({t.layer_id for t in net_tracks} | {LAYER_TOP, LAYER_BOTTOM})
    for via in net_vias:
        for l_a, l_b in zip(active_layers[:-1], active_layers[1:]):
            u = get_node(l_a, via.x, via.y)
            v = get_node(l_b, via.x, via.y)
            if u != v:
                raw_branches.append(
                    {
                        "element_id": via.via_id,
                        "kind": "VIA",
                        "layer_id": l_a,
                        "u": u,
                        "v": v,
                        "start_xy": (via.x, via.y),
                        "end_xy": (via.x, via.y),
                        "length_mil": project.board_thickness_mm / MIL_TO_MM,
                        "width_mil": via.hole_diameter,
                        "temp_c": 25.0,
                    }
                )
        # Snap via to any nearby track node within 18 mil on each layer
        for lid in active_layers:
            vn = get_node(lid, via.x, via.y)
            for idx, (nl, nx, ny) in enumerate(node_list):
                if nl == lid and idx != vn and math.hypot(nx - via.x, ny - via.y) <= 18.0:
                    raw_branches.append(
                        {
                            "element_id": f"{via.via_id}_bond",
                            "kind": "BOND",
                            "layer_id": lid,
                            "u": vn,
                            "v": idx,
                            "start_xy": (via.x, via.y),
                            "end_xy": (nx, ny),
                            "length_mil": 1.0,
                            "width_mil": 40.0,
                            "temp_c": 25.0,
                        }
                    )

    # Connect same-net copper pours (inner power planes / top-bottom fills) via spreading resistance
    net_pours = [p for p in project.pours.values() if p.net_name == spec.net_name]
    r_sheet_plane = RHO_CU_20C / (max(copper_oz, 0.5) * OZ_TO_M)
    for pour in net_pours:
        # Collect all via & same-layer track nodes belonging to this net
        plane_nodes: List[Tuple[int, float, float]] = []
        for idx, (nl, nx, ny) in enumerate(node_list):
            if nl == pour.layer_id or any(math.hypot(v.x - nx, v.y - ny) <= 18.0 for v in net_vias):
                plane_nodes.append((idx, nx, ny))
        if len(plane_nodes) >= 2:
            # Build k-nearest spanning star/mesh over plane nodes with realistic 2D spreading resistance
            hub_idx, hx, hy = plane_nodes[0]
            for n_idx, nx, ny in plane_nodes[1:]:
                dist_mil = max(math.hypot(nx - hx, ny - hy), 10.0)
                # 2D sheet spreading resistance R ~ (R_sheet / pi) * ln(d / r_via)
                r_plane = max(0.0005, (r_sheet_plane / math.pi) * math.log(max(dist_mil / 12.0, 2.0)))
                raw_branches.append(
                    {
                        "element_id": f"{pour.pour_id}_plane",
                        "kind": "PLANE",
                        "layer_id": pour.layer_id,
                        "u": hub_idx,
                        "v": n_idx,
                        "start_xy": (hx, hy),
                        "end_xy": (nx, ny),
                        "length_mil": dist_mil,
                        "width_mil": 200.0,
                        "r_override": r_plane,
                        "temp_c": 25.0,
                    }
                )

    # Helper to find nearest graph node to an (x, y) point
    def nearest_node(xy: Tuple[float, float]) -> int:
        best_i = 0
        best_d = 1e18
        for i, (_, nx, ny) in enumerate(node_list):
            d = math.hypot(nx - xy[0], ny - xy[1])
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    # Resolve source coordinate
    src_xy = spec.source_xy
    if src_xy is None and spec.source_designator:
        comp = project.component_by_designator(spec.source_designator)
        if comp:
            matching = [p for p in comp.pads if p.net_name == spec.net_name]
            src_xy = (matching[0].x, matching[0].y) if matching else (comp.x, comp.y)
    if src_xy is None:
        src_xy = (net_tracks[0].start_x, net_tracks[0].start_y)
    src_node = nearest_node(src_xy)

    # Resolve load current injections
    load_injections: Dict[int, float] = {}
    for ld in spec.loads:
        curr = float(ld.get("current_a", 0.0))
        if curr <= 0:
            continue
        lxy = ld.get("xy")
        if lxy is None and ld.get("designator"):
            comp = project.component_by_designator(str(ld["designator"]))
            if comp:
                matching = [p for p in comp.pads if p.net_name == spec.net_name]
                lxy = (matching[0].x, matching[0].y) if matching else (comp.x, comp.y)
        if lxy is None:
            lxy = (net_tracks[-1].end_x, net_tracks[-1].end_y)
        lnode = nearest_node((float(lxy[0]), float(lxy[1])))
        if lnode != src_node:
            load_injections[lnode] = load_injections.get(lnode, 0.0) + curr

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

        # Weak leakage to keep disconnected islands non-singular
        for i in range(n_nodes):
            G[i, i] += 1e-9

        for lnode, curr in load_injections.items():
            I_vec[lnode] -= curr

        # Dirichlet boundary condition at voltage source node
        G[src_node, :] = 0.0
        G[src_node, src_node] = 1.0
        I_vec[src_node] = spec.nominal_voltage_v

        voltages = spsolve(G.tocsr(), I_vec)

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

    # Calculate max voltage drop across actual loaded nodes (ignore floating islands)
    loaded_nodes = list(load_injections.keys()) or [i for i in range(n_nodes) if voltages[i] > 0.1]
    min_v = min((float(voltages[i]) for i in loaded_nodes), default=spec.nominal_voltage_v)
    max_drop_mv = max(0.0, (spec.nominal_voltage_v - min_v) * 1000.0)

    # Emit actionable physics findings
    if max_drop_mv > spec.max_drop_mv:
        worst_tracks = sorted(
            [b for b in branch_metrics if b.kind == "TRACK"],
            key=lambda x: x.voltage_drop_mv,
            reverse=True,
        )[:3]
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
                    f"top bottleneck track={worst_tracks[0].element_id if worst_tracks else 'N/A'} "
                    f"({worst_tracks[0].width_mil:.1f}mil, dV={worst_tracks[0].voltage_drop_mv:.1f}mV)"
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
    )
