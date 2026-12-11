"""Engine 2D: Odd/Even-Mode Coupled Crosstalk (NEXT/FEXT) & High-Frequency Skin/Dielectric Loss Solver.

Inspired by openEMS / Wadell / IPC-2141 transmission-line theory:
1. Automatically discovers same-layer foreign-net parallel track pairs via STRtree
   and computes exact parallel overlap length L_coupled and edge-to-edge gap S.
2. Evaluates odd/even-mode impedances (Z_odd, Z_even) on JLCPCB stackups and exact
   saturated + length-scaled Near-End Crosstalk (NEXT) and Far-End Crosstalk (FEXT).
3. Computes high-frequency copper skin depth delta(f) and conductor + FR-4 dielectric
   insertion loss [dB/inch] for high-speed channels.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from shapely.geometry import LineString, box
from shapely.strtree import STRtree

from physpcb.models import MIL_TO_MM, PcbProjectModel, PhysicsFinding, TrackModel
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    JlcStackupSpec,
    _diff_pair_base,
    diff_microstrip_zdiff_ohm,
    diff_stripline_zdiff_ohm,
    microstrip_z0_ohm,
    stripline_z0_ohm,
)
from physpcb.physics.ir_drop import RHO_CU_20C

MU0 = 4.0 * math.pi * 1e-7
C0_M_S = 2.99792458e8
MIL_TO_M = 2.54e-5


def skin_depth_um(freq_hz: float, rho_ohm_m: float = RHO_CU_20C) -> float:
    """Electromagnetic copper skin depth delta(f) [micrometers] = sqrt(rho / (pi * f * mu0))."""
    f = max(freq_hz, 1.0)
    delta_m = math.sqrt(rho_ohm_m / (math.pi * f * MU0))
    return round(delta_m * 1e6, 3)


def insertion_loss_db_per_inch(
    freq_ghz: float,
    w_mil: float,
    stackup: JlcStackupSpec,
    *,
    tan_d: float = 0.020,
    z0_ohm: float = 50.0,
) -> Tuple[float, float, float]:
    """Compute conductor skin-effect loss, dielectric loss, and total loss [dB/inch]."""
    f_hz = max(freq_ghz, 1e-4) * 1e9
    delta_m = skin_depth_um(f_hz) * 1e-6
    r_s = RHO_CU_20C / max(delta_m, 1e-9)  # surface resistance Ohm/sq
    w_m = max(w_mil, 2.0) * MIL_TO_M
    # Conductor attenuation alpha_c [Np/m] -> dB/inch (factor 2 accounts for signal + ground return)
    alpha_c_np_m = (1.4 * r_s) / (max(z0_ohm, 10.0) * w_m)
    alpha_c_db_in = alpha_c_np_m * 8.6858896 * 0.0254
    # Dielectric attenuation alpha_d [dB/inch]
    er_eff = 0.5 * (stackup.er + 1.0) + 0.5 * (stackup.er - 1.0) / math.sqrt(1.0 + 12.0 * stackup.h_mil / max(w_mil, 1.0))
    alpha_d_db_in = 2.31 * freq_ghz * tan_d * math.sqrt(er_eff)
    return round(alpha_c_db_in, 4), round(alpha_d_db_in, 4), round(alpha_c_db_in + alpha_d_db_in, 4)


def odd_even_mode_impedances(
    w_mil: float,
    s_mil: float,
    stackup: JlcStackupSpec,
    *,
    stripline: bool = False,
) -> Tuple[float, float]:
    """Compute coupled-line odd-mode Z_odd and even-mode Z_even [Ohm]."""
    if stripline:
        z0 = stripline_z0_ohm(w_mil, stackup.b_mil, stackup.er, stackup.t_inner_mil)
        z_diff = diff_stripline_zdiff_ohm(w_mil, s_mil, stackup.b_mil, stackup.er, stackup.t_inner_mil)
    else:
        z0 = microstrip_z0_ohm(w_mil, stackup.h_mil, stackup.er, stackup.t_mil)
        z_diff = diff_microstrip_zdiff_ohm(w_mil, s_mil, stackup.h_mil, stackup.er, stackup.t_mil)
    z_odd = max(5.0, z_diff / 2.0)
    # Exact reciprocity Z0^2 = Z_even * Z_odd
    z_even = max(z_odd + 0.05, (z0 * z0) / z_odd)
    return round(z_odd, 2), round(z_even, 2)


def compute_crosstalk_pair(
    w_mil: float,
    s_mil: float,
    coupled_len_mil: float,
    stackup: JlcStackupSpec,
    *,
    rise_time_ns: float = 0.5,
    stripline: bool = False,
) -> Tuple[float, float, float, float]:
    """Return (next_ratio, next_db, fext_ratio, fext_db) for a parallel coupled pair."""
    z_odd, z_even = odd_even_mode_impedances(w_mil, s_mil, stackup, stripline=stripline)
    kb_sat = max(0.0, (z_even - z_odd) / max(z_even + z_odd, 1e-6))

    # Propagation delay t_pd [ns/mil]
    er_eff = stackup.er if stripline else (0.5 * (stackup.er + 1.0) + 0.5 * (stackup.er - 1.0) / math.sqrt(1.0 + 12.0 * stackup.h_mil / max(w_mil, 1.0)))
    t_pd_ns_per_mil = (math.sqrt(er_eff) / C0_M_S) * MIL_TO_M * 1e9
    sat_len_mil = max(1.0, rise_time_ns / (2.0 * t_pd_ns_per_mil))
    next_ratio = min(0.95, kb_sat * min(1.0, coupled_len_mil / sat_len_mil))
    next_db = round(20.0 * math.log10(max(next_ratio, 1e-5)), 2)

    # Homogeneous stripline has ~0 FEXT; inhomogeneous microstrip has velocity-mismatch FEXT
    if stripline:
        fext_ratio = 0.001 * kb_sat
    else:
        len_factor = (coupled_len_mil * t_pd_ns_per_mil) / max(rise_time_ns, 0.05)
        fext_ratio = min(0.9, 0.35 * kb_sat * len_factor)
    fext_db = round(20.0 * math.log10(max(fext_ratio, 1e-5)), 2)
    return round(next_ratio, 4), next_db, round(fext_ratio, 4), fext_db


def _parallel_overlap_mil(ta: TrackModel, tb: TrackModel) -> Tuple[float, float]:
    """If two tracks are nearly parallel (< 10 deg), return (overlap_length_mil, edge_gap_mil)."""
    la, lb = ta.length_mil, tb.length_mil
    if la < 5.0 or lb < 5.0:
        return 0.0, 999.0
    ux, uy = (ta.end_x - ta.start_x) / la, (ta.end_y - ta.start_y) / la
    vx, vy = (tb.end_x - tb.start_x) / lb, (tb.end_y - tb.start_y) / lb
    dot = abs(ux * vx + uy * vy)
    if dot < 0.985:  # > ~10 deg angle -> not parallel coupled
        return 0.0, 999.0
    # Project tb endpoints onto ta's longitudinal axis
    p1 = (tb.start_x - ta.start_x) * ux + (tb.start_y - ta.start_y) * uy
    p2 = (tb.end_x - ta.start_x) * ux + (tb.end_y - ta.start_y) * uy
    lo, hi = min(p1, p2), max(p1, p2)
    overlap = max(0.0, min(la, hi) - max(0.0, lo))
    if overlap < 10.0:
        return 0.0, 999.0
    # Perpendicular centerline separation
    mx, my = (tb.start_x + tb.end_x) / 2.0 - ta.start_x, (tb.start_y + tb.end_y) / 2.0 - ta.start_y
    center_sep = abs(-uy * mx + ux * my)
    edge_gap = max(0.0, center_sep - (ta.width + tb.width) / 2.0)
    return round(overlap, 2), round(edge_gap, 2)


@dataclass
class CrosstalkPairMetric:
    track_a: str
    track_b: str
    net_a: str
    net_b: str
    layer_id: int
    coupled_len_mil: float
    edge_gap_mil: float
    next_pct: float
    next_db: float
    fext_pct: float
    fext_db: float
    recommended_gap_mil: float


@dataclass
class CrosstalkSiReport:
    stackup_code: str
    pairs_checked: int
    worst_next_db: float
    worst_next_pct: float
    skin_depth_100mhz_um: float
    loss_1ghz_db_per_inch: float
    pairs: List[CrosstalkPairMetric] = field(default_factory=list)
    findings: List[PhysicsFinding] = field(default_factory=list)


def analyze_crosstalk_si(
    project: PcbProjectModel,
    *,
    stackup_code: str = "JLC04161H-7628",
    rise_time_ns: float = 0.5,
    max_next_db: float = -24.0,  # ~6.3% noise budget threshold
    min_coupled_len_mil: float = 60.0,
) -> CrosstalkSiReport:
    """Detect foreign-net parallel crosstalk aggressors/victims and evaluate high-frequency loss."""
    stackup = JLCPCB_STACKUPS.get(stackup_code, JLCPCB_STACKUPS["JLC04161H-7628"])
    search_margin = max(stackup.h_mil * 3.5, 30.0)
    tracks = [t for t in project.tracks.values() if t.length_mil >= min_coupled_len_mil and t.net_name]
    # Skip GND / pure DC bulk nets as crosstalk victims unless coupled to signals
    lines = [LineString([(t.start_x, t.start_y), (t.end_x, t.end_y)]) for t in tracks]
    tree = STRtree(lines) if lines else None

    pairs: List[CrosstalkPairMetric] = []
    findings: List[PhysicsFinding] = []
    seen = set()

    if tree is not None:
        for i, ta in enumerate(tracks):
            minx, miny, maxx, maxy = lines[i].bounds
            qbox = box(minx - search_margin, miny - search_margin, maxx + search_margin, maxy + search_margin)
            for j in tree.query(qbox):
                j = int(j)
                if j <= i:
                    continue
                tb = tracks[j]
                if ta.layer_id != tb.layer_id or ta.net_name == tb.net_name:
                    continue
                # Ignore intentional differential pair mates (USB_DP/USB_DM, DP1/DM1, etc.)
                if _diff_pair_base(ta.net_name) == _diff_pair_base(tb.net_name):
                    continue
                # Ignore GND return guard traces
                if ta.net_name.upper() in ("GND", "AGND", "DGND", "PGND") or tb.net_name.upper() in ("GND", "AGND", "DGND", "PGND"):
                    continue
                overlap_mil, edge_gap = _parallel_overlap_mil(ta, tb)
                if overlap_mil < min_coupled_len_mil or edge_gap > search_margin:
                    continue
                pkey = tuple(sorted((ta.line_id, tb.line_id)))
                if pkey in seen:
                    continue
                seen.add(pkey)

                is_strip = ta.layer_id >= 15 and stackup.layers >= 4
                avg_w = 0.5 * (ta.width + tb.width)
                next_r, next_db, fext_r, fext_db = compute_crosstalk_pair(
                    avg_w, max(edge_gap, 2.0), overlap_mil, stackup, rise_time_ns=rise_time_ns, stripline=is_strip
                )
                rec_gap = round(max(stackup.h_mil * 3.0, 18.0), 1)
                pm = CrosstalkPairMetric(
                    track_a=ta.line_id,
                    track_b=tb.line_id,
                    net_a=ta.net_name,
                    net_b=tb.net_name,
                    layer_id=ta.layer_id,
                    coupled_len_mil=overlap_mil,
                    edge_gap_mil=edge_gap,
                    next_pct=round(next_r * 100.0, 2),
                    next_db=next_db,
                    fext_pct=round(fext_r * 100.0, 2),
                    fext_db=fext_db,
                    recommended_gap_mil=rec_gap,
                )
                pairs.append(pm)
                if next_db > max_next_db:
                    findings.append(
                        PhysicsFinding(
                            finding_id=f"XTALK_{ta.line_id[:6]}_{tb.line_id[:6]}",
                            engine="CROSSTALK_SI",
                            severity="HIGH" if next_db > -18.0 else "MEDIUM",
                            code="CROSSTALK_EXCEEDED",
                            title=(
                                f"平行串扰超标：{ta.net_name} ↔ {tb.net_name}（平行 {overlap_mil:.0f}mil，间距 {edge_gap:.1f}mil，"
                                f"NEXT={next_db:.1f}dB / {next_r*100:.1f}%）"
                            ),
                            net_name=f"{ta.net_name}/{tb.net_name}",
                            target_ids=[ta.line_id, tb.line_id],
                            location_mil=((ta.start_x + ta.end_x) / 2.0, (ta.start_y + ta.end_y) / 2.0),
                            measured_value=next_db,
                            limit_value=max_next_db,
                            unit="dB",
                            evidence=(
                                f"Odd/Even-mode SI ({stackup.code}, tr={rise_time_ns}ns): "
                                f"L_coupled={overlap_mil:.1f}mil, S={edge_gap:.1f}mil => "
                                f"NEXT={next_db:.1f}dB ({next_r*100:.1f}%), FEXT={fext_db:.1f}dB; recommend S >= {rec_gap}mil (3H)"
                            ),
                            recommended_ops=["push_shove_corridor", "local_astar_reroute"],
                        )
                    )

    pairs.sort(key=lambda x: x.next_db, reverse=True)
    worst_db = pairs[0].next_db if pairs else -99.0
    worst_pct = pairs[0].next_pct if pairs else 0.0
    _, _, loss_1g = insertion_loss_db_per_inch(1.0, 8.0, stackup)
    return CrosstalkSiReport(
        stackup_code=stackup.code,
        pairs_checked=len(pairs),
        worst_next_db=worst_db,
        worst_next_pct=worst_pct,
        skin_depth_100mhz_um=skin_depth_um(1e8),
        loss_1ghz_db_per_inch=loss_1g,
        pairs=pairs,
        findings=findings,
    )
