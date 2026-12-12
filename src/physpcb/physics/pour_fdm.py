"""Engine 1B: 2D Continuous Irregular Copper Pour Finite-Difference (FDM) Electro-Thermal PDE Solver.

Discretizes arbitrary irregular/cutout copper pours (.epcb2 POUR/POURED polygons)
into an active 2D finite-difference grid and solves:
1. Electrical potential PDE:  div(sigma * t * grad(V)) = -j_z   (via scipy.sparse spsolve)
2. Current density vector:    J(x,y) = -sigma * grad(V)         [A/mm^2]
3. 2D steady-state heat PDE:  -k_eff * t * laplacian(T) + 2*h*(T - T_amb) = q_joule + q_comp

Detects copper necking / current crowding hotspots (e.g. plane cut by via rows or slots)
and renders a true 2D pixel-grid thermal & current-density field SVG overlay.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import spsolve
from shapely import contains_xy as shapely_contains_xy
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep

from physpcb.models import MIL_TO_MM, PcbProjectModel, PhysicsFinding
from physpcb.physics.ir_drop import OZ_TO_M, RHO_CU_20C, _color_for_ratio, track_resistance_ohm, via_resistance_ohm

K_CU_W_MK = 385.0  # Thermal conductivity of copper [W/(m*K)]
H_CONV_W_M2K = 14.0  # Natural convection + radiation heat transfer coeff per face [W/(m^2*K)]
RHO_CU_KG_M3 = 8960.0  # Copper density [kg/m^3]
CP_CU_J_KGK = 385.0  # Copper specific heat [J/(kg*K)]
RHO_FR4_KG_M3 = 1850.0
CP_FR4_J_KGK = 1150.0
MIL_TO_M = 2.54e-5


@dataclass
class PourFdmResult:
    net_name: str
    layer_id: int
    copper_oz: float
    grid_step_mil: float
    active_cells: int
    max_drop_mv: float
    peak_current_density_a_mm2: float
    peak_temp_rise_c: float
    hotspot_xy_mil: Tuple[float, float]
    findings: List[PhysicsFinding] = field(default_factory=list)
    field_svg: str = ""
    pde_constants: Dict[str, Any] = field(
        default_factory=lambda: {
            "rho_cu_20c_ohm_m": RHO_CU_20C,
            "k_cu_w_mk": K_CU_W_MK,
            "h_conv_w_m2k": H_CONV_W_M2K,
        }
    )


def _build_pour_geometry(project: PcbProjectModel, net_name: str, layer_id: Optional[int] = None) -> Tuple[Optional[Polygon], int]:
    """Assemble shapely copper polygon (with inner holes/cutouts preserved) for target pour."""
    chosen_layer = layer_id
    candidates = [p for p in project.pours.values() if p.net_name == net_name and (layer_id is None or p.layer_id == layer_id)]
    if not candidates:
        return None, (layer_id or 1)

    if chosen_layer is None:
        chosen_layer = candidates[0].layer_id
        candidates = [p for p in candidates if p.layer_id == chosen_layer]

    polys: List[Polygon] = []
    for pour in candidates:
        rings = pour.filled_polygons or pour.outline_polygons
        if not rings:
            continue
        # Separate outer shells and cutout holes using containment
        valid_rings: List[Polygon] = []
        for r in rings:
            if len(r) >= 4:
                poly = Polygon(r)
                if not poly.is_valid:
                    poly = poly.buffer(0)
                if not poly.is_empty and poly.area > 5.0:
                    valid_rings.append(poly)
        if not valid_rings:
            continue
        valid_rings.sort(key=lambda g: g.area, reverse=True)
        base = valid_rings[0]
        base_prep = prep(base)
        holes: List[Polygon] = []
        extras: List[Polygon] = []
        for other in valid_rings[1:]:
            if base_prep.contains(other):
                holes.append(other)
            else:
                extras.append(other)
        if holes:
            base = base.difference(unary_union(holes))
        if extras:
            base = unary_union([base, *extras])
        polys.append(base)

    if not polys:
        return None, chosen_layer
    merged = unary_union(polys)
    if merged.is_empty:
        return None, chosen_layer
    return merged, chosen_layer


def _render_fdm_svg(
    copper_geom: Any,
    xs: np.ndarray,
    ys: np.ndarray,
    cell_mask: np.ndarray,
    j_grid: np.ndarray,
    t_grid: np.ndarray,
    grid_step_mil: float,
    net_name: str,
    layer_id: int,
    max_drop_mv: float,
    peak_j: float,
    peak_dt: float,
    hotspot_xy: Tuple[float, float],
    bridges: Optional[List[Tuple[Tuple[float, float], Tuple[float, float], float]]] = None,
) -> str:
    minx, miny, maxx, maxy = copper_geom.bounds
    pad = 40.0
    x0, x1 = minx - pad, maxx + pad
    y0, y1 = miny - pad, maxy + pad
    svg_w, svg_h = 720, 400
    pl, pt, pr, pb = 28, 42, 28, 44
    scale = min((svg_w - pl - pr) / max(x1 - x0, 10.0), (svg_h - pt - pb) / max(y1 - y0, 10.0))

    def tx(x: float) -> float:
        return pl + (x - x0) * scale

    def ty(y: float) -> float:
        return svg_h - pb - (y - y0) * scale

    cw = grid_step_mil * scale + 0.6
    ch = grid_step_mil * scale + 0.6
    j_denom = max(peak_j, 20.0)

    parts: List[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="20" y="26" fill="#f8fafc" font-size="13.5" font-weight="600">'
        f'2D Copper Pour FDM Field ({net_name} L{layer_id}) | Drop: {max_drop_mv:.1f} mV | '
        f'Peak J: {peak_j:.1f} A/mm² | Peak dT: +{peak_dt:.1f} °C</text>',
    ]

    ny, nx = cell_mask.shape
    for iy in range(ny):
        for ix in range(nx):
            if not cell_mask[iy, ix]:
                continue
            ratio = float(j_grid[iy, ix]) / j_denom
            col = _color_for_ratio(ratio)
            rx = tx(float(xs[ix]) - grid_step_mil / 2.0)
            ry = ty(float(ys[iy]) + grid_step_mil / 2.0)
            parts.append(f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{cw:.1f}" height="{ch:.1f}" fill="{col}" opacity="0.92"/>')

    # Draw coupled opposite-layer bridging straps (if any)
    for (p0, p1, bw_mil) in (bridges or []):
        sw = max(3.5, bw_mil * scale * 0.55)
        parts.append(
            f'<line x1="{tx(p0[0]):.1f}" y1="{ty(p0[1]):.1f}" x2="{tx(p1[0]):.1f}" y2="{ty(p1[1]):.1f}" '
            f'stroke="#38bdf8" stroke-width="{sw:.1f}" stroke-dasharray="7,4" stroke-linecap="round" opacity="0.88"/>'
            f'<circle cx="{tx(p0[0]):.1f}" cy="{ty(p0[1]):.1f}" r="4.5" fill="#e0f2fe" stroke="#0284c7" stroke-width="1.4"/>'
            f'<circle cx="{tx(p1[0]):.1f}" cy="{ty(p1[1]):.1f}" r="4.5" fill="#e0f2fe" stroke="#0284c7" stroke-width="1.4"/>'
        )

    # Hotspot crosshair callout
    hx, hy = hotspot_xy
    parts.append(
        f'<circle cx="{tx(hx):.1f}" cy="{ty(hy):.1f}" r="11" fill="none" stroke="#ffffff" stroke-width="2" stroke-dasharray="3,2"/>'
        f'<text x="{tx(hx)+14:.1f}" y="{ty(hy)+4:.1f}" fill="#fef08a" font-size="11" font-weight="700">'
        f'NECK HOTSPOT: {peak_j:.1f} A/mm² (+{peak_dt:.1f}°C)</text>'
    )

    # Legend bar
    bx, by, bw = 20, svg_h - 22, 200
    for i in range(20):
        parts.append(f'<rect x="{bx + i*(bw/20):.1f}" y="{by}" width="{bw/20+0.5:.1f}" height="8" fill="{_color_for_ratio(i/19.0)}"/>')
    parts.append(f'<text x="{bx}" y="{by-4}" fill="#94a3b8" font-size="10">0 A/mm²</text>')
    parts.append(f'<text x="{bx+bw-48}" y="{by-4}" fill="#fca5a5" font-size="10">{j_denom:.0f} A/mm²</text>')
    parts.append(f'<text x="240" y="{by+7}" fill="#94a3b8" font-size="10">2D Sparse FDM Laplace/Poisson PDE (grid={grid_step_mil:.0f} mil)</text>')
    parts.append("</svg>")
    return "".join(parts)


def solve_pour_fdm_2d(
    project: PcbProjectModel,
    *,
    net_name: str,
    source_xy: Tuple[float, float],
    loads: List[Dict[str, Any]],  # [{"xy": (x, y), "current_a": float, "heat_w": optional float}]
    layer_id: Optional[int] = None,
    copper_oz: Optional[float] = None,
    target_grid_cells: int = 1600,
    max_j_a_mm2: float = 35.0,
    max_drop_mv: float = 40.0,
    max_temp_rise_c: float = 30.0,
) -> Optional[PourFdmResult]:
    """Solve 2D coupled electrical potential & thermal conduction PDE on irregular copper pours."""
    max_drop_limit_mv = float(max_drop_mv)
    copper_geom, resolved_layer = _build_pour_geometry(project, net_name, layer_id=layer_id)
    if copper_geom is None:
        return None

    oz = copper_oz or project.copper_oz or 1.0
    thick_m = oz * OZ_TO_M
    r_sheet = RHO_CU_20C / thick_m  # Ohm / square
    g_sheet = 1.0 / r_sheet  # Siemens * square

    minx, miny, maxx, maxy = copper_geom.bounds
    span_x = max(maxx - minx, 20.0)
    span_y = max(maxy - miny, 20.0)
    step = max(8.0, min(40.0, math.sqrt((span_x * span_y) / max(target_grid_cells, 200))))
    step = round(step, 1)

    xs = np.arange(minx + step / 2.0, maxx, step)
    ys = np.arange(miny + step / 2.0, maxy, step)
    nx, ny = len(xs), len(ys)
    if nx < 2 or ny < 2:
        return None

    xx, yy = np.meshgrid(xs, ys)
    cell_mask = np.asarray(shapely_contains_xy(copper_geom, xx, yy), dtype=bool)
    cell_id = np.full((ny, nx), -1, dtype=int)
    active_coords: List[Tuple[int, int, float, float]] = []

    ys_idx, xs_idx = np.nonzero(cell_mask)
    for idx, (iy_np, ix_np) in enumerate(zip(ys_idx, xs_idx)):
        iy, ix = int(iy_np), int(ix_np)
        cell_id[iy, ix] = idx
        active_coords.append((iy, ix, float(xs[ix]), float(ys[iy])))

    n_active = len(active_coords)
    if n_active < 4:
        return None

    def nearest_active(xy: Tuple[float, float]) -> int:
        best_i = 0
        best_d = 1e18
        px, py = xy
        for i, (_, _, cx, cy) in enumerate(active_coords):
            d = (cx - px) ** 2 + (cy - py) ** 2
            if d < best_d:
                best_d = d
                best_i = i
        return best_i

    def cells_within_radius(xy: Tuple[float, float], radius_mil: float = 38.0) -> List[int]:
        px, py = xy
        r2 = radius_mil * radius_mil
        hits = [i for i, (_, _, cx, cy) in enumerate(active_coords) if (cx - px) ** 2 + (cy - py) ** 2 <= r2]
        return hits if hits else [nearest_active(xy)]

    # 1. Assemble 2.5D Hybrid Nodal-FDM electrical matrix G * V = I
    #    - 2D sheet cells (0..n_active-1) solve div(sigma*t*grad(V)) = -j_z
    #    - Each opposite-layer parallel bridge strap adds 2 explicit bridge-end nodes coupled to
    #      landing via-array footprints via distributed via conductance + connected by exact track R
    net_vias = [v for v in project.vias.values() if v.net_name == net_name]
    r_via_single = via_resistance_ohm(12.0, project.board_thickness_mm, 45.0)
    active_bridges: List[Tuple[Tuple[float, float], Tuple[float, float], float]] = []
    bridge_specs: List[Tuple[List[int], List[int], float, float, float]] = []
    for tr in project.tracks.values():
        if tr.net_name != net_name or tr.length_mil < 25.0:
            continue
        p0 = (tr.start_x, tr.start_y)
        p1 = (tr.end_x, tr.end_y)
        if tr.layer_id != resolved_layer:
            n_va = sum(1 for v in net_vias if math.hypot(v.x - p0[0], v.y - p0[1]) <= 70.0)
            n_vb = sum(1 for v in net_vias if math.hypot(v.x - p1[0], v.y - p1[1]) <= 70.0)
            if n_va == 0 or n_vb == 0:
                continue
            g_va_total = n_va / max(r_via_single, 1e-5)
            g_vb_total = n_vb / max(r_via_single, 1e-5)
        else:
            g_va_total = g_vb_total = 1e4
        ca = cells_within_radius(p0, radius_mil=max(42.0, tr.width * 0.5))
        cb = [c for c in cells_within_radius(p1, radius_mil=max(42.0, tr.width * 0.5)) if c not in ca]
        if not ca or not cb:
            continue
        r_tr = track_resistance_ohm(tr.length_mil, tr.width, oz, temp_c=45.0)
        g_tr = 1.0 / max(r_tr, 1e-5)
        bridge_specs.append((ca, cb, g_tr, g_va_total, g_vb_total))
        active_bridges.append((p0, p1, tr.width))

    n_total = n_active + 2 * len(bridge_specs)
    G = lil_matrix((n_total, n_total), dtype=float)
    I_vec = np.zeros(n_total, dtype=float)
    for i, (iy, ix, _, _) in enumerate(active_coords):
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i, nx_i = iy + dy, ix + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx:
                j = int(cell_id[ny_i, nx_i])
                if j >= 0:
                    G[i, i] += g_sheet
                    G[i, j] -= g_sheet
        G[i, i] += 1e-10  # weak regularization for disconnected islands

    bridge_thermal_links: List[Tuple[List[int], List[int], float]] = []
    for b_idx, (ca, cb, g_tr, g_va_tot, g_vb_tot) in enumerate(bridge_specs):
        na = n_active + 2 * b_idx
        nb = na + 1
        # Bridge copper strap conductance between node na and nb
        G[na, na] += g_tr + 1e-10
        G[nb, nb] += g_tr + 1e-10
        G[na, nb] -= g_tr
        G[nb, na] -= g_tr
        # Distributed stitching-via conductance into landing pour cells
        g_a_each = g_va_tot / len(ca)
        for ci in ca:
            G[na, na] += g_a_each
            G[ci, ci] += g_a_each
            G[na, ci] -= g_a_each
            G[ci, na] -= g_a_each
        g_b_each = g_vb_tot / len(cb)
        for ci in cb:
            G[nb, nb] += g_b_each
            G[ci, ci] += g_b_each
            G[nb, ci] -= g_b_each
            G[ci, nb] -= g_b_each
        p0, p1, bw_mil = active_bridges[b_idx]
        tr_len_m = max(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) * MIL_TO_M, 1e-4)
        k_bridge = K_CU_W_MK * (bw_mil * MIL_TO_M * thick_m) / tr_len_m
        n_pairs = min(len(ca), len(cb))
        bridge_thermal_links.append((ca[:n_pairs], cb[:n_pairs], k_bridge / max(n_pairs, 1)))

    # Distribute source & load currents over realistic pad footprint areas (avoids 2D point-source singularity)
    src_cells = set(cells_within_radius(source_xy, radius_mil=42.0))
    load_indices: List[int] = []
    comp_heat_w = np.zeros(n_active, dtype=float)
    for ld in loads:
        lxy = ld.get("xy")
        if lxy is None:
            continue
        l_cells = [c for c in cells_within_radius((float(lxy[0]), float(lxy[1])), radius_mil=42.0) if c not in src_cells]
        if not l_cells:
            continue
        curr = float(ld.get("current_a", 0.0))
        if curr > 0:
            per_cell_i = curr / len(l_cells)
            for li in l_cells:
                I_vec[li] -= per_cell_i
                load_indices.append(li)
        if ld.get("heat_w"):
            per_cell_q = float(ld["heat_w"]) / len(l_cells)
            for li in l_cells:
                comp_heat_w[li] += per_cell_q

    # Dirichlet voltage boundary across source pad footprint (V = 0 reference; negative V = drop)
    for s_idx in src_cells:
        G[s_idx, :] = 0.0
        G[s_idx, s_idx] = 1.0
        I_vec[s_idx] = 0.0

    V = spsolve(G.tocsr(), I_vec)

    # Compute current density |J| [A/mm^2] and Joule heat per cell [W]
    dx_m = step * MIL_TO_M
    cell_area_m2 = dx_m * dx_m
    sigma = 1.0 / RHO_CU_20C
    j_grid = np.zeros((ny, nx), dtype=float)
    q_joule = np.zeros(n_active, dtype=float)

    peak_j = 0.0
    hotspot_xy = source_xy
    for i, (iy, ix, cx, cy) in enumerate(active_coords):
        vi = float(V[i])
        ex_list: List[float] = []
        ey_list: List[float] = []
        p_cell = 0.0
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i, nx_i = iy + dy, ix + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx:
                nb = int(cell_id[ny_i, nx_i])
                if nb >= 0:
                    dv = float(V[nb]) - vi
                    p_cell += 0.5 * g_sheet * (dv * dv)
                    if dx != 0:
                        ex_list.append(abs(dv) / dx_m)
                    else:
                        ey_list.append(abs(dv) / dx_m)
        ex = float(np.mean(ex_list)) if ex_list else 0.0
        ey = float(np.mean(ey_list)) if ey_list else 0.0
        e_mag = math.hypot(ex, ey)
        j_a_m2 = sigma * e_mag
        j_a_mm2 = j_a_m2 * 1e-6
        j_grid[iy, ix] = j_a_mm2
        q_joule[i] = p_cell
        if j_a_mm2 > peak_j:
            peak_j = j_a_mm2
            hotspot_xy = (round(cx, 2), round(cy, 2))

    # 2. Solve 2D steady-state thermal conduction PDE:
    #    -k_cu * t * laplacian(dT) + 2*h_conv*(dT) = (q_joule + q_comp) / cell_area
    k_cond = K_CU_W_MK * thick_m  # thermal conductance between adjacent square cells [W/K]
    h_loss = 2.0 * H_CONV_W_M2K * cell_area_m2  # convective loss per cell [W/K]

    K_mat = lil_matrix((n_active, n_active), dtype=float)
    Q_vec = q_joule + comp_heat_w
    for i, (iy, ix, _, _) in enumerate(active_coords):
        K_mat[i, i] += h_loss
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i, nx_i = iy + dy, ix + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx:
                nb = int(cell_id[ny_i, nx_i])
                if nb >= 0:
                    K_mat[i, i] += k_cond
                    K_mat[i, nb] -= k_cond

    for ca_sub, cb_sub, k_pair in bridge_thermal_links:
        for idx_a, idx_b in zip(ca_sub, cb_sub):
            K_mat[idx_a, idx_a] += k_pair
            K_mat[idx_b, idx_b] += k_pair
            K_mat[idx_a, idx_b] -= k_pair
            K_mat[idx_b, idx_a] -= k_pair

    dT = spsolve(K_mat.tocsr(), Q_vec)
    t_grid = np.zeros((ny, nx), dtype=float)
    peak_dt = 0.0
    for i, (iy, ix, _, _) in enumerate(active_coords):
        val = max(0.0, float(dT[i]))
        t_grid[iy, ix] = val
        if val > peak_dt:
            peak_dt = val

    measured_drop_mv = max((abs(float(V[i])) * 1000.0 for i in load_indices), default=0.0)

    findings: List[PhysicsFinding] = []
    if peak_j > max_j_a_mm2 or measured_drop_mv > max_drop_limit_mv or peak_dt > max_temp_rise_c:
        findings.append(
            PhysicsFinding(
                finding_id=f"POUR_FDM_{net_name}_L{resolved_layer}",
                engine="IR_DROP",
                severity="CRITICAL" if (peak_j > max_j_a_mm2 * 1.5 or peak_dt > max_temp_rise_c * 1.5) else "HIGH",
                code="POUR_CURRENT_CROWDING",
                title=(
                    f"覆铜 {net_name}(L{resolved_layer}) 2D 缩颈电流拥挤："
                    f"峰值 {peak_j:.1f} A/mm²，压降 {measured_drop_mv:.1f} mV，温升 +{peak_dt:.1f}°C"
                ),
                net_name=net_name,
                target_ids=[p.pour_id for p in project.pours.values() if p.net_name == net_name and p.layer_id == resolved_layer],
                location_mil=hotspot_xy,
                measured_value=round(peak_j, 2),
                limit_value=max_j_a_mm2,
                unit="A/mm²",
                evidence=(
                    f"2D FDM PDE ({n_active} cells, step={step}mil, {oz}oz Cu): "
                    f"max_drop={measured_drop_mv:.2f}mV (limit={max_drop_limit_mv:.2f}mV), peak_J={peak_j:.2f}A/mm^2 at {hotspot_xy}, peak_dT=+{peak_dt:.2f}C"
                ),
                recommended_ops=["bridge_pour_neck", "add_via_array"],
            )
        )

    svg = _render_fdm_svg(
        copper_geom=copper_geom,
        xs=xs,
        ys=ys,
        cell_mask=cell_mask,
        j_grid=j_grid,
        t_grid=t_grid,
        grid_step_mil=step,
        net_name=net_name,
        layer_id=resolved_layer,
        max_drop_mv=measured_drop_mv,
        peak_j=peak_j,
        peak_dt=peak_dt,
        hotspot_xy=hotspot_xy,
        bridges=active_bridges,
    )

    return PourFdmResult(
        net_name=net_name,
        layer_id=resolved_layer,
        copper_oz=oz,
        grid_step_mil=step,
        active_cells=n_active,
        max_drop_mv=round(measured_drop_mv, 2),
        peak_current_density_a_mm2=round(peak_j, 2),
        peak_temp_rise_c=round(peak_dt, 2),
        hotspot_xy_mil=hotspot_xy,
        findings=findings,
        field_svg=svg,
    )


@dataclass
class TransientThermalResult:
    net_name: str
    pulse_duration_ms: float
    pulse_current_a: float
    time_ms: List[float]
    peak_dt_curve_c: List[float]
    peak_pulse_dt_c: float
    steady_state_dt_c: float
    thermal_time_constant_ms: float


def solve_pour_transient_thermal(
    project: PcbProjectModel,
    *,
    net_name: str,
    source_xy: Tuple[float, float],
    loads: List[Dict[str, Any]],
    pulse_duration_ms: float = 200.0,
    n_steps: int = 20,
    copper_oz: Optional[float] = None,
    layer_id: Optional[int] = None,
    target_grid_cells: int = 900,
) -> Optional[TransientThermalResult]:
    """ElmerFEM-inspired 2D Crank-Nicolson implicit transient pulse thermal PDE solver.

    Solves: (C_th / dt + 0.5 * K) * T^{n+1} = (C_th / dt - 0.5 * K) * T^n + Q_pulse
    for motor-stall / inrush current pulses where steady-state IPC-2152 over/under-estimates peak dT.
    """
    from scipy.sparse import diags
    from scipy.sparse.linalg import splu

    copper_geom, _ = _build_pour_geometry(project, net_name, layer_id=layer_id)
    if copper_geom is None:
        return None
    oz = copper_oz or project.copper_oz or 1.0
    thick_m = oz * OZ_TO_M
    r_sheet = RHO_CU_20C / thick_m
    g_sheet = 1.0 / r_sheet

    minx, miny, maxx, maxy = copper_geom.bounds
    span_x, span_y = max(maxx - minx, 20.0), max(maxy - miny, 20.0)
    step = round(max(10.0, min(40.0, math.sqrt((span_x * span_y) / max(target_grid_cells, 200)))), 1)
    xs = np.arange(minx + step / 2.0, maxx, step)
    ys = np.arange(miny + step / 2.0, maxy, step)
    nx, ny = len(xs), len(ys)
    if nx < 2 or ny < 2:
        return None

    xx, yy = np.meshgrid(xs, ys)
    cell_mask = np.asarray(shapely_contains_xy(copper_geom, xx, yy), dtype=bool)
    cell_id = np.full((ny, nx), -1, dtype=int)
    active_coords: List[Tuple[int, int, float, float]] = []
    ys_idx, xs_idx = np.nonzero(cell_mask)
    for idx, (iy_np, ix_np) in enumerate(zip(ys_idx, xs_idx)):
        iy, ix = int(iy_np), int(ix_np)
        cell_id[iy, ix] = idx
        active_coords.append((iy, ix, float(xs[ix]), float(ys[iy])))
    n_active = len(active_coords)
    if n_active < 4:
        return None

    def cells_within(xy: Tuple[float, float], r_mil: float = 42.0) -> List[int]:
        px, py = xy
        r2 = r_mil * r_mil
        hits = [i for i, (_, _, cx, cy) in enumerate(active_coords) if (cx - px) ** 2 + (cy - py) ** 2 <= r2]
        if hits:
            return hits
        best = min(range(n_active), key=lambda i: (active_coords[i][2] - px) ** 2 + (active_coords[i][3] - py) ** 2)
        return [best]

    G = lil_matrix((n_active, n_active), dtype=float)
    I_vec = np.zeros(n_active, dtype=float)
    for i, (iy, ix, _, _) in enumerate(active_coords):
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i, nx_i = iy + dy, ix + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx:
                j = int(cell_id[ny_i, nx_i])
                if j >= 0:
                    G[i, i] += g_sheet
                    G[i, j] -= g_sheet
        G[i, i] += 1e-10

    src_cells = set(cells_within(source_xy))
    total_i = 0.0
    for ld in loads:
        lxy = ld.get("xy")
        curr = float(ld.get("current_a", 0.0))
        if lxy is None or curr <= 0:
            continue
        total_i += curr
        lc = [c for c in cells_within((float(lxy[0]), float(lxy[1]))) if c not in src_cells]
        for li in lc:
            I_vec[li] -= curr / max(len(lc), 1)
    for s_idx in src_cells:
        G[s_idx, :] = 0.0
        G[s_idx, s_idx] = 1.0
        I_vec[s_idx] = 0.0
    V = spsolve(G.tocsr(), I_vec)

    # Assemble per-cell Joule heat Q [W] and spatial thermal conductance matrix K [W/K]
    dx_m = step * MIL_TO_M
    cell_area_m2 = dx_m * dx_m
    q_vec = np.zeros(n_active, dtype=float)
    K_mat = lil_matrix((n_active, n_active), dtype=float)
    k_cond = K_CU_W_MK * thick_m
    h_loss = 2.0 * H_CONV_W_M2K * cell_area_m2
    for i, (iy, ix, _, _) in enumerate(active_coords):
        vi = float(V[i])
        K_mat[i, i] += h_loss
        p_cell = 0.0
        for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            ny_i, nx_i = iy + dy, ix + dx
            if 0 <= ny_i < ny and 0 <= nx_i < nx:
                nb = int(cell_id[ny_i, nx_i])
                if nb >= 0:
                    dv = float(V[nb]) - vi
                    p_cell += 0.5 * g_sheet * (dv * dv)
                    K_mat[i, i] += k_cond
                    K_mat[i, nb] -= k_cond
        q_vec[i] = p_cell

    K_csc = K_mat.tocsc()
    dt_steady = float(np.max(spsolve(K_csc, q_vec)))

    # Thermal capacitance per cell: copper layer + effective 0.15mm adjacent FR-4 boundary layer
    c_cell_j_k = cell_area_m2 * (RHO_CU_KG_M3 * CP_CU_J_KGK * thick_m + RHO_FR4_KG_M3 * CP_FR4_J_KGK * 0.15e-3)
    dt_s = max(pulse_duration_ms, 1.0) * 1e-3 / max(n_steps, 4)
    c_over_dt = diags([c_cell_j_k / dt_s] * n_active, format="csc")
    lhs = (c_over_dt + 0.5 * K_csc).tocsc()
    rhs_mat = (c_over_dt - 0.5 * K_csc).tocsc()
    solver = splu(lhs)

    T = np.zeros(n_active, dtype=float)
    times_ms: List[float] = [0.0]
    curve_c: List[float] = [0.0]
    for step_i in range(1, n_steps + 1):
        rhs = rhs_mat.dot(T) + q_vec
        T = solver.solve(rhs)
        times_ms.append(round(step_i * dt_s * 1e3, 2))
        curve_c.append(round(max(0.0, float(np.max(T))), 3))

    # Effective lumped thermal time constant tau ~ C_cell / h_loss [ms]
    tau_ms = round((c_cell_j_k / max(h_loss, 1e-9)) * 1e3, 1)
    return TransientThermalResult(
        net_name=net_name,
        pulse_duration_ms=pulse_duration_ms,
        pulse_current_a=round(total_i, 2),
        time_ms=times_ms,
        peak_dt_curve_c=curve_c,
        peak_pulse_dt_c=round(max(curve_c), 3),
        steady_state_dt_c=round(dt_steady, 3),
        thermal_time_constant_ms=tau_ms,
    )
