"""Engine 2B: JLCPCB Real Board-House Stackup Library & Controlled Impedance Solver.

Implements Hammerstad-Jensen microstrip single-ended impedance Z0 and
edge-coupled microstrip differential impedance Z_diff with binary-search width synthesis,
backed by official JLCPCB 2/4/6-layer dielectric press-fit parameters.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from physpcb.models import MIL_TO_MM, MM_TO_MIL, PcbProjectModel, PhysicsFinding, TrackModel


@dataclass(frozen=True)
class JlcStackupSpec:
    code: str
    layers: int
    dielectric_h_mm: float  # Outer signal layer to nearest reference plane
    er: float
    outer_copper_oz: float
    description: str
    stripline_b_mm: float = 0.45  # Total plane-to-plane dielectric height for inner stripline
    inner_copper_oz: float = 0.5

    @property
    def h_mil(self) -> float:
        return self.dielectric_h_mm * MM_TO_MIL

    @property
    def t_mil(self) -> float:
        return self.outer_copper_oz * 1.37795

    @property
    def b_mil(self) -> float:
        return self.stripline_b_mm * MM_TO_MIL

    @property
    def t_inner_mil(self) -> float:
        return self.inner_copper_oz * 1.37795


# Published JLCPCB standard impedance stackups (16 official 2/4/6/8-layer FR-4 press-fit presets)
JLCPCB_STACKUPS: Dict[str, JlcStackupSpec] = {
    # 4-layer 1.6mm (most widely ordered JLCPCB controlled-impedance presets)
    "JLC04161H-7628": JlcStackupSpec("JLC04161H-7628", 4, 0.2104, 4.60, 1.0, "4层 1.6mm 标准 7628 叠层 (PP=0.2104mm, Er=4.60)", stripline_b_mm=0.60, inner_copper_oz=0.5),
    "JLC04161H-3313": JlcStackupSpec("JLC04161H-3313", 4, 0.0994, 4.05, 1.0, "4层 1.6mm 阻抗 3313 叠层 (PP=0.0994mm, Er=4.05)", stripline_b_mm=0.45, inner_copper_oz=0.5),
    "JLC04161H-2313": JlcStackupSpec("JLC04161H-2313", 4, 0.1000, 4.05, 1.0, "4层 1.6mm 阻抗 2313 叠层 (PP=0.1000mm, Er=4.05)", stripline_b_mm=0.45, inner_copper_oz=0.5),
    "JLC04161H-2116": JlcStackupSpec("JLC04161H-2116", 4, 0.1164, 4.16, 1.0, "4层 1.6mm 阻抗 2116 叠层 (PP=0.1164mm, Er=4.16)", stripline_b_mm=0.48, inner_copper_oz=0.5),
    "JLC04162H-7628": JlcStackupSpec("JLC04162H-7628", 4, 0.2104, 4.60, 2.0, "4层 1.6mm 2oz 功率 7628 叠层 (外2oz/内1oz)", stripline_b_mm=0.60, inner_copper_oz=1.0),
    # 4-layer thin & thick boards (0.8 / 1.0 / 1.2 / 2.0 mm)
    "JLC04081H-3313": JlcStackupSpec("JLC04081H-3313", 4, 0.0994, 4.05, 1.0, "4层 0.8mm 超薄 3313 叠层 (PP=0.0994mm)", stripline_b_mm=0.38, inner_copper_oz=0.5),
    "JLC04101H-3313": JlcStackupSpec("JLC04101H-3313", 4, 0.0994, 4.05, 1.0, "4层 1.0mm 阻抗 3313 叠层 (PP=0.0994mm)", stripline_b_mm=0.42, inner_copper_oz=0.5),
    "JLC04121H-7628": JlcStackupSpec("JLC04121H-7628", 4, 0.2104, 4.60, 1.0, "4层 1.2mm 标准 7628 叠层 (PP=0.2104mm)", stripline_b_mm=0.50, inner_copper_oz=0.5),
    "JLC04121H-3313": JlcStackupSpec("JLC04121H-3313", 4, 0.0994, 4.05, 1.0, "4层 1.2mm 阻抗 3313 叠层 (PP=0.0994mm)", stripline_b_mm=0.42, inner_copper_oz=0.5),
    "JLC04201H-7628": JlcStackupSpec("JLC04201H-7628", 4, 0.2104, 4.60, 1.0, "4层 2.0mm 加厚 7628 叠层 (PP=0.2104mm)", stripline_b_mm=0.65, inner_copper_oz=0.5),
    # 6-layer 1.6mm & 1.2mm
    "JLC06161H-3313": JlcStackupSpec("JLC06161H-3313", 6, 0.0994, 4.05, 1.0, "6层 1.6mm 阻抗 3313 叠层 (H=0.0994mm, b=0.42mm)", stripline_b_mm=0.42, inner_copper_oz=0.5),
    "JLC06161H-2116": JlcStackupSpec("JLC06161H-2116", 6, 0.1164, 4.16, 1.0, "6层 1.6mm 阻抗 2116 叠层 (H=0.1164mm, b=0.46mm)", stripline_b_mm=0.46, inner_copper_oz=0.5),
    "JLC06161H-7628": JlcStackupSpec("JLC06161H-7628", 6, 0.2104, 4.60, 1.0, "6层 1.6mm 标准 7628 叠层 (H=0.2104mm, b=0.54mm)", stripline_b_mm=0.54, inner_copper_oz=0.5),
    # 8-layer 1.6mm
    "JLC08161H-3313": JlcStackupSpec("JLC08161H-3313", 8, 0.0994, 4.05, 1.0, "8层 1.6mm 阻抗 3313 叠层 (H=0.0994mm, b=0.36mm)", stripline_b_mm=0.36, inner_copper_oz=0.5),
    # 2-layer 1.6mm & 1.0mm
    "JLC02161H-2L": JlcStackupSpec("JLC02161H-2L", 2, 1.5100, 4.50, 1.0, "2层 1.6mm FR-4 常规双面板", stripline_b_mm=1.51, inner_copper_oz=1.0),
    "JLC02101H-2L": JlcStackupSpec("JLC02101H-2L", 2, 0.9300, 4.50, 1.0, "2层 1.0mm FR-4 薄双面板", stripline_b_mm=0.93, inner_copper_oz=1.0),
}


@dataclass
class ImpedanceCheckItem:
    net_name: str
    mode: str  # "SINGLE" | "DIFF"
    target_ohm: float
    measured_ohm: float
    error_pct: float
    current_width_mil: float
    recommended_width_mil: float
    spacing_mil: Optional[float]
    track_ids: List[str]
    stackup_code: str


@dataclass
class ImpedanceReport:
    stackup_code: str
    items: List[ImpedanceCheckItem] = field(default_factory=list)
    findings: List[PhysicsFinding] = field(default_factory=list)


def microstrip_parameters(w_mil: float, h_mil: float, er: float, t_mil: float) -> tuple[float, float]:
    """Effective width/height ratio and permittivity for the microstrip model."""
    w = max(w_mil, 1.0)
    h = max(h_mil, 1.0)
    t = max(t_mil, 0.1)
    # Effective width correction for finite trace thickness
    dw = (t / math.pi) * math.log(1.0 + (4.0 * math.e) / ((t / h) * (1.0 / math.tanh(math.sqrt(6.517 * w / h))) ** 2))
    we = w + dw
    u = we / h
    # Effective dielectric constant (Hammerstad-Jensen)
    a = 1.0 + (1.0 / 49.0) * math.log((u**4 + (u / 52.0) ** 2) / (u**4 + 0.432)) + (1.0 / 18.7) * math.log(1.0 + (u / 18.1) ** 3)
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    er_eff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 10.0 / u) ** (-a * b)
    return u, er_eff


def microstrip_z0_ohm(w_mil: float, h_mil: float, er: float, t_mil: float = 1.378) -> float:
    """Hammerstad-Jensen microstrip characteristic impedance Z0 [Ohm] with finite copper thickness."""
    u, er_eff = microstrip_parameters(w_mil, h_mil, er, t_mil)
    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u) ** 0.7528))
    z0_air = (60.0 / math.sqrt(er_eff)) * math.log(f_u / u + math.sqrt(1.0 + (2.0 / u) ** 2))
    return round(z0_air, 2)


def diff_microstrip_zdiff_ohm(w_mil: float, s_mil: float, h_mil: float, er: float, t_mil: float = 1.378) -> float:
    """Edge-coupled microstrip differential impedance Z_diff [Ohm] (IPC-2141 / Wadell coupling factor)."""
    z0 = microstrip_z0_ohm(w_mil, h_mil, er, t_mil)
    s = max(s_mil, 2.0)
    h = max(h_mil, 1.0)
    coupling = 0.48 * math.exp(-0.96 * (s / h))
    z_diff = 2.0 * z0 * (1.0 - coupling)
    return round(z_diff, 2)


def stripline_z0_ohm(w_mil: float, b_mil: float, er: float, t_mil: float = 0.689) -> float:
    """IPC-2141 / Cohn symmetric inner-layer stripline single-ended impedance Z0 [Ohm]."""
    w = max(w_mil, 1.0)
    b = max(b_mil, 2.0)
    t = max(t_mil, 0.1)
    denom = 0.67 * math.pi * (0.8 * w + t)
    arg = max(4.0 * b / denom, 1.05)
    z0 = (60.0 / math.sqrt(er)) * math.log(arg)
    return round(z0, 2)


def diff_stripline_zdiff_ohm(w_mil: float, s_mil: float, b_mil: float, er: float, t_mil: float = 0.689) -> float:
    """IPC-2141 edge-coupled inner-layer stripline differential impedance Z_diff [Ohm]."""
    z0 = stripline_z0_ohm(w_mil, b_mil, er, t_mil)
    s = max(s_mil, 2.0)
    b = max(b_mil, 2.0)
    coupling = 0.347 * math.exp(-2.9 * (s / b))
    return round(2.0 * z0 * (1.0 - coupling), 2)


def cpwg_z0_ohm(w_mil: float, gap_mil: float, h_mil: float, er: float, t_mil: float = 1.378) -> float:
    """Grounded Coplanar Waveguide (CPWG) characteristic impedance Z0 [Ohm] via exact elliptic integrals + finite sidewall capacitance."""
    from scipy.special import ellipk

    w = max(w_mil, 1.0)
    g = max(gap_mil, 1.5)
    h = max(h_mil, 1.0)
    t = max(t_mil, 0.0)

    k0 = min(max(w / (w + 2.0 * g), 1e-4), 0.9999)
    k0p = math.sqrt(max(1.0 - k0 * k0, 1e-8))

    arg_a = min(math.pi * w / (4.0 * h), 18.0)
    arg_b = min(math.pi * (w + 2.0 * g) / (4.0 * h), 18.0)
    k1 = min(max(math.tanh(arg_a) / max(math.tanh(arg_b), 1e-8), 1e-4), 0.9999)
    k1p = math.sqrt(max(1.0 - k1 * k1, 1e-8))

    r0 = float(ellipk(k0 * k0) / ellipk(k0p * k0p))
    r1 = float(ellipk(k1 * k1) / ellipk(k1p * k1p))
    # Finite copper thickness: air-side sidewall parallel-plate capacitance 2*(t/g) + edge-fringing to ground
    c_side_air = 2.0 * (t / g) + 1.15 * (t / h)
    c0_norm = 2.0 * (r0 + r1) + c_side_air
    c_norm = 2.0 * (r0 + er * r1) + c_side_air * 1.15
    z0 = (120.0 * math.pi) / math.sqrt(max(c_norm * c0_norm, 1e-8))
    return round(z0, 2)


@dataclass
class EtchToleranceReport:
    stackup_code: str
    topology: str
    mode: str
    nominal_w_mil: float
    nominal_z_ohm: float
    sensitivity_ohm_per_mm: float
    sensitivity_ohm_per_mil: float
    etch_tol_mm: float
    delta_z_ohm: float
    delta_z_pct: float
    target_z_tol_pct: float
    allowable_width_tol_mm: float
    manufacturable: bool
    summary: str


def analyze_etch_tolerance(
    w_mil: float,
    stackup: JlcStackupSpec,
    *,
    mode: str = "SINGLE",
    topology: str = "MICROSTRIP",
    spacing_or_gap_mil: float = 6.0,
    etch_tol_mm: float = 0.02,
    target_z_tol_pct: float = 10.0,
) -> EtchToleranceReport:
    """Compute fab etch-tolerance impedance sensitivity dZ/dW [Ohm/mm] & JLCPCB manufacturability budget."""
    topo = topology.upper().strip()
    md = mode.upper().strip()

    def _eval(wm: float) -> float:
        if topo == "CPWG":
            return cpwg_z0_ohm(wm, spacing_or_gap_mil, stackup.h_mil, stackup.er, stackup.t_mil)
        if topo == "STRIPLINE":
            if md == "DIFF":
                return diff_stripline_zdiff_ohm(wm, spacing_or_gap_mil, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            return stripline_z0_ohm(wm, stackup.b_mil, stackup.er, stackup.t_inner_mil)
        if md == "DIFF":
            return diff_microstrip_zdiff_ohm(wm, spacing_or_gap_mil, stackup.h_mil, stackup.er, stackup.t_mil)
        return microstrip_z0_ohm(wm, stackup.h_mil, stackup.er, stackup.t_mil)

    z_nom = _eval(w_mil)
    dw_mil = 0.2
    z_plus = _eval(w_mil + dw_mil)
    z_minus = _eval(max(1.5, w_mil - dw_mil))
    dz_dw_mil = (z_plus - z_minus) / (2.0 * dw_mil)
    dz_dw_mm = dz_dw_mil * MM_TO_MIL

    delta_z_ohm = abs(dz_dw_mm) * etch_tol_mm
    delta_z_pct = (delta_z_ohm / max(z_nom, 1e-6)) * 100.0
    max_dz_allowed = z_nom * (target_z_tol_pct / 100.0)
    allow_w_mm = max_dz_allowed / max(abs(dz_dw_mm), 1e-6)
    ok = delta_z_pct <= target_z_tol_pct
    verdict = "板厂蚀刻公差满足阻抗预算" if ok else "蚀刻漂移超出容差，建议加厚介质或放宽线宽"
    return EtchToleranceReport(
        stackup_code=stackup.code,
        topology=topo,
        mode=md,
        nominal_w_mil=round(w_mil, 2),
        nominal_z_ohm=round(z_nom, 2),
        sensitivity_ohm_per_mm=round(dz_dw_mm, 2),
        sensitivity_ohm_per_mil=round(dz_dw_mil, 3),
        etch_tol_mm=etch_tol_mm,
        delta_z_ohm=round(delta_z_ohm, 2),
        delta_z_pct=round(delta_z_pct, 2),
        target_z_tol_pct=target_z_tol_pct,
        allowable_width_tol_mm=round(allow_w_mm, 3),
        manufacturable=ok,
        summary=f"灵敏度 {dz_dw_mm:.2f} Ω/mm → 蚀刻 ±{etch_tol_mm}mm 引起 ±{delta_z_pct:.2f}% (±{delta_z_ohm:.2f}Ω)，允许 ±{allow_w_mm:.3f}mm：{verdict}",
    )


def solve_target_width_mil(
    target_ohm: float,
    stackup: JlcStackupSpec,
    *,
    mode: str = "SINGLE",
    topology: str = "MICROSTRIP",
    spacing_mil: float = 6.0,
    fixed_pitch_mil: Optional[float] = None,
    min_gap_mil: float = 5.2,
    w_min: float = 3.5,
    w_max: float = 120.0,
) -> float:
    """Binary search trace width (mil) matching target single-ended, CPWG, or differential impedance.

    Supports outer-layer microstrip, inner-layer stripline, and grounded coplanar waveguide (CPWG).
    """
    hi = min(w_max, fixed_pitch_mil - min_gap_mil) if (mode == "DIFF" and fixed_pitch_mil is not None) else w_max
    lo = min(w_min, hi)
    topo = topology.upper()
    is_strip = topo == "STRIPLINE"
    is_cpwg = topo == "CPWG"
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if is_cpwg:
            z = cpwg_z0_ohm(mid, max(spacing_mil, 2.0), stackup.h_mil, stackup.er, stackup.t_mil)
        elif mode == "DIFF":
            gap = (fixed_pitch_mil - mid) if fixed_pitch_mil is not None else spacing_mil
            if is_strip:
                z = diff_stripline_zdiff_ohm(mid, max(gap, 2.0), stackup.b_mil, stackup.er, stackup.t_inner_mil)
            else:
                z = diff_microstrip_zdiff_ohm(mid, max(gap, 2.0), stackup.h_mil, stackup.er, stackup.t_mil)
        else:
            if is_strip:
                z = stripline_z0_ohm(mid, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            else:
                z = microstrip_z0_ohm(mid, stackup.h_mil, stackup.er, stackup.t_mil)
        # Wider trace => lower impedance
        if z > target_ohm:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 2)


# Protocol auto-detection patterns: (regex, mode, target_ohm)
IMPEDANCE_RULES: List[Tuple[re.Pattern[str], str, float]] = [
    (re.compile(r"(?:usb.*(?:dp|dm|d\+|d-|p|n)|^(?:dp|dm|d\+|d-))\d*$", re.IGNORECASE), "DIFF", 90.0),
    (re.compile(r"(?:eth.*(?:tx|rx|td|rd|mdio)|rgmii|rmii|hdmi|lvds|mipi)", re.IGNORECASE), "DIFF", 100.0),
    (re.compile(r"can[_]?(?:h|l|p|n)\d*$", re.IGNORECASE), "DIFF", 120.0),
    (re.compile(r"(?:^rf_(?:in|out|ant|tx|rx)|^ant$|lora_rf|ble_rf|clk_50|sclk_hs)", re.IGNORECASE), "SINGLE", 50.0),
]

_LOWSPEED_EXCLUDE_RE = re.compile(
    r"(?:^|_)(?:3v3|5v|1v8|12v|vcc|vdd|vbus|gnd|led\d*|en[ab]?|rst|reset|btn|key|int\d*|pwr)(?:$|_)",
    re.IGNORECASE,
)


def _diff_pair_base(net: str) -> str:
    """Normalize a differential net name to its pair key (handles P814_USB_DP / DP1 / USB_DM)."""
    # Strip MCU port pin prefixes like P814_, PA11_, GPIO12_
    s = re.sub(r"^(?:p[a-z]?\d+|gpio\d+)[_-]+", "", net.strip(), flags=re.IGNORECASE)
    # Match bare DP/DM or DP1/DM1
    m_bare = re.match(r"^(?:dp|dm|d\+|d-)(\d*)$", s, flags=re.IGNORECASE)
    if m_bare:
        return f"USB_PAIR_{m_bare.group(1) or '0'}"
    # Strip trailing polarity marker while preserving trailing channel index if any
    s = re.sub(r"[_-]?(?:dp|dm|d\+|d-|p|n|h|l)(\d*)$", r"_\1", s, flags=re.IGNORECASE)
    return s.strip("_").upper()


def _estimate_pair_spacing_mil(tracks_a: List[TrackModel], tracks_b: List[TrackModel]) -> float:
    """Estimate edge-to-edge gap between a differential pair."""
    best = 999.0
    for ta in tracks_a:
        amx, amy = (ta.start_x + ta.end_x) / 2.0, (ta.start_y + ta.end_y) / 2.0
        for tb in tracks_b:
            if ta.layer_id != tb.layer_id:
                continue
            bmx, bmy = (tb.start_x + tb.end_x) / 2.0, (tb.start_y + tb.end_y) / 2.0
            center_d = math.hypot(amx - bmx, amy - bmy)
            edge_gap = max(3.5, center_d - (ta.width + tb.width) / 2.0)
            if edge_gap < best:
                best = edge_gap
    return round(best if best < 80.0 else 6.0, 2)


def analyze_controlled_impedance(
    project: PcbProjectModel,
    *,
    stackup_code: str = "JLC04161H-7628",
    tolerance_pct: float = 10.0,
) -> ImpedanceReport:
    """Audit impedance-controlled nets against JLCPCB stackup and compute exact target trace widths."""
    stackup = JLCPCB_STACKUPS.get(stackup_code, JLCPCB_STACKUPS["JLC04161H-7628"])
    tracks_by_net: Dict[str, List[TrackModel]] = {}
    for tr in project.tracks.values():
        if tr.net_name:
            tracks_by_net.setdefault(tr.net_name, []).append(tr)

    items: List[ImpedanceCheckItem] = []
    findings: List[PhysicsFinding] = []
    visited_diff_bases = set()

    for net, net_tracks in sorted(tracks_by_net.items()):
        if _LOWSPEED_EXCLUDE_RE.search(net):
            continue
        matched_mode: Optional[str] = None
        target_ohm = 0.0
        for pat, mode, z_tgt in IMPEDANCE_RULES:
            if pat.search(net):
                matched_mode = mode
                target_ohm = z_tgt
                break
        if not matched_mode:
            continue

        def _dominant_topology(tr_list: List[TrackModel]) -> str:
            inner_len = sum(max(t.length_mil, 0.1) for t in tr_list if t.layer_id >= 15)
            tot = sum(max(t.length_mil, 0.1) for t in tr_list)
            return "STRIPLINE" if (stackup.layers >= 4 and inner_len > tot * 0.5) else "MICROSTRIP"

        total_len = sum(max(t.length_mil, 0.1) for t in net_tracks)
        avg_w = round(sum(t.width * max(t.length_mil, 0.1) for t in net_tracks) / max(total_len, 0.1), 2)
        if matched_mode == "DIFF":
            base = _diff_pair_base(net)
            if base in visited_diff_bases:
                continue
            # Look for mate net
            mate_net = None
            for other in tracks_by_net:
                if other != net and not _LOWSPEED_EXCLUDE_RE.search(other) and _diff_pair_base(other) == base:
                    mate_net = other
                    break
            visited_diff_bases.add(base)
            pair_tracks = list(net_tracks) + (tracks_by_net.get(mate_net, []) if mate_net else [])
            topo = _dominant_topology(pair_tracks)
            spacing = _estimate_pair_spacing_mil(net_tracks, tracks_by_net[mate_net]) if mate_net else 6.0
            pair_len = sum(max(t.length_mil, 0.1) for t in pair_tracks)
            pair_w = round(sum(t.width * max(t.length_mil, 0.1) for t in pair_tracks) / max(pair_len, 0.1), 2)
            pitch_mil = (pair_w + spacing) if mate_net else None
            if topo == "STRIPLINE":
                z_meas = diff_stripline_zdiff_ohm(pair_w, spacing, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            else:
                z_meas = diff_microstrip_zdiff_ohm(pair_w, spacing, stackup.h_mil, stackup.er, stackup.t_mil)
            w_rec = solve_target_width_mil(target_ohm, stackup, mode="DIFF", topology=topo, spacing_mil=spacing, fixed_pitch_mil=pitch_mil)
            err_pct = round((z_meas - target_ohm) / target_ohm * 100.0, 1)
            label = f"{net}/{mate_net}" if mate_net else net
            tids = [t.line_id for t in pair_tracks]
            item = ImpedanceCheckItem(label, "DIFF", target_ohm, z_meas, err_pct, pair_w, w_rec, spacing, tids, stackup.code)
        else:
            topo = _dominant_topology(net_tracks)
            if topo == "STRIPLINE":
                z_meas = stripline_z0_ohm(avg_w, stackup.b_mil, stackup.er, stackup.t_inner_mil)
            else:
                z_meas = microstrip_z0_ohm(avg_w, stackup.h_mil, stackup.er, stackup.t_mil)
            w_rec = solve_target_width_mil(target_ohm, stackup, mode="SINGLE", topology=topo)
            err_pct = round((z_meas - target_ohm) / target_ohm * 100.0, 1)
            tids = [t.line_id for t in net_tracks]
            item = ImpedanceCheckItem(net, "SINGLE", target_ohm, z_meas, err_pct, avg_w, w_rec, None, tids, stackup.code)

        items.append(item)
        if abs(item.error_pct) > tolerance_pct:
            ref_tr = net_tracks[0]
            findings.append(
                PhysicsFinding(
                    finding_id=f"IMP_{item.net_name.replace('/', '_')}",
                    engine="LOOP_RETURN",
                    severity="HIGH" if abs(item.error_pct) > 18.0 else "MEDIUM",
                    code="IMPEDANCE_MISMATCH",
                    title=(
                        f"阻抗失配 {item.net_name}（{item.mode} 目标 {item.target_ohm:.0f}Ω）："
                        f"实算 {item.measured_ohm:.1f}Ω（偏差 {item.error_pct:+.1f}%），建议线宽 {item.current_width_mil:.1f}→{item.recommended_width_mil:.1f}mil"
                    ),
                    net_name=item.net_name,
                    target_ids=item.track_ids,
                    location_mil=(ref_tr.start_x, ref_tr.start_y),
                    measured_value=item.measured_ohm,
                    limit_value=item.target_ohm,
                    unit="Ω",
                    evidence=(
                        f"Stackup {stackup.code} (H={stackup.dielectric_h_mm}mm, Er={stackup.er}, {stackup.outer_copper_oz}oz): "
                        f"W={item.current_width_mil}mil"
                        + (f", S={item.spacing_mil}mil" if item.spacing_mil else "")
                        + f" => Z={item.measured_ohm}Ohm vs target {item.target_ohm}Ohm; target W={item.recommended_width_mil}mil ({item.recommended_width_mil*MIL_TO_MM:.3f}mm)"
                    ),
                    recommended_ops=["tune_impedance_width"],
                )
            )

    return ImpedanceReport(stackup_code=stackup.code, items=items, findings=findings)
