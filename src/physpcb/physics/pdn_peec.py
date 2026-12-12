"""Engine 2C: FastHenry2-Inspired PEEC Inductance & Frequency-Domain PDN Impedance Solver.

Implements:
1. Grover / FastHenry exact rectangular conductor partial self-inductance:
      L_self(l, w, t) = (mu0 / 2*pi) * l * [ln(2*l/(w+t)) + 0.5 + 0.2235*(w+t)/l]
   plus cylindrical plated via barrel inductance:
      L_via(h, d) = (mu0 / 2*pi) * h * [ln(4*h/d) + 1]
2. Multi-capacitor RLC + mounting-inductance parallel PDN frequency sweep (10 kHz .. 500 MHz)
   coupled with inter-plane parallel-plate capacitance C_plane = eps0 * er * A / h.
3. Anti-resonance peak detection (parallel resonance between bulk & high-frequency decaps)
   against target PDN impedance Z_target = (V_nom * ripple_pct) / I_transient.
4. Self-contained log-log Bode impedance SVG plot for offline reports & showcase.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from html import escape
from typing import Dict, List, Optional, Tuple

import numpy as np

from physpcb.models import MIL_TO_MM, PcbProjectModel, PhysicsFinding
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.pdn_sweep import adaptive_sweep

MU0 = 4.0 * math.pi * 1e-7  # H/m
EPS0 = 8.854187817e-12  # F/m
MIL_TO_M = 2.54e-5

_CAP_VAL_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?f?\b", re.IGNORECASE)
_CAP_UNIT_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3}


def grover_trace_inductance_nh(length_mil: float, width_mil: float, thickness_mil: float = 1.378) -> float:
    """Exact Grover rectangular-bar partial self-inductance [nH] (FastHenry2 PEEC basis)."""
    l_m = max(length_mil, 1.0) * MIL_TO_M
    w_m = max(width_mil, 1.0) * MIL_TO_M
    t_m = max(thickness_mil, 0.2) * MIL_TO_M
    wt = w_m + t_m
    ratio = max(2.0 * l_m / wt, 1.2)
    l_h = (MU0 / (2.0 * math.pi)) * l_m * (math.log(ratio) + 0.5 + 0.2235 * (wt / l_m))
    return round(l_h * 1e9, 4)


def via_barrel_inductance_nh(height_mm: float = 1.6, hole_diam_mil: float = 12.0) -> float:
    """Cylindrical plated via barrel inductance [nH] (Goldfarb/Pucel closed form)."""
    h_m = max(height_mm, 0.1) * 1e-3
    d_m = max(hole_diam_mil, 4.0) * MIL_TO_M
    l_h = (MU0 / (2.0 * math.pi)) * h_m * (math.log(max(4.0 * h_m / d_m, 1.5)) + 1.0)
    return round(l_h * 1e9, 4)


def parse_capacitance_farads(value_str: str) -> Optional[float]:
    """Parse engineering capacitor values like '100nF', '10uF', '0.1uF', '22pF', '4.7u'."""
    s = (value_str or "").strip()
    if not s:
        return None
    m = _CAP_VAL_RE.search(s)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if not unit:
        # Bare numbers without F/unit on schematics are ambiguous; ignore unless explicit F
        if "f" not in s.lower():
            return None
        return num
    return num * _CAP_UNIT_SCALE.get(unit, 1e-6)


def estimate_cap_esr_esl(cap_f: float, footprint_name: str = "") -> Tuple[float, float]:
    """Estimate realistic MLCC/tantalum ESR [Ohm] and package ESL [nH] from value & footprint."""
    fp = (footprint_name or "").upper()
    if "0201" in fp:
        esl_nh = 0.35
    elif "0402" in fp:
        esl_nh = 0.50
    elif "0603" in fp:
        esl_nh = 0.70
    elif "0805" in fp:
        esl_nh = 0.95
    elif "1206" in fp or "1210" in fp:
        esl_nh = 1.20
    elif any(k in fp for k in ("CAP-D", "ECAP", "SMD_D", "TAN", "CASE")):
        esl_nh = 2.80
    else:
        esl_nh = 0.75 if cap_f <= 1e-6 else (1.1 if cap_f <= 47e-6 else 2.5)

    # Realistic MLCC ESR drops at high capacitance up to ~10uF, rises for bulk electrolytic >= 47uF
    if cap_f >= 47e-6:
        esr = 0.08
    elif cap_f >= 4.7e-6:
        esr = 0.012
    elif cap_f >= 0.47e-6:
        esr = 0.020
    elif cap_f >= 47e-9:
        esr = 0.035
    else:
        esr = 0.090
    return esr, esl_nh


@dataclass
class DecapBranchSpec:
    designator: str
    value_str: str
    cap_f: float
    esr_ohm: float
    pkg_esl_nh: float
    mount_inductance_nh: float
    self_res_mhz: float


@dataclass
class AntiResonancePeak:
    freq_mhz: float
    z_ohm: float
    exceeds_target: bool


@dataclass
class PdnImpedanceReport:
    net_name: str
    target_z_ohm: float
    plane_cap_pf: float
    decap_branches: List[DecapBranchSpec]
    freq_hz: List[float]
    z_mag_ohm: List[float]
    max_z_in_band_ohm: float
    max_z_freq_mhz: float
    anti_resonances: List[AntiResonancePeak]
    findings: List[PhysicsFinding] = field(default_factory=list)
    bode_svg: str = ""
    remediated_max_z_ohm: Optional[float] = None
    peak_reduction_db: float = 0.0
    remediation_note: str = ""
    frequency_convergence: dict = field(default_factory=dict)


def solve_pdn_rlc_sweep(
    branches: List[Tuple[float, float, float]],  # [(C_F, ESR_ohm, L_total_H), ...]
    *,
    plane_cap_f: float = 0.0,
    vrm_r_ohm: float = 0.015,
    vrm_l_h: float = 250e-9,
    f_start_hz: float = 1e4,
    f_stop_hz: float = 5e8,
    n_points: int = 220,
) -> Tuple[np.ndarray, np.ndarray]:
    """Sample the RLC model at requested points. Report peaks use adaptive refinement."""
    freqs = np.geomspace(f_start_hz, f_stop_hz, n_points)
    return freqs, _rlc_values(freqs, branches, plane_cap_f, vrm_r_ohm, vrm_l_h)


def _rlc_values(freqs, branches, plane_cap_f, vrm_r_ohm=0.015, vrm_l_h=250e-9):
    omega = 2.0 * np.pi * freqs
    jw = 1j * omega

    # VRM bulk source branch: R_vrm + j*w*L_vrm
    y_total = 1.0 / (vrm_r_ohm + jw * vrm_l_h)
    # Inter-plane parallel-plate capacitance (with mild FR-4 loss tangent ~0.02)
    if plane_cap_f > 0.0:
        y_total = y_total + jw * plane_cap_f * (1.0 - 0.02j)

    for c_f, esr, l_h in branches:
        if c_f <= 0.0:
            continue
        z_branch = esr + jw * max(l_h, 1e-12) + 1.0 / (jw * c_f)
        y_total = y_total + 1.0 / z_branch

    return np.abs(1.0 / y_total)


def _render_pdn_bode_svg(
    net_name: str,
    freqs: np.ndarray,
    z_mag: np.ndarray,
    target_z: float,
    peaks: List[AntiResonancePeak],
    *,
    z_remediated: Optional[np.ndarray] = None,
    peak_reduction_db: float = 0.0,
) -> str:
    w, h = 720, 320
    pl, pt, pr, pb = 58, 40, 24, 42
    pw, ph = w - pl - pr, h - pt - pb

    log_f = np.log10(freqs)
    f0, f1 = float(log_f[0]), float(log_f[-1])
    z_clipped = np.clip(z_mag, 1e-3, 1e2)
    log_z = np.log10(z_clipped)
    all_log_z = log_z
    if z_remediated is not None:
        log_z_rem = np.log10(np.clip(z_remediated, 1e-3, 1e2))
        all_log_z = np.concatenate([log_z, log_z_rem])
    else:
        log_z_rem = None
    z_min = min(-2.5, math.floor(float(np.min(all_log_z))))
    z_max = max(1.0, math.ceil(float(np.max(all_log_z))))

    def sx(lf: float) -> float:
        return pl + (lf - f0) / max(f1 - f0, 1e-6) * pw

    def sy(lz: float) -> float:
        return pt + (z_max - lz) / max(z_max - z_min, 1e-6) * ph

    title_suffix = f" | 假设方案预计降低 {peak_reduction_db:.1f} dB" if (z_remediated is not None and peak_reduction_db > 0.5) else ""
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="18" y="23" fill="#f8fafc" font-size="13" font-weight="600">'
        f'PDN PEEC 频域阻抗谱 Z(f) ({escape(net_name)}) | Target = {target_z*1000:.0f} mΩ{title_suffix}</text>',
    ]

    # Grid lines
    for dec in range(int(math.ceil(f0)), int(math.floor(f1)) + 1):
        gx = sx(float(dec))
        lbl = f"{10**(dec-6):g}M" if dec >= 6 else (f"{10**(dec-3):g}k" if dec >= 3 else f"{10**dec:g}")
        parts.append(f'<line x1="{gx:.1f}" y1="{pt}" x2="{gx:.1f}" y2="{pt+ph}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="{gx-10:.1f}" y="{pt+ph+16}" fill="#94a3b8" font-size="10">{lbl}Hz</text>')
    for dec_z in range(int(z_min), int(z_max) + 1):
        gy = sy(float(dec_z))
        lbl = f"{10**dec_z:g}Ω" if dec_z >= 0 else f"{10**(dec_z+3):g}mΩ"
        parts.append(f'<line x1="{pl}" y1="{gy:.1f}" x2="{pl+pw}" y2="{gy:.1f}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="8" y="{gy+3:.1f}" fill="#94a3b8" font-size="10">{lbl}</text>')

    # Target impedance horizontal threshold
    yt = sy(math.log10(max(target_z, 1e-3)))
    parts.append(f'<line x1="{pl}" y1="{yt:.1f}" x2="{pl+pw}" y2="{yt:.1f}" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="6,4"/>')
    parts.append(f'<text x="{pl+pw-118}" y="{yt-5:.1f}" fill="#fbbf24" font-size="10.5">Z_target = {target_z*1000:.0f} mΩ</text>')

    # Remediated PDN overlay curve (Before vs After decoupling optimization)
    if log_z_rem is not None:
        pts_rem = " ".join(f"{sx(float(lf)):.1f},{sy(float(lz)):.1f}" for lf, lz in zip(log_f, log_z_rem))
        parts.append(f'<polyline points="{pts_rem}" fill="none" stroke="#34d399" stroke-width="2.0" stroke-dasharray="5,3"/>')
        parts.append(f'<line x1="{pl+6}" y1="{pt+12}" x2="{pl+24}" y2="{pt+12}" stroke="#38bdf8" stroke-width="2.2"/>')
        parts.append(f'<text x="{pl+28}" y="{pt+15}" fill="#7dd3fc" font-size="10">当前估算 Z(f)</text>')
        parts.append(f'<line x1="{pl+108}" y1="{pt+12}" x2="{pl+126}" y2="{pt+12}" stroke="#34d399" stroke-width="2.0" stroke-dasharray="4,2"/>')
        parts.append(f'<text x="{pl+130}" y="{pt+15}" fill="#6ee7b7" font-size="10">假设追加低ESL 0402 去耦阵列</text>')

    # Current PDN curve
    pts = " ".join(f"{sx(float(lf)):.1f},{sy(float(lz)):.1f}" for lf, lz in zip(log_f, log_z))
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#38bdf8" stroke-width="2.2"/>')

    # Highlight anti-resonance peaks
    for pk in peaks[:3]:
        px = sx(math.log10(max(pk.freq_mhz * 1e6, 1.0)))
        py = sy(math.log10(max(pk.z_ohm, 1e-3)))
        col = "#ef4444" if pk.exceeds_target else "#34d399"
        parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="{col}" stroke="#fff" stroke-width="1.2"/>')
        parts.append(
            f'<text x="{min(px+7, w-155):.1f}" y="{max(py-6, pt+12):.1f}" fill="{col}" font-size="10" font-weight="600">'
            f'Peak {pk.z_ohm*1000:.0f}mΩ @ {pk.freq_mhz:.1f}MHz</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def analyze_pdn_peec(
    project: PcbProjectModel,
    *,
    net_name: str,
    nominal_voltage_v: float = 5.0,
    transient_current_a: float = 1.5,
    ripple_pct: float = 5.0,
    dielectric_h_mm: float = 0.2104,
    er: float = 4.5,
    eval_band_mhz: Tuple[float, float] = (0.1, 100.0),
) -> PdnImpedanceReport:
    """Compute exact PEEC mounting inductances and multi-capacitor PDN impedance spectrum."""
    target_z = round((nominal_voltage_v * (ripple_pct / 100.0)) / max(transient_current_a, 0.1), 4)
    l_via = via_barrel_inductance_nh(project.board_thickness_mm, 12.0)
    t_mil = (project.copper_oz or 1.0) * 1.378

    # Estimate inter-plane parallel-plate capacitance when target net has a dedicated pour plane
    plane_area_m2 = 0.0
    from shapely.geometry import Polygon

    for pour in project.pours.values():
        if pour.net_name == net_name and pour.outline_polygons:
            for ring in pour.outline_polygons:
                if len(ring) >= 4:
                    p = Polygon(ring)
                    if not p.is_valid:
                        p = p.buffer(0)
                    plane_area_m2 += p.area * (MIL_TO_M ** 2)
    plane_cap_f = (EPS0 * er * plane_area_m2 / (dielectric_h_mm * 1e-3)) if plane_area_m2 > 0 else 0.0

    # Collect all decoupling capacitors attached to net_name and GND
    ic_pwr_pts: List[Tuple[float, float]] = []
    for c in project.components.values():
        if c.designator.upper().startswith(("U", "IC")) or len(c.pads) >= 4:
            for p in c.pads:
                if p.net_name == net_name:
                    ic_pwr_pts.append((p.x, p.y))

    decap_specs: List[DecapBranchSpec] = []
    rlc_branches: List[Tuple[float, float, float]] = []
    for comp in project.components.values():
        if not comp.designator.upper().startswith("C") or len(comp.pads) != 2:
            continue
        nets = {p.net_name for p in comp.pads}
        if net_name not in nets or not any(_is_gnd_net(n) for n in nets):
            continue
        cap_f = parse_capacitance_farads(comp.value) or 100e-9
        esr, pkg_esl_nh = estimate_cap_esr_esl(cap_f, comp.footprint_name)

        # Compute PEEC mounting loop trace length to nearest IC power pin (or pad-to-pad tie)
        pwr_pad = next(p for p in comp.pads if p.net_name == net_name)
        if ic_pwr_pts:
            dist_mil = min(math.hypot(pwr_pad.x - ix, pwr_pad.y - iy) for ix, iy in ic_pwr_pts)
        else:
            dist_mil = 80.0
        loop_len_mil = max(35.0, min(dist_mil * 1.4, 800.0))
        l_trace_nh = grover_trace_inductance_nh(loop_len_mil, 12.0, t_mil)
        # Parallel return via + pad tie inductance
        mount_l_nh = round(l_trace_nh + 2.0 * l_via, 3)
        total_l_h = (pkg_esl_nh + mount_l_nh) * 1e-9
        srf_mhz = round(1.0 / (2.0 * math.pi * math.sqrt(cap_f * total_l_h)) * 1e-6, 2)

        decap_specs.append(
            DecapBranchSpec(
                designator=comp.designator,
                value_str=comp.value or "100nF(est)",
                cap_f=cap_f,
                esr_ohm=esr,
                pkg_esl_nh=pkg_esl_nh,
                mount_inductance_nh=mount_l_nh,
                self_res_mhz=srf_mhz,
            )
        )
        rlc_branches.append((cap_f, esr, total_l_h))

    rem_branches = [(c, esr, min(lh, 2.2e-9)) for (c, esr, lh) in rlc_branches]
    rem_branches.extend([
        (10e-6, 0.015, 1.8e-9), (100e-9, 0.030, 1.1e-9), (100e-9, 0.030, 1.1e-9),
        (10e-9, 0.055, 0.95e-9), (1e-9, 0.090, 0.85e-9),
    ])

    # Detect local anti-resonance maxima inside [eval_band_mhz]
    f_lo, f_hi = eval_band_mhz[0] * 1e6, eval_band_mhz[1] * 1e6
    if not (0 < f_lo < f_hi and math.isfinite(f_hi)):
        raise ValueError("Invalid PDN evaluation band")

    def response(hz):
        return np.array([_rlc_values(hz, branches, plane_cap_f) for branches in (rlc_branches, rem_branches)])

    diagnostics = {}
    grid, (z,) = adaptive_sweep([(response, diagnostics)], np.geomspace(f_lo, f_hi, 301))
    # Preserve the 220-point display API. Overlay both band edges and the actual
    # extrema of both models, leaving the acceptance decision on the full grid.
    important = np.unique(np.r_[f_lo, f_hi, grid[z.argmax(axis=0)]])
    base = np.geomspace(min(1e4, f_lo), max(5e8, f_hi), 220-len(important)+2)[1:-1]
    if f_lo > 1e4:
        base[0] = 1e4
    if f_hi < 5e8:
        base[-1] = 5e8
    display = np.sort(np.r_[base, important])
    freqs, z_mag = grid, z[:, 0]
    peaks: List[AntiResonancePeak] = []
    for i in range(1, len(z_mag) - 1):
        if f_lo <= freqs[i] <= f_hi and z_mag[i] > z_mag[i - 1] and z_mag[i] > z_mag[i + 1]:
            if z_mag[i] > target_z * 0.7:
                peaks.append(
                    AntiResonancePeak(
                        freq_mhz=round(float(freqs[i]) * 1e-6, 2),
                        z_ohm=round(float(z_mag[i]), 4),
                        exceeds_target=bool(z_mag[i] > target_z),
                    )
                )
    peaks.sort(key=lambda pk: pk.z_ohm, reverse=True)

    idx_max = int(np.argmax(z_mag))
    max_z = float(z_mag[idx_max])
    max_z_mhz = float(freqs[idx_max]) * 1e-6

    findings: List[PhysicsFinding] = []
    if max_z > target_z:
        worst_pk = AntiResonancePeak(max_z_mhz, max_z, True)
        findings.append(
            PhysicsFinding(
                finding_id=f"PDN_{net_name}_ZMAX",
                engine="PDN_PEEC",
                severity="HIGH" if max_z > target_z * 2.0 else "MEDIUM",
                code="PDN_ANTIRESONANCE_EXCEEDED" if 0 < idx_max < len(grid)-1 else "PDN_TARGET_Z_EXCEEDED",
                title=(
                    f"电源网 {net_name} 频域 PDN 阻抗超标：在 {worst_pk.freq_mhz:.1f}MHz 达 {worst_pk.z_ohm*1000:.0f}mΩ "
                    f"> 目标 {target_z*1000:.0f}mΩ（{len(decap_specs)} 颗去耦电容）"
                ),
                net_name=net_name,
                target_ids=[d.designator for d in decap_specs[:4]],
                measured_value=round(worst_pk.z_ohm * 1000.0, 1),
                limit_value=round(target_z * 1000.0, 1),
                unit="mΩ",
                evidence=(
                    f"PEEC+RLC sweep ({eval_band_mhz[0]}-{eval_band_mhz[1]}MHz): "
                    f"Z_max={max_z*1000:.1f}mΩ @ {max_z_mhz}MHz vs Z_target={target_z*1000:.1f}mΩ; "
                    f"C_plane={plane_cap_f*1e12:.1f}pF, {len(peaks)} anti-resonance peak(s)"
                ),
                recommended_ops=["relocate_decoupling_cap", "add_via_array"],
            )
        )

    rem_max_z = float(z[:, 1].max())
    red_db = round(20.0 * math.log10(max(max_z, 1e-5) / max(rem_max_z, 1e-5)), 2) if (max_z > 0 and rem_max_z > 0) else 0.0
    rem_note = (
        f"假设方案（未改板复验）紧贴 IC 电源/地焊盘压缩安装电感至 ≤2.2nH 并并联 0402 (10μF + 2×100nF + 10nF + 1nF)，"
        f"带内峰值阻抗 {max_z*1000:.1f} → {rem_max_z*1000:.1f} mΩ（压低 -{max(red_db, 0.0):.1f} dB）"
    )

    freqs = display
    z_mag = _rlc_values(display, rlc_branches, plane_cap_f)
    z_rem = _rlc_values(display, rem_branches, plane_cap_f)
    svg = _render_pdn_bode_svg(
        net_name, freqs, z_mag, target_z, peaks, z_remediated=z_rem, peak_reduction_db=max(red_db, 0.0)
    )
    return PdnImpedanceReport(
        net_name=net_name,
        target_z_ohm=target_z,
        plane_cap_pf=round(plane_cap_f * 1e12, 2),
        decap_branches=decap_specs,
        freq_hz=[round(float(f), 1) for f in freqs],
        z_mag_ohm=[round(float(z), 5) for z in z_mag],
        max_z_in_band_ohm=max_z,
        max_z_freq_mhz=max_z_mhz,
        anti_resonances=peaks,
        findings=findings,
        bode_svg=svg,
        remediated_max_z_ohm=rem_max_z,
        peak_reduction_db=max(red_db, 0.0),
        remediation_note=rem_note,
        frequency_convergence=dict(diagnostics["convergence"], points=len(grid),
                                   peak_frequencies_hz=diagnostics["port_peak_frequencies_hz"],
                                   scope="Lumped RLC prediction only, no PCB revision verification"),
    )
