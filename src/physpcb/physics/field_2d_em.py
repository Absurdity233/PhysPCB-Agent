"""Engine 2E: First-Principles 2D Cross-Section Electrostatic Laplace Field Solver (FVM).

Solves the 2D inhomogeneous electrostatic Laplace PDE:
    div( eps(x, y) * grad(phi) ) = 0
on a graded non-uniform cross-section mesh via Finite-Volume discretization and
`scipy.sparse.linalg.spsolve`, without empirical impedance coefficients:

- Evaluates unit-length capacitance C (with dielectric) and C0 (air, eps_r = 1)
  directly from Gauss charge flux on the active conductor boundary:
      Z0 = 1 / (c0 * sqrt(C * C0)),   eps_eff = C / C0
- Supports 4 PCB transmission-line structures:
    * MICROSTRIP       (single-ended outer trace over ground plane)
    * STRIPLINE        (symmetric inner trace between two ground planes)
    * CPWG             (grounded coplanar waveguide with side ground pours)
    * MICROSTRIP_DIFF  (odd/even-mode coupled differential pair: Z_odd, Z_even, Z_diff)
- Serves as an independent numerical cross-check against Hammerstad-Jensen, IPC-2141,
  and elliptic-integral CPWG closed-form formulas, and renders an inline 2D potential SVG.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from scipy.sparse import lil_matrix
from scipy.sparse.linalg import spsolve

EPS0 = 8.854187817e-12  # F/m
C0_M_S = 2.99792458e8  # m/s


@dataclass
class Field2DImpedanceResult:
    structure: str  # "MICROSTRIP" | "STRIPLINE" | "CPWG" | "MICROSTRIP_DIFF"
    w_mil: float
    h_mil: float
    er: float
    t_mil: float
    spacing_or_gap_mil: float
    z0_or_zdiff_ohm: float
    z_odd_ohm: Optional[float]
    z_even_ohm: Optional[float]
    er_eff: float
    c_pf_per_m: float
    l_nh_per_m: float
    formula_ref_ohm: float
    cross_check_err_pct: float
    grid_shape: Tuple[int, int]
    field_svg: str = ""


def _build_graded_axis(
    fine_lo: float,
    fine_hi: float,
    fine_step: float,
    domain_lo: float,
    domain_hi: float,
    *,
    growth: float = 1.18,
    must_include: Optional[List[float]] = None,
) -> np.ndarray:
    """Build a 1D non-uniform coordinate array: dense in [fine_lo, fine_hi], graded outward."""
    pts: List[float] = []

    # Dense interior region
    n_fine = max(4, int(round((fine_hi - fine_lo) / max(fine_step, 1e-4))))
    pts.extend(np.linspace(fine_lo, fine_hi, n_fine + 1).tolist())

    # Grow left toward domain_lo
    cur = fine_lo
    step = fine_step * growth
    while cur > domain_lo + 1e-6:
        nxt = cur - step
        if nxt <= domain_lo:
            pts.append(domain_lo)
            break
        pts.append(nxt)
        cur = nxt
        step *= growth

    # Grow right toward domain_hi
    cur = fine_hi
    step = fine_step * growth
    while cur < domain_hi - 1e-6:
        nxt = cur + step
        if nxt >= domain_hi:
            pts.append(domain_hi)
            break
        pts.append(nxt)
        cur = nxt
        step *= growth

    if must_include:
        pts.extend(must_include)

    arr = np.array(sorted(pts), dtype=float)
    # Deduplicate near-coincident coordinates
    keep = [0]
    tol = max(fine_step * 0.12, 1e-4)
    for idx in range(1, len(arr)):
        if arr[idx] - arr[keep[-1]] > tol:
            keep.append(idx)
    if keep[-1] != len(arr) - 1:
        keep[-1] = len(arr) - 1
    return arr[keep]


def _solve_laplace_fvm(
    xs: np.ndarray,
    ys: np.ndarray,
    cell_er: np.ndarray,  # shape (ny-1, nx-1)
    dirichlet_mask: np.ndarray,  # shape (ny, nx) bool
    dirichlet_val: np.ndarray,  # shape (ny, nx) float
    active_trace_mask: np.ndarray,  # shape (ny, nx) bool (conductor whose charge Q is integrated)
) -> Tuple[np.ndarray, float]:
    """Assemble and solve FVM 2D Laplace equation and return (phi[ny, nx], C_F_per_m)."""
    ny, nx = len(ys), len(xs)
    n_tot = ny * nx
    dx = np.diff(xs)  # (nx-1,)
    dy = np.diff(ys)  # (ny-1,)

    A = lil_matrix((n_tot, n_tot), dtype=float)
    b = np.zeros(n_tot, dtype=float)

    # Precompute face conductances between adjacent grid nodes (symmetric FVM stencil)
    # East face between (j, i) and (j, i+1): length dx[i], height 0.5*dy[j-1] (bottom) + 0.5*dy[j] (top)
    g_east = np.zeros((ny, nx - 1), dtype=float)
    for j in range(ny):
        for i in range(nx - 1):
            flux_h = 0.0
            if j > 0:
                flux_h += 0.5 * dy[j - 1] * cell_er[j - 1, i]
            if j < ny - 1:
                flux_h += 0.5 * dy[j] * cell_er[j, i]
            g_east[j, i] = flux_h / dx[i]

    # North face between (j, i) and (j+1, i): length dy[j], width 0.5*dx[i-1] (left) + 0.5*dx[i] (right)
    g_north = np.zeros((ny - 1, nx), dtype=float)
    for j in range(ny - 1):
        for i in range(nx):
            flux_w = 0.0
            if i > 0:
                flux_w += 0.5 * dx[i - 1] * cell_er[j, i - 1]
            if i < nx - 1:
                flux_w += 0.5 * dx[i] * cell_er[j, i]
            g_north[j, i] = flux_w / dy[j]

    for j in range(ny):
        row_off = j * nx
        for i in range(nx):
            idx = row_off + i
            if dirichlet_mask[j, i]:
                A[idx, idx] = 1.0
                b[idx] = dirichlet_val[j, i]
                continue
            diag = 0.0
            if i > 0:
                gw = g_east[j, i - 1]
                A[idx, idx - 1] = -gw
                diag += gw
            if i < nx - 1:
                ge = g_east[j, i]
                A[idx, idx + 1] = -ge
                diag += ge
            if j > 0:
                gs = g_north[j - 1, i]
                A[idx, idx - nx] = -gs
                diag += gs
            if j < ny - 1:
                gn = g_north[j, i]
                A[idx, idx + nx] = -gn
                diag += gn
            A[idx, idx] = diag

    phi = spsolve(A.tocsr(), b).reshape((ny, nx))

    # Exact discrete Gauss flux leaving the active conductor nodes (charge per unit length / EPS0)
    q_over_eps0 = 0.0
    for j in range(ny):
        for i in range(nx):
            if not active_trace_mask[j, i]:
                continue
            v0 = phi[j, i]
            if i > 0:
                q_over_eps0 += g_east[j, i - 1] * (v0 - phi[j, i - 1])
            if i < nx - 1:
                q_over_eps0 += g_east[j, i] * (v0 - phi[j, i + 1])
            if j > 0:
                q_over_eps0 += g_north[j - 1, i] * (v0 - phi[j - 1, i])
            if j < ny - 1:
                q_over_eps0 += g_north[j, i] * (v0 - phi[j + 1, i])

    c_f_per_m = max(abs(q_over_eps0) * EPS0, 1e-16)
    return phi, c_f_per_m


def _render_cross_section_svg(
    xs: np.ndarray,
    ys: np.ndarray,
    phi: np.ndarray,
    *,
    structure: str,
    w_mil: float,
    h_mil: float,
    t_mil: float,
    spacing_or_gap_mil: float,
    z_field: float,
    z_ref: float,
    er_eff: float,
    err_pct: float,
) -> str:
    """Render a compact 2D cross-section electrostatic potential heatmap SVG around the conductor."""
    # Crop display window tightly around conductors for crisp engineering visual
    x_span = max(w_mil * 3.2, h_mil * 3.5, (w_mil + spacing_or_gap_mil) * 2.5)
    y_hi = (h_mil * 1.05) if structure == "STRIPLINE" else max(h_mil * 2.4, h_mil + t_mil * 5.0 + 10.0)

    ix_mask = (xs >= -x_span) & (xs <= x_span)
    iy_mask = (ys >= 0.0) & (ys <= y_hi)
    sub_x = xs[ix_mask]
    sub_y = ys[iy_mask]
    sub_phi = phi[np.ix_(iy_mask, ix_mask)]

    svg_w, svg_h = 680, 290
    pl, pt, pr, pb = 42, 36, 20, 32
    pw, ph = svg_w - pl - pr, svg_h - pt - pb

    x0, x1 = float(sub_x[0]), float(sub_x[-1])
    y0, y1 = float(sub_y[0]), float(sub_y[-1])

    def sx(x: float) -> float:
        return pl + (x - x0) / max(x1 - x0, 1e-6) * pw

    def sy(y: float) -> float:
        return pt + (y1 - y) / max(y1 - y0, 1e-6) * ph

    def color_for_v(v: float) -> str:
        # Diverging/thermal colormap for phi in [-1, 1] or [0, 1]
        a = min(1.0, abs(v))
        if v < -0.02:
            # Negative conductor (odd mode): deep blue -> cyan
            r = int(15 + 30 * (1.0 - a))
            g = int(45 + 165 * a)
            b = int(100 + 155 * a)
        else:
            # Positive conductor: dark navy -> purple -> orange -> bright yellow
            if a < 0.35:
                f = a / 0.35
                r, g, b = int(15 + 95 * f), int(23 + 25 * f), int(42 + 120 * f)
            elif a < 0.72:
                f = (a - 0.35) / 0.37
                r, g, b = int(110 + 130 * f), int(48 + 75 * f), int(162 - 120 * f)
            else:
                f = (a - 0.72) / 0.28
                r, g, b = int(240 + 15 * f), int(123 + 120 * f), int(42 + 70 * f)
        return f"#{r:02x}{g:02x}{b:02x}"

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_w} {svg_h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="22" fill="#f8fafc" font-size="12.5" font-weight="600">'
        f'2D 截面静电场拉普拉斯解 ({structure}) | Field={z_field:.2f}Ω vs 公式={z_ref:.2f}Ω (误差 {err_pct:+.2f}%, ε_eff={er_eff:.2f})</text>',
    ]

    for j in range(len(sub_y) - 1):
        ry1 = sy(float(sub_y[j + 1]))
        ry0 = sy(float(sub_y[j]))
        rh = max(ry0 - ry1, 0.6)
        for i in range(len(sub_x) - 1):
            rx0 = sx(float(sub_x[i]))
            rx1 = sx(float(sub_x[i + 1]))
            rw = max(rx1 - rx0, 0.6)
            vm = 0.25 * (sub_phi[j, i] + sub_phi[j, i + 1] + sub_phi[j + 1, i] + sub_phi[j + 1, i + 1])
            parts.append(f'<rect x="{rx0:.1f}" y="{ry1:.1f}" width="{rw+0.4:.1f}" height="{rh+0.4:.1f}" fill="{color_for_v(float(vm))}"/>')

    # Dielectric top interface line
    if structure != "STRIPLINE":
        yh = sy(h_mil)
        parts.append(f'<line x1="{pl}" y1="{yh:.1f}" x2="{pl+pw}" y2="{yh:.1f}" stroke="#38bdf8" stroke-width="1.2" stroke-dasharray="5,3"/>')
        parts.append(f'<text x="{pl+4}" y="{yh-4:.1f}" fill="#7dd3fc" font-size="9.5">FR-4 / Air (H={h_mil:.1f}mil)</text>')

    # Copper conductor overlays
    if structure == "MICROSTRIP_DIFF":
        half_s = spacing_or_gap_mil * 0.5
        for cx0, cx1, lbl in ((-(half_s + w_mil), -half_s, "+1V"), (half_s, half_s + w_mil, "-1V")):
            rx, rw_px = sx(cx0), sx(cx1) - sx(cx0)
            ry, rh_px = sy(h_mil + t_mil), sy(h_mil) - sy(h_mil + t_mil)
            parts.append(f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{max(rw_px,2):.1f}" height="{max(rh_px,2.5):.1f}" fill="#f59e0b" stroke="#fff" stroke-width="1"/>')
            parts.append(f'<text x="{rx+rw_px/2-8:.1f}" y="{ry-4:.1f}" fill="#fde68a" font-size="9.5" font-weight="600">{lbl}</text>')
    else:
        y_bot = (h_mil * 0.5 - t_mil * 0.5) if structure == "STRIPLINE" else h_mil
        rx, rw_px = sx(-w_mil * 0.5), sx(w_mil * 0.5) - sx(-w_mil * 0.5)
        ry, rh_px = sy(y_bot + t_mil), sy(y_bot) - sy(y_bot + t_mil)
        parts.append(f'<rect x="{rx:.1f}" y="{ry:.1f}" width="{max(rw_px,2):.1f}" height="{max(rh_px,2.5):.1f}" fill="#f59e0b" stroke="#fff" stroke-width="1"/>')
        if structure == "CPWG":
            g_edge = w_mil * 0.5 + spacing_or_gap_mil
            for gx0, gx1 in ((x0, -g_edge), (g_edge, x1)):
                grx, grw = sx(gx0), sx(gx1) - sx(gx0)
                if grw > 1:
                    parts.append(f'<rect x="{grx:.1f}" y="{ry:.1f}" width="{grw:.1f}" height="{max(rh_px,2.5):.1f}" fill="#10b981" fill-opacity="0.85" stroke="#a7f3d0" stroke-width="0.8"/>')

    # Bottom GND plane bar
    yg = sy(0.0)
    parts.append(f'<rect x="{pl}" y="{yg:.1f}" width="{pw}" height="4" fill="#10b981"/>')
    parts.append(f'<text x="{pl+pw-92}" y="{yg+16:.1f}" fill="#6ee7b7" font-size="9.5">GND Plane (0V)</text>')
    parts.append("</svg>")
    return "".join(parts)


def solve_2d_cross_section_impedance(
    *,
    structure: str,
    w_mil: float,
    h_mil: float,
    er: float,
    t_mil: float = 1.378,
    spacing_or_gap_mil: float = 6.0,
    render_svg: bool = True,
) -> Field2DImpedanceResult:
    """Solve characteristic/differential impedance from first principles via 2D Laplace FVM.

    Args:
        structure: "MICROSTRIP", "STRIPLINE" (here h_mil is total plane-to-plane height b_mil),
                   "CPWG" (spacing_or_gap_mil is coplanar gap G), or
                   "MICROSTRIP_DIFF" (spacing_or_gap_mil is trace-to-trace edge spacing S).
    """
    from physpcb.physics.impedance import (
        cpwg_z0_ohm,
        diff_microstrip_zdiff_ohm,
        microstrip_z0_ohm,
        stripline_z0_ohm,
    )

    st = structure.upper().strip()
    w = max(float(w_mil), 2.0)
    h = max(float(h_mil), 2.0)
    t = max(float(t_mil), 0.35)
    sg = max(float(spacing_or_gap_mil), 2.0)

    if st == "MICROSTRIP_DIFF":
        x_core = w + sg * 0.5 + max(w * 0.6, 5.0)
        x_max = max(x_core + 10.0 * h, x_core + 6.0 * w)
        y_max = h + t + max(10.0 * h, 6.0 * w)
        fine_dx = max(min(w / 10.0, sg / 6.0, 0.8), 0.25)
        fine_dy = max(min(t / 2.0, h / 12.0, 0.7), 0.25)
        half_s = sg * 0.5
        xs = _build_graded_axis(
            -x_core,
            x_core,
            fine_dx,
            -x_max,
            x_max,
            must_include=[-(half_s + w), -half_s, 0.0, half_s, half_s + w],
        )
        ys = _build_graded_axis(
            0.0,
            h + t + min(h * 0.6, 8.0),
            fine_dy,
            0.0,
            y_max,
            must_include=[0.0, h, h + t],
        )
        ny, nx = len(ys), len(xs)
        ym = 0.5 * (ys[:-1] + ys[1:])
        cell_er_diel = np.where(ym[:, None] < h, er, 1.0) * np.ones((ny - 1, nx - 1))
        cell_er_air = np.ones((ny - 1, nx - 1))

        # Left trace: [-(half_s+w), -half_s], Right trace: [half_s, half_s+w], y in [h, h+t]
        eps_tol = fine_dx * 0.15
        y_tol = fine_dy * 0.15
        in_y = (ys[:, None] >= h - y_tol) & (ys[:, None] <= h + t + y_tol)
        left_mask = in_y & (xs[None, :] >= -(half_s + w) - eps_tol) & (xs[None, :] <= -half_s + eps_tol)
        right_mask = in_y & (xs[None, :] >= half_s - eps_tol) & (xs[None, :] <= half_s + w + eps_tol)

        gnd_mask = np.zeros((ny, nx), dtype=bool)
        gnd_mask[0, :] = True
        gnd_mask[-1, :] = True
        gnd_mask[:, 0] = True
        gnd_mask[:, -1] = True

        dmask = gnd_mask | left_mask | right_mask

        # Odd mode: left = +1V, right = -1V
        dval_odd = np.zeros((ny, nx), dtype=float)
        dval_odd[left_mask] = 1.0
        dval_odd[right_mask] = -1.0
        phi_odd, c_odd = _solve_laplace_fvm(xs, ys, cell_er_diel, dmask, dval_odd, left_mask)
        _, c_odd0 = _solve_laplace_fvm(xs, ys, cell_er_air, dmask, dval_odd, left_mask)

        # Even mode: left = +1V, right = +1V
        dval_even = np.zeros((ny, nx), dtype=float)
        dval_even[left_mask] = 1.0
        dval_even[right_mask] = 1.0
        _, c_even = _solve_laplace_fvm(xs, ys, cell_er_diel, dmask, dval_even, left_mask)
        _, c_even0 = _solve_laplace_fvm(xs, ys, cell_er_air, dmask, dval_even, left_mask)

        z_odd = 1.0 / (C0_M_S * math.sqrt(c_odd * c_odd0))
        z_even = 1.0 / (C0_M_S * math.sqrt(c_even * c_even0))
        z_diff = 2.0 * z_odd
        er_eff = c_odd / c_odd0
        l_nh_m = (z_odd * z_odd * c_odd) * 1e9
        z_ref = diff_microstrip_zdiff_ohm(w, sg, h, er, t)
        err_pct = (z_diff - z_ref) / max(z_ref, 1e-6) * 100.0
        svg = (
            _render_cross_section_svg(
                xs, ys, phi_odd, structure=st, w_mil=w, h_mil=h, t_mil=t, spacing_or_gap_mil=sg,
                z_field=z_diff, z_ref=z_ref, er_eff=er_eff, err_pct=err_pct,
            )
            if render_svg
            else ""
        )
        return Field2DImpedanceResult(
            structure=st,
            w_mil=round(w, 2),
            h_mil=round(h, 2),
            er=er,
            t_mil=round(t, 3),
            spacing_or_gap_mil=round(sg, 2),
            z0_or_zdiff_ohm=round(z_diff, 2),
            z_odd_ohm=round(z_odd, 2),
            z_even_ohm=round(z_even, 2),
            er_eff=round(er_eff, 3),
            c_pf_per_m=round(c_odd * 1e12, 2),
            l_nh_per_m=round(l_nh_m, 2),
            formula_ref_ohm=z_ref,
            cross_check_err_pct=round(err_pct, 2),
            grid_shape=(ny, nx),
            field_svg=svg,
        )

    # Single-ended structures: MICROSTRIP, STRIPLINE, CPWG
    if st == "STRIPLINE":
        b_h = h
        y_bot = 0.5 * (b_h - t)
        y_top = y_bot + t
        x_core = w * 0.5 + max(w * 0.6, 5.0)
        x_max = max(x_core + 6.0 * b_h, x_core + 6.0 * w)
        fine_dx = max(min(w / 12.0, 0.75), 0.25)
        fine_dy = max(min(t / 2.0, b_h / 16.0, 0.7), 0.22)
        xs = _build_graded_axis(-x_core, x_core, fine_dx, -x_max, x_max, must_include=[-w * 0.5, 0.0, w * 0.5])
        ys = _build_graded_axis(max(0.0, y_bot - 4.0), min(b_h, y_top + 4.0), fine_dy, 0.0, b_h, must_include=[0.0, y_bot, y_top, b_h])
        ny, nx = len(ys), len(xs)
        cell_er_diel = np.full((ny - 1, nx - 1), er, dtype=float)
        cell_er_air = np.ones((ny - 1, nx - 1), dtype=float)
        eps_tol, y_tol = fine_dx * 0.15, fine_dy * 0.15
        trace_mask = (
            (ys[:, None] >= y_bot - y_tol)
            & (ys[:, None] <= y_top + y_tol)
            & (xs[None, :] >= -w * 0.5 - eps_tol)
            & (xs[None, :] <= w * 0.5 + eps_tol)
        )
        gnd_mask = np.zeros((ny, nx), dtype=bool)
        gnd_mask[0, :] = True
        gnd_mask[-1, :] = True
        gnd_mask[:, 0] = True
        gnd_mask[:, -1] = True
        z_ref = stripline_z0_ohm(w, b_h, er, t)
    else:
        # MICROSTRIP or CPWG
        extra_x = (sg + max(w * 0.8, 8.0)) if st == "CPWG" else max(w * 0.8, 6.0)
        x_core = w * 0.5 + extra_x
        x_max = max(x_core + 10.0 * h, x_core + 6.0 * w)
        y_max = h + t + max(10.0 * h, 6.0 * w)
        fine_dx = max(min(w / 12.0, sg / 6.0 if st == "CPWG" else w / 12.0, 0.8), 0.25)
        fine_dy = max(min(t / 2.0, h / 12.0, 0.7), 0.25)
        inc_x = [-w * 0.5, 0.0, w * 0.5]
        if st == "CPWG":
            inc_x.extend([-(w * 0.5 + sg), w * 0.5 + sg])
        xs = _build_graded_axis(-x_core, x_core, fine_dx, -x_max, x_max, must_include=inc_x)
        ys = _build_graded_axis(0.0, h + t + min(h * 0.6, 8.0), fine_dy, 0.0, y_max, must_include=[0.0, h, h + t])
        ny, nx = len(ys), len(xs)
        ym = 0.5 * (ys[:-1] + ys[1:])
        cell_er_diel = np.where(ym[:, None] < h, er, 1.0) * np.ones((ny - 1, nx - 1))
        cell_er_air = np.ones((ny - 1, nx - 1), dtype=float)
        eps_tol, y_tol = fine_dx * 0.15, fine_dy * 0.15
        in_y = (ys[:, None] >= h - y_tol) & (ys[:, None] <= h + t + y_tol)
        trace_mask = in_y & (xs[None, :] >= -w * 0.5 - eps_tol) & (xs[None, :] <= w * 0.5 + eps_tol)
        gnd_mask = np.zeros((ny, nx), dtype=bool)
        gnd_mask[0, :] = True
        gnd_mask[-1, :] = True
        gnd_mask[:, 0] = True
        gnd_mask[:, -1] = True
        if st == "CPWG":
            coplanar_gnd = in_y & ((xs[None, :] <= -(w * 0.5 + sg) + eps_tol) | (xs[None, :] >= (w * 0.5 + sg) - eps_tol))
            gnd_mask = gnd_mask | coplanar_gnd
            z_ref = cpwg_z0_ohm(w, sg, h, er, t)
        else:
            z_ref = microstrip_z0_ohm(w, h, er, t)

    dmask = gnd_mask | trace_mask
    dval = np.zeros((ny, nx), dtype=float)
    dval[trace_mask] = 1.0
    phi_d, c_d = _solve_laplace_fvm(xs, ys, cell_er_diel, dmask, dval, trace_mask)
    _, c_0 = _solve_laplace_fvm(xs, ys, cell_er_air, dmask, dval, trace_mask)

    z0 = 1.0 / (C0_M_S * math.sqrt(c_d * c_0))
    er_eff = c_d / c_0
    l_nh_m = (z0 * z0 * c_d) * 1e9
    err_pct = (z0 - z_ref) / max(z_ref, 1e-6) * 100.0
    svg = (
        _render_cross_section_svg(
            xs, ys, phi_d, structure=st, w_mil=w, h_mil=h, t_mil=t, spacing_or_gap_mil=sg,
            z_field=z0, z_ref=z_ref, er_eff=er_eff, err_pct=err_pct,
        )
        if render_svg
        else ""
    )
    return Field2DImpedanceResult(
        structure=st,
        w_mil=round(w, 2),
        h_mil=round(h, 2),
        er=er,
        t_mil=round(t, 3),
        spacing_or_gap_mil=round(sg, 2),
        z0_or_zdiff_ohm=round(z0, 2),
        z_odd_ohm=None,
        z_even_ohm=None,
        er_eff=round(er_eff, 3),
        c_pf_per_m=round(c_d * 1e12, 2),
        l_nh_per_m=round(l_nh_m, 2),
        formula_ref_ohm=z_ref,
        cross_check_err_pct=round(err_pct, 2),
        grid_shape=(ny, nx),
        field_svg=svg,
    )
