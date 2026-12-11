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


# Published JLCPCB standard impedance stackups
JLCPCB_STACKUPS: Dict[str, JlcStackupSpec] = {
    "JLC04161H-7628": JlcStackupSpec("JLC04161H-7628", 4, 0.2104, 4.60, 1.0, "4-layer 1.6mm standard 7628 prepreg", stripline_b_mm=0.60, inner_copper_oz=0.5),
    "JLC04161H-3313": JlcStackupSpec("JLC04161H-3313", 4, 0.0994, 4.05, 1.0, "4-layer 1.6mm impedance 3313 prepreg", stripline_b_mm=0.45, inner_copper_oz=0.5),
    "JLC04161H-2313": JlcStackupSpec("JLC04161H-2313", 4, 0.1000, 4.05, 1.0, "4-layer 1.6mm impedance 2313 prepreg", stripline_b_mm=0.45, inner_copper_oz=0.5),
    "JLC06161H-3313": JlcStackupSpec("JLC06161H-3313", 6, 0.0994, 4.05, 1.0, "6-layer 1.6mm impedance 3313 prepreg", stripline_b_mm=0.42, inner_copper_oz=0.5),
    "JLC02161H-2L": JlcStackupSpec("JLC02161H-2L", 2, 1.5100, 4.50, 1.0, "2-layer 1.6mm FR-4 core", stripline_b_mm=1.51, inner_copper_oz=1.0),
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


def microstrip_z0_ohm(w_mil: float, h_mil: float, er: float, t_mil: float = 1.378) -> float:
    """Hammerstad-Jensen microstrip characteristic impedance Z0 [Ohm] with finite copper thickness."""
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
    """Binary search trace width (mil) matching target single-ended or differential impedance.

    Supports both outer-layer microstrip and inner-layer stripline topologies.
    """
    hi = min(w_max, fixed_pitch_mil - min_gap_mil) if (mode == "DIFF" and fixed_pitch_mil is not None) else w_max
    lo = min(w_min, hi)
    is_strip = topology.upper() == "STRIPLINE"
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if mode == "DIFF":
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
