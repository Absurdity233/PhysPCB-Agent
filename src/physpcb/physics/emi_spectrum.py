"""Zero-dependency return-path EMI emission model (CISPR 32 Class B 3 m) and via inductance.

Quantifies:
1. Analytical twin-via parallel-plate loop inductance delta_L = (mu0 * t / pi) * acosh(s / (2*r)).
2. Symmetric trapezoidal clock/data Fourier harmonic spectrum (f0, rise time tr, duty D).
3. Far-field differential-mode (PCB loop) + common-mode (1 m attached cable driven by delta_L * dI/dt)
   electric field strength against CISPR 32 Class B 3 m quasi-peak limits (40 / 47 dBuV/m).
4. Self-contained inline SVG harmonic spectrum chart (single or before/after comparison).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from html import escape
from typing import Any, Dict, List, Optional

MU0 = 4.0 * math.pi * 1e-7          # H/m
C0 = 2.99792458e8                   # m/s
ETA0 = 376.730313668                # Ohm (free-space wave impedance)

CISPR32_BAND_LOW_HZ = 30e6
CISPR32_BAND_STEP_HZ = 230e6
CISPR32_BAND_HIGH_HZ = 1000e6
CISPR32_LIMIT_LOW_DBUVM = 40.0
CISPR32_LIMIT_HIGH_DBUVM = 47.0


@dataclass(frozen=True)
class EmiWaveform:
    """Reference trapezoidal excitation waveform for harmonic emission screening."""

    clock_mhz: float = 50.0
    rise_ns: float = 1.0
    current_ma: float = 1.0
    duty: float = 0.5


@dataclass(frozen=True)
class EmiHarmonicLine:
    """Single harmonic line inside the CISPR 32 radiated band (30-1000 MHz)."""

    harmonic: int
    freq_mhz: float
    current_ma: float
    dm_dbuvm: float
    cm_dbuvm: float
    total_dbuvm: float
    limit_dbuvm: float
    margin_db: float  # positive = passing headroom, negative = exceedance


@dataclass
class EmiSpectrumReport:
    """Quantitative CISPR 32 Class B 3 m harmonic radiation screening report."""

    net_name: str
    source_kind: str
    delta_l_nh: float
    loop_area_mm2: float
    waveform: EmiWaveform
    cable_len_m: float = 1.0
    z_cm_ohm: float = 150.0
    dist_m: float = 3.0
    harmonics: List[EmiHarmonicLine] = field(default_factory=list)
    worst_harmonic: Optional[EmiHarmonicLine] = None
    worst_margin_db: Optional[float] = None
    compliant: bool = True
    max_compliant_current_ma: Optional[float] = None
    verdict: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "net_name": self.net_name,
            "source_kind": self.source_kind,
            "delta_l_nh": round(self.delta_l_nh, 3),
            "loop_area_mm2": round(self.loop_area_mm2, 3),
            "waveform": {
                "clock_mhz": self.waveform.clock_mhz,
                "rise_ns": self.waveform.rise_ns,
                "current_ma": self.waveform.current_ma,
                "duty": self.waveform.duty,
            },
            "cable_len_m": self.cable_len_m,
            "z_cm_ohm": self.z_cm_ohm,
            "dist_m": self.dist_m,
            "harmonic_count": len(self.harmonics),
            "worst_freq_mhz": self.worst_harmonic.freq_mhz if self.worst_harmonic else None,
            "worst_harmonic_n": self.worst_harmonic.harmonic if self.worst_harmonic else None,
            "worst_total_dbuvm": self.worst_harmonic.total_dbuvm if self.worst_harmonic else None,
            "worst_dm_dbuvm": self.worst_harmonic.dm_dbuvm if self.worst_harmonic else None,
            "worst_cm_dbuvm": self.worst_harmonic.cm_dbuvm if self.worst_harmonic else None,
            "worst_limit_dbuvm": self.worst_harmonic.limit_dbuvm if self.worst_harmonic else None,
            "worst_margin_db": round(self.worst_margin_db, 2) if self.worst_margin_db is not None else None,
            "compliant": self.compliant,
            "max_compliant_current_ma": (
                round(self.max_compliant_current_ma, 4) if self.max_compliant_current_ma is not None else None
            ),
            "verdict": self.verdict,
        }


def _sinc_norm(x: float) -> float:
    """Normalized sinc(x) = sin(pi * x) / (pi * x) with exact integer zeros."""
    if abs(x) < 1e-12:
        return 1.0
    nearest = round(x)
    if nearest != 0 and abs(x - nearest) < 1e-12:
        return 0.0
    px = math.pi * x
    return math.sin(px) / px


def twin_via_inductance_nh(spacing_mm: float, via_radius_mm: float, plane_sep_mm: float) -> float:
    """Analytical parallel-plate twin-via loop inductance [nH].

    Formula: delta_L = (mu0 * t / pi) * acosh(s / (2 * r))
    where:
      - s = spacing_mm (center-to-center distance between signal via and return via)
      - r = via_radius_mm (via barrel radius)
      - t = plane_sep_mm (vertical distance between the two reference planes)
    """
    if spacing_mm <= 0.0 or via_radius_mm <= 0.0 or plane_sep_mm <= 0.0:
        return 0.0
    ratio = spacing_mm / (2.0 * via_radius_mm)
    if ratio <= 1.0:
        return 0.0
    t_m = plane_sep_mm * 1e-3
    l_h = (MU0 * t_m / math.pi) * math.acosh(ratio)
    return l_h * 1e9


def trapezoid_harmonic_a(
    n: int,
    f0_hz: float,
    ipk_a: float,
    tr_s: float,
    duty: float = 0.5,
) -> float:
    """Single-sided Fourier harmonic amplitude I_n [A] of a periodic trapezoidal pulse train.

    I_n = 2 * I_pk * D * |sinc(n * D)| * |sinc(n * f0 * t_r)|
    with normalized sinc(x) = sin(pi*x) / (pi*x).
    For an ideal 50% duty square wave (D=0.5, tr->0), odd harmonics equal 2*I_pk/(n*pi)
    and even harmonics are exactly zero.
    """
    if n <= 0 or f0_hz <= 0.0 or ipk_a <= 0.0 or not (0.0 < duty < 1.0):
        return 0.0
    tr = max(0.0, tr_s)
    amp = 2.0 * ipk_a * duty * abs(_sinc_norm(n * duty)) * abs(_sinc_norm(n * f0_hz * tr))
    return amp


def cispr32_class_b_3m_limit_dbuvm(freq_hz: float) -> Optional[float]:
    """CISPR 32 Class B 3 m quasi-peak radiated emission limit [dBuV/m]."""
    if freq_hz < CISPR32_BAND_LOW_HZ or freq_hz > CISPR32_BAND_HIGH_HZ:
        return None
    if freq_hz < CISPR32_BAND_STEP_HZ:
        return CISPR32_LIMIT_LOW_DBUVM
    return CISPR32_LIMIT_HIGH_DBUVM


def loop_dm_efield_v_m(
    freq_hz: float,
    current_a: float,
    loop_area_m2: float,
    *,
    dist_m: float = 3.0,
    ground_reflection: float = 2.0,
) -> float:
    """Far-field differential-mode electric field [V/m] from an electrically small PCB loop.

    E_DM = ground_reflection * (eta0 * pi * f^2 * A * I) / (c0^2 * d)
    With ground_reflection=2.0 (3 m OATS/SAC worst-case reflection), coefficient is 2.63e-14.
    """
    if freq_hz <= 0.0 or current_a <= 0.0 or loop_area_m2 <= 0.0 or dist_m <= 0.0:
        return 0.0
    return ground_reflection * (ETA0 * math.pi * (freq_hz ** 2) * loop_area_m2 * current_a) / ((C0 ** 2) * dist_m)


def cable_cm_efield_v_m(
    freq_hz: float,
    delta_l_h: float,
    current_a: float,
    *,
    cable_len_m: float = 1.0,
    z_cm_ohm: float = 150.0,
    dist_m: float = 3.0,
    ground_reflection: float = 2.0,
) -> float:
    """Far-field common-mode electric field [V/m] from an attached cable driven by return delta_L.

    V_CM = 2 * pi * f * delta_L * I
    I_CM = V_CM / Z_CM
    E_CM = ground_reflection * (eta0 * f * L_eff * I_CM) / (2 * c0 * d),
    where L_eff = min(cable_len_m, lambda / 2) caps the short-monopole approximation at half-wave resonance.
    """
    if freq_hz <= 0.0 or delta_l_h <= 0.0 or current_a <= 0.0 or cable_len_m <= 0.0 or z_cm_ohm <= 0.0 or dist_m <= 0.0:
        return 0.0
    v_cm = 2.0 * math.pi * freq_hz * delta_l_h * current_a
    i_cm = v_cm / z_cm_ohm
    wavelength_m = C0 / freq_hz
    l_eff = min(cable_len_m, 0.5 * wavelength_m)
    return ground_reflection * (ETA0 * freq_hz * l_eff * i_cm) / (2.0 * C0 * dist_m)


def efield_to_dbuvm(e_v_m: float) -> float:
    """Convert electric field strength [V/m] to [dBuV/m]."""
    if e_v_m <= 1e-18:
        return -240.0
    return 20.0 * math.log10(e_v_m * 1e6)


def compute_emi_spectrum(
    delta_l_nh: float,
    loop_area_mm2: float,
    waveform: Optional[EmiWaveform] = None,
    *,
    net_name: str = "",
    source_kind: str = "return_discontinuity",
    cable_len_m: float = 1.0,
    z_cm_ohm: float = 150.0,
    dist_m: float = 3.0,
    max_harmonics: int = 250,
) -> EmiSpectrumReport:
    """Evaluate CISPR 32 Class B 3 m DM + CM harmonic spectrum for a return-path discontinuity."""
    wf = waveform or EmiWaveform()
    f0_hz = max(wf.clock_mhz, 0.001) * 1e6
    ipk_a = max(wf.current_ma, 0.0) * 1e-3
    tr_s = max(wf.rise_ns, 0.0) * 1e-9
    dl_h = max(delta_l_nh, 0.0) * 1e-9
    area_m2 = max(loop_area_mm2, 0.0) * 1e-6

    n_start = max(1, int(math.ceil(CISPR32_BAND_LOW_HZ / f0_hz)))
    n_end = int(math.floor(CISPR32_BAND_HIGH_HZ / f0_hz))
    if n_end - n_start + 1 > max_harmonics:
        n_end = n_start + max_harmonics - 1

    lines: List[EmiHarmonicLine] = []
    for n in range(n_start, n_end + 1):
        freq_hz = n * f0_hz
        limit = cispr32_class_b_3m_limit_dbuvm(freq_hz)
        if limit is None:
            continue
        i_n = trapezoid_harmonic_a(n, f0_hz, ipk_a, tr_s, duty=wf.duty)
        if i_n <= 0.0:
            continue
        e_dm = loop_dm_efield_v_m(freq_hz, i_n, area_m2, dist_m=dist_m)
        e_cm = cable_cm_efield_v_m(
            freq_hz,
            dl_h,
            i_n,
            cable_len_m=cable_len_m,
            z_cm_ohm=z_cm_ohm,
            dist_m=dist_m,
        )
        e_tot = math.hypot(e_dm, e_cm)
        dm_db = round(efield_to_dbuvm(e_dm), 2)
        cm_db = round(efield_to_dbuvm(e_cm), 2)
        tot_db = round(efield_to_dbuvm(e_tot), 2)
        margin = round(limit - tot_db, 2)
        lines.append(
            EmiHarmonicLine(
                harmonic=n,
                freq_mhz=round(freq_hz / 1e6, 3),
                current_ma=round(i_n * 1e3, 6),
                dm_dbuvm=dm_db,
                cm_dbuvm=cm_db,
                total_dbuvm=tot_db,
                limit_dbuvm=limit,
                margin_db=margin,
            )
        )

    if not lines:
        return EmiSpectrumReport(
            net_name=net_name,
            source_kind=source_kind,
            delta_l_nh=round(max(delta_l_nh, 0.0), 3),
            loop_area_mm2=round(max(loop_area_mm2, 0.0), 3),
            waveform=wf,
            cable_len_m=cable_len_m,
            z_cm_ohm=z_cm_ohm,
            dist_m=dist_m,
            harmonics=[],
            worst_harmonic=None,
            worst_margin_db=None,
            compliant=True,
            max_compliant_current_ma=None,
            verdict="当前激励波形在 30–1000 MHz 频段内无有效非零谐波分量。",
        )

    worst = min(lines, key=lambda h: (h.margin_db, -h.total_dbuvm))
    # Recompute exact unrounded margin at worst harmonic so scaling back to 0 dB is numerically exact.
    freq_w = worst.harmonic * f0_hz
    i_w = trapezoid_harmonic_a(worst.harmonic, f0_hz, ipk_a, tr_s, duty=wf.duty)
    e_w = math.hypot(
        loop_dm_efield_v_m(freq_w, i_w, area_m2, dist_m=dist_m),
        cable_cm_efield_v_m(freq_w, dl_h, i_w, cable_len_m=cable_len_m, z_cm_ohm=z_cm_ohm, dist_m=dist_m),
    )
    exact_margin = worst.limit_dbuvm - efield_to_dbuvm(e_w)
    max_i_ma = wf.current_ma * (10.0 ** (exact_margin / 20.0)) if e_w > 1e-18 else None
    compliant = exact_margin >= 0.0

    dom = "共模线缆辐射主导" if worst.cm_dbuvm >= worst.dm_dbuvm else "差模环路辐射主导"
    if compliant:
        verdict = (
            f"在参考激励（{wf.clock_mhz:g} MHz / tr={wf.rise_ns:g} ns / Ipk={wf.current_ma:g} mA）下满足 "
            f"CISPR 32 Class B 3m 限值，最窄裕量 {exact_margin:+.1f} dB @ {worst.freq_mhz:g} MHz（{dom}）。"
        )
    else:
        max_txt = f"，最大合规峰值电流仅 {max_i_ma:.3f} mA" if max_i_ma is not None else ""
        verdict = (
            f"在参考激励下于 {worst.freq_mhz:g} MHz（第 {worst.harmonic} 次谐波）超限 "
            f"{abs(exact_margin):.1f} dB（{worst.total_dbuvm:.1f} vs {worst.limit_dbuvm:.0f} dBμV/m，{dom}{max_txt}），"
            f"需就近补打回流缝合过孔压低 ΔL={delta_l_nh:.2f} nH。"
        )

    return EmiSpectrumReport(
        net_name=net_name,
        source_kind=source_kind,
        delta_l_nh=round(max(delta_l_nh, 0.0), 3),
        loop_area_mm2=round(max(loop_area_mm2, 0.0), 3),
        waveform=wf,
        cable_len_m=cable_len_m,
        z_cm_ohm=z_cm_ohm,
        dist_m=dist_m,
        harmonics=lines,
        worst_harmonic=worst,
        worst_margin_db=round(exact_margin, 2),
        compliant=compliant,
        max_compliant_current_ma=round(max_i_ma, 4) if max_i_ma is not None else None,
        verdict=verdict,
    )


def render_cispr32_spectrum_svg(
    before_spec: EmiSpectrumReport,
    after_spec: Optional[EmiSpectrumReport] = None,
    *,
    width: int = 680,
    height: int = 250,
    standalone: bool = False,
) -> str:
    """Render a zero-dependency inline SVG of CISPR 32 Class B 3 m harmonic emissions.

    Omits the `xmlns` attribute by default (`standalone=False`) so embedded HTML5 reports
    stay free of external URI strings while rendering natively in every browser.
    """
    pl, pt, pr, pb = 54, 38, 22, 36
    pw = width - pl - pr
    ph = height - pt - pb

    f_min, f_max = 30.0, 1000.0
    log_min, log_max = math.log10(f_min), math.log10(f_max)

    all_vals = [h.total_dbuvm for h in before_spec.harmonics]
    if after_spec is not None:
        all_vals.extend(h.total_dbuvm for h in after_spec.harmonics)
    y_min = 0.0
    y_max = max(70.0, math.ceil((max(all_vals, default=50.0) + 8.0) / 10.0) * 10.0)

    def sx(freq_mhz: float) -> float:
        clamped = min(max(freq_mhz, f_min), f_max)
        return pl + (math.log10(clamped) - log_min) / (log_max - log_min) * pw

    def sy(dbuvm: float) -> float:
        clamped = min(max(dbuvm, y_min), y_max)
        return pt + (1.0 - (clamped - y_min) / (y_max - y_min)) * ph

    ns = ' xmlns="http://www.w3.org/2000/svg"' if standalone else ""
    title_net = escape(before_spec.net_name or "回流不连续")
    if after_spec is not None and before_spec.worst_margin_db is not None and after_spec.worst_margin_db is not None:
        subtitle = (
            f"ΔL {before_spec.delta_l_nh:.2f}→{after_spec.delta_l_nh:.2f} nH ｜ "
            f"最差裕量 {before_spec.worst_margin_db:+.1f}→{after_spec.worst_margin_db:+.1f} dB"
        )
    elif before_spec.worst_margin_db is not None:
        subtitle = (
            f"ΔL={before_spec.delta_l_nh:.2f} nH ｜ "
            f"最差裕量 {before_spec.worst_margin_db:+.1f} dB"
            + (f" ｜ 最大合规电流 {before_spec.max_compliant_current_ma:.3f} mA" if before_spec.max_compliant_current_ma else "")
        )
    else:
        subtitle = f"ΔL={before_spec.delta_l_nh:.2f} nH"

    parts = [
        f'<svg{ns} viewBox="0 0 {width} {height}" role="img" '
        'aria-label="CISPR 32 Class B 3m Harmonic Radiation Spectrum" '
        'style="width:100%;height:auto;background:#0f172a;border-radius:10px;font-family:system-ui,sans-serif;">',
        f'<text x="16" y="21" fill="#f8fafc" font-size="12" font-weight="600">'
        f'CISPR 32 Class B (3m) 谐波辐射频谱 · {title_net}（{escape(subtitle)}）</text>',
    ]

    # Grid lines (Y: dBuV/m)
    y_step = 20.0 if y_max > 100.0 else 10.0
    yv = y_min
    while yv <= y_max + 1e-6:
        yy = sy(yv)
        parts.append(f'<line x1="{pl}" y1="{yy:.1f}" x2="{pl + pw}" y2="{yy:.1f}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="{pl - 6}" y="{yy + 3.5:.1f}" fill="#94a3b8" font-size="9.5" text-anchor="end">{yv:.0f}</text>')
        yv += y_step

    # Grid lines (X: log MHz)
    for fm in (30, 50, 100, 230, 500, 1000):
        xx = sx(float(fm))
        parts.append(f'<line x1="{xx:.1f}" y1="{pt}" x2="{xx:.1f}" y2="{pt + ph}" stroke="#1e293b" stroke-width="1"/>')
        parts.append(f'<text x="{xx:.1f}" y="{pt + ph + 14}" fill="#94a3b8" font-size="9.5" text-anchor="middle">{fm}</text>')

    parts.append(
        f'<text x="{pl + pw / 2:.1f}" y="{height - 6}" fill="#cbd5e1" font-size="10" text-anchor="middle">频率 (MHz, 对数坐标)</text>'
    )
    parts.append(
        f'<text x="14" y="{pt + ph / 2:.1f}" fill="#cbd5e1" font-size="10" text-anchor="middle" '
        f'transform="rotate(-90 14 {pt + ph / 2:.1f})">电场强度 (dBμV/m)</text>'
    )

    # CISPR 32 Class B 3m stepped limit line (40 dBuV/m @ 30-230 MHz, 47 dBuV/m @ 230-1000 MHz)
    x30, x230, x1000 = sx(30.0), sx(230.0), sx(1000.0)
    y40, y47 = sy(40.0), sy(47.0)
    parts.append(
        f'<polyline points="{x30:.1f},{y40:.1f} {x230:.1f},{y40:.1f} {x230:.1f},{y47:.1f} {x1000:.1f},{y47:.1f}" '
        'fill="none" stroke="#ef4444" stroke-width="2" stroke-dasharray="6,3"/>'
    )
    parts.append(
        f'<text x="{x230 + 6:.1f}" y="{y47 - 5:.1f}" fill="#fca5a5" font-size="9.5" font-weight="600">'
        'CISPR 32 Class B 3m (40 / 47 dBμV/m)</text>'
    )

    # Harmonic sticks (before)
    base_y = sy(y_min)
    for h in before_spec.harmonics:
        if h.total_dbuvm < y_min:
            continue
        xx = sx(h.freq_mhz)
        yy = sy(h.total_dbuvm)
        if after_spec is not None:
            color = "#f97316" if h.margin_db < 0 else "#64748b"
            opacity = "0.75"
            w_stroke = "2.2"
        else:
            color = "#ef4444" if h.margin_db < 0 else "#f59e0b" if h.margin_db < 6.0 else "#10b981"
            opacity = "0.92"
            w_stroke = "2.5"
        parts.append(
            f'<line x1="{xx:.1f}" y1="{base_y:.1f}" x2="{xx:.1f}" y2="{yy:.1f}" '
            f'stroke="{color}" stroke-width="{w_stroke}" stroke-opacity="{opacity}"/>'
        )

    # Optional after-fix overlay sticks
    if after_spec is not None:
        for h in after_spec.harmonics:
            if h.total_dbuvm < y_min:
                continue
            xx = sx(h.freq_mhz) + 2.2
            yy = sy(h.total_dbuvm)
            color = "#ef4444" if h.margin_db < 0 else "#10b981"
            parts.append(
                f'<line x1="{xx:.1f}" y1="{base_y:.1f}" x2="{xx:.1f}" y2="{yy:.1f}" '
                f'stroke="{color}" stroke-width="2.2" stroke-opacity="0.95"/>'
            )

    # Worst-harmonic callout
    target_spec = after_spec if (after_spec is not None and after_spec.worst_harmonic is not None) else before_spec
    if target_spec.worst_harmonic is not None:
        wh = target_spec.worst_harmonic
        wx, wy = sx(wh.freq_mhz), sy(wh.total_dbuvm)
        dot_color = "#ef4444" if wh.margin_db < 0 else "#10b981"
        parts.append(f'<circle cx="{wx:.1f}" cy="{wy:.1f}" r="4" fill="{dot_color}" stroke="#f8fafc" stroke-width="1.2"/>')
        anchor = "end" if wx > pl + pw * 0.65 else "start"
        tx = wx - 8 if anchor == "end" else wx + 8
        ty = max(pt + 12, wy - 6)
        parts.append(
            f'<text x="{tx:.1f}" y="{ty:.1f}" fill="#f8fafc" font-size="9.5" font-weight="600" text-anchor="{anchor}">'
            f'{wh.freq_mhz:g}MHz: {wh.total_dbuvm:.1f}dBμV/m ({wh.margin_db:+.1f}dB)</text>'
        )

    parts.append("</svg>")
    return "".join(parts)
