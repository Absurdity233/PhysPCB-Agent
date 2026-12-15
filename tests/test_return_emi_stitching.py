"""Comprehensive tests for fine-grained signal return-path physics, CISPR 32 EMI spectrum,
and copper-verified delta-L-minimizing return stitching via placement."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import Point

from physpcb.agent.delivery_policy import ALL_RETURN_CHECK_CODES, CRITICAL_RETURN_CODES
from physpcb.agent.optimization_report import render_optimization
from physpcb.agent.optimizer import optimize_project
from physpcb.copper import CopperModel
from physpcb.models import (
    ComponentModel,
    ConstraintLock,
    FillRegionModel,
    LAYER_BOTTOM,
    LAYER_TOP,
    LayerPhysModel,
    MIL_TO_MM,
    PadModel,
    PcbProjectModel,
    PourModel,
    PowerSpec,
    TrackModel,
    ViaModel,
)
from physpcb.operators import _dominant_via_size, op_add_return_stitching_via, op_fix_silkscreen_and_dfm
from physpcb.physics.corners import SearchOptions
from physpcb.physics.emi_spectrum import (
    MU0,
    EmiWaveform,
    cispr32_class_b_3m_limit_dbuvm,
    compute_emi_spectrum,
    render_cispr32_spectrum_svg,
    trapezoid_harmonic_a,
    twin_via_inductance_nh,
)
from physpcb.physics.loop_return import (
    analyze_loop_and_return,
    classify_signal_net,
)
from physpcb.project_config import ProjectConfig
from physpcb.tx_engine import (
    HardwareTransactionManager,
    make_line_payload,
    make_via_payload,
)

ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_EXAMPLE = ROOT / "tests" / "fixtures" / "official_example"


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def _track(line_id: str, net_name: str, layer_id: int, x0: float, y0: float, x1: float, y1: float, width: float = 8.0) -> TrackModel:
    return TrackModel(
        line_id=line_id, ticket=1, net_name=net_name, layer_id=layer_id,
        start_x=x0, start_y=y0, end_x=x1, end_y=y1, width=width,
    )


def _via(via_id: str, net_name: str, x: float, y: float, hole: float = 12.0, diam: float = 24.0) -> ViaModel:
    return ViaModel(
        via_id=via_id, ticket=1, net_name=net_name, x=x, y=y, hole_diameter=hole, via_diameter=diam,
    )


def _cap(comp_id: str, designator: str, x: float, y: float, net_a: str, net_b: str) -> ComponentModel:
    return ComponentModel(
        comp_id=comp_id, designator=designator, value="100nF",
        device_name="CAP", device_uuid="d", footprint_uuid="f", footprint_name="0402",
        lcsc_part="", jlc_part_class="", x=x, y=y, angle=0.0, layer_id=LAYER_TOP,
        pads=[
            PadModel(f"{comp_id}_p1", comp_id, designator, "1", net_a, LAYER_TOP, x - 10.0, y, 16.0, 16.0),
            PadModel(f"{comp_id}_p2", comp_id, designator, "2", net_b, LAYER_TOP, x + 10.0, y, 16.0, 16.0),
        ],
    )


def _make_4l_board(
    *,
    board_thickness_mm: float = 1.6,
    l15_polys: list[list[tuple[float, float]]] | None = None,
    l16_polys: list[list[tuple[float, float]]] | None = None,
    l16_net: str = "GND",
) -> PcbProjectModel:
    """Build a deterministic 4-layer stackup (L1 Top, L15 Inner1, L16 Inner2, L2 Bottom)."""
    outline = _rect(0.0, 0.0, 2000.0, 1200.0)
    layers = {
        LAYER_TOP: LayerPhysModel(LAYER_TOP, "TopLayer", "SIGNAL", 0.035, 1),
        101: LayerPhysModel(101, "PP1", "DIELECTRIC", 0.21, 2),
        15: LayerPhysModel(15, "Inner1", "PLANE", 0.0175, 3),
        102: LayerPhysModel(102, "CORE", "DIELECTRIC", 1.07, 4),
        16: LayerPhysModel(16, "Inner2", "PLANE", 0.0175, 5),
        103: LayerPhysModel(103, "PP2", "DIELECTRIC", 0.21, 6),
        LAYER_BOTTOM: LayerPhysModel(LAYER_BOTTOM, "BottomLayer", "SIGNAL", 0.035, 7),
    }
    pours: dict[str, PourModel] = {}
    if l15_polys is not None:
        pours["p_l15"] = PourModel(
            pour_id="p_l15", net_name="GND", layer_id=15, name="GND_L15",
            filled_polygons=l15_polys, connectivity_polygons=l15_polys,
        )
    if l16_polys is not None:
        pours["p_l16"] = PourModel(
            pour_id="p_l16", net_name=l16_net, layer_id=16, name=f"{l16_net}_L16",
            filled_polygons=l16_polys, connectivity_polygons=l16_polys,
        )
    return PcbProjectModel(
        project_dir=".", epcb2_path="test.epcb2",
        board_thickness_mm=board_thickness_mm,
        board_outline=outline,
        layers=layers,
        pours=pours,
    )


# ---------------------------------------------------------------------------
# 1. Fine-grained signal classification & false-positive suppression
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("net,expected", [
    ("USB_EN", "slow"),
    ("USB_CC1", "slow"),
    ("USB_CC2", "slow"),
    ("RF_ENA", "slow"),
    ("RF_ENB", "slow"),
    ("UART_TX", "slow"),
    ("UART_RX", "slow"),
    ("I2C_SDA", "slow"),
    ("I2C_SCL", "slow"),
    ("PWM", "slow"),
    ("PWM1", "slow"),
    ("LED", "slow"),
    ("LED_GREEN", "slow"),
    ("RST", "slow"),
    ("NRST", "slow"),
    ("GPIO1", "slow"),
    ("TX", "slow"),
    ("RX", "slow"),
    ("CLK", "fast"),
    ("USB_CLK", "fast"),
    ("CLK_HS", "fast"),
    ("USB_DP", "fast"),
    ("USB_DM", "fast"),
    ("ETH_TXD0", "fast"),
    ("RMII_RXD0", "fast"),
    ("MIPI_CSI_D0", "fast"),
    ("DDR_DQ0", "fast"),
    ("SPI_MOSI", "fast"),
    ("MOSI", "fast"),
    ("MISO", "fast"),
    ("XTAL_IN", "fast"),
    ("CAN_TX", "fast"),
    ("PCIE_TXP", "fast"),
    ("SDIO_D0", "fast"),
    ("QSPI_IO0", "fast"),
    ("VCC", "power"),
    ("3V3", "power"),
    ("+3.3V", "power"),
    ("5V", "power"),
    ("VBUS", "power"),
    ("VM", "power"),
    ("ETH_3V3", "power"),
    ("GND", "power"),
    ("AGND", "power"),
    ("PGND", "power"),
    ("NET_42", "other"),
    ("LAIN1", "other"),
    ("", "other"),
])
def test_classify_signal_net_precision(net: str, expected: str):
    assert classify_signal_net(net) == expected


def test_slow_nets_and_short_stubs_do_not_trigger_split_crossing():
    # L2 GND plane has a 160 mil split slot at x=500..660
    board = PcbProjectModel(
        project_dir=".", epcb2_path="split.epcb2",
        board_outline=_rect(0, 0, 1400, 800),
        pours={
            "g_l2": PourModel(
                pour_id="g_l2", net_name="GND", layer_id=LAYER_BOTTOM, name="GND_L2",
                filled_polygons=[_rect(50, 50, 500, 750), _rect(660, 50, 1350, 750)],
                connectivity_polygons=[_rect(50, 50, 500, 750), _rect(660, 50, 1350, 750)],
            ),
        },
        tracks={
            "t_slow_en": _track("t_slow_en", "USB_EN", LAYER_TOP, 300, 200, 900, 200, 8.0),
            "t_slow_i2c": _track("t_slow_i2c", "I2C_SDA", LAYER_TOP, 300, 300, 900, 300, 8.0),
            "t_slow_uart": _track("t_slow_uart", "UART_TX", LAYER_TOP, 300, 400, 900, 400, 8.0),
            "t_slow_pwm": _track("t_slow_pwm", "PWM1", LAYER_TOP, 300, 500, 900, 500, 8.0),
            # Short pad-escape stub: 40 mil (~1.016 mm < 1.2 mm) inside the gap
            "t_short_clk": _track("t_short_clk", "CLK", LAYER_TOP, 560, 600, 600, 600, 8.0),
        },
    )
    lr = analyze_loop_and_return(board)
    assert lr.split_crossing_count == 0
    assert not any(f.code == "SPLIT_PLANE_CROSSING" for f in lr.findings)

    # Adding a real long fast track across the exact same slot MUST trigger SPLIT_PLANE_CROSSING
    board.tracks["t_fast_dp"] = _track("t_fast_dp", "USB_DP", LAYER_TOP, 300, 650, 900, 650, 8.0)
    lr2 = analyze_loop_and_return(board)
    assert lr2.split_crossing_count == 1
    assert any(f.code == "SPLIT_PLANE_CROSSING" and f.net_name == "USB_DP" for f in lr2.findings)


def test_sparse_intermediate_layer_skipped_for_solid_outer_reference_plane():
    # L15 has only a tiny 100x100 mil GND patch (< 1% of 2000x1200 board) far from the track;
    # L16 has a full solid GND plane covering the track completely.
    board = _make_4l_board(
        l15_polys=[_rect(50, 50, 150, 150)],
        l16_polys=[_rect(50, 50, 1950, 1150)],
    )
    # Connect L15 patch to L16 main plane so L15 is not a floating island
    board.vias["v_tie"] = _via("v_tie", "GND", 100.0, 100.0, 12.0, 24.0)
    # Fast CLK trace on L1 running in the middle over solid L16 GND
    board.tracks["t_clk"] = _track("t_clk", "CLK", LAYER_TOP, 400, 600, 1400, 600, 8.0)

    lr = analyze_loop_and_return(board)
    assert lr.split_crossing_count == 0
    assert not any(f.code == "SPLIT_PLANE_CROSSING" for f in lr.findings)


# ---------------------------------------------------------------------------
# 2. High-speed layer-transition missing return via & plane-edge 3H check
# ---------------------------------------------------------------------------

def test_layer_transition_no_return_via_analytical_delta_l_and_healing():
    # 4-layer board: L1->L2 fast signal via at (1000, 600); L15 and L16 are both solid GND planes
    board = _make_4l_board(
        l15_polys=[_rect(50, 50, 1950, 1150)],
        l16_polys=[_rect(50, 50, 1950, 1150)],
        l16_net="GND",
    )
    board.tracks["t_l1"] = _track("t_l1", "SPI_MOSI", LAYER_TOP, 500, 600, 1000, 600, 8.0)
    board.tracks["t_l2"] = _track("t_l2", "SPI_MOSI", LAYER_BOTTOM, 1000, 600, 1500, 600, 8.0)
    board.vias["v_sig"] = _via("v_sig", "SPI_MOSI", 1000.0, 600.0, 12.0, 24.0)
    # Only GND stitching via is 10.0 mm (~393.7 mil) away!
    dist_mil = 10.0 / MIL_TO_MM
    board.vias["v_gnd_far"] = _via("v_gnd_far", "GND", 1000.0 + dist_mil, 600.0, 12.0, 24.0)

    lr = analyze_loop_and_return(board, max_return_via_dist_mm=3.0)
    lt_findings = [f for f in lr.findings if f.code == "LAYER_TRANSITION_NO_RETURN_VIA"]
    assert len(lt_findings) == 1
    assert len(lr.layer_transitions) == 1
    lt = lr.layer_transitions[0]
    assert lt.return_kind == "stitching_via"
    assert lt.nearest_return_mm == pytest.approx(10.0, rel=1e-2)

    # Analytical verification: delta_L = (mu0 * t / pi) * acosh(s / (2*r))
    # L15 center z = 0.035 + 0.21 + 0.00875 = 0.25375; L16 center z = 0.035 + 0.21 + 0.0175 + 1.07 + 0.00875 = 1.34125 -> t = 1.0875 mm
    expected_t_mm = 1.0875
    expected_r_mm = 12.0 * 0.5 * MIL_TO_MM
    expected_dl = (MU0 * (expected_t_mm * 1e-3) / math.pi) * math.acosh(10.0 / (2.0 * expected_r_mm)) * 1e9
    assert lt.plane_sep_mm == pytest.approx(expected_t_mm, rel=1e-2)
    assert lt.delta_l_nh == pytest.approx(expected_dl, rel=1e-2)
    assert lr.emi_spectrum is not None
    assert "<svg" in lr.emi_spectrum_svg

    # Adding a nearby GND stitching via at 1.5 mm clears the violation
    near_mil = 1.5 / MIL_TO_MM
    board.vias["v_gnd_near"] = _via("v_gnd_near", "GND", 1000.0, 600.0 + near_mil, 12.0, 24.0)
    lr_healed = analyze_loop_and_return(board, max_return_via_dist_mm=3.0)
    assert not any(f.code == "LAYER_TRANSITION_NO_RETURN_VIA" for f in lr_healed.findings)
    assert lr_healed.worst_delta_l_nh == 0.0


def test_layer_transition_different_reference_nets_requires_nearby_decoupling_cap():
    # L15 = GND, L16 = 5V; fast signal via transitions L1 (ref L15 GND) -> L2 (ref L16 5V)
    board = _make_4l_board(
        l15_polys=[_rect(50, 50, 1950, 1150)],
        l16_polys=[_rect(50, 50, 1950, 1150)],
        l16_net="5V",
    )
    board.tracks["t_l1"] = _track("t_l1", "USB_DP", LAYER_TOP, 500, 600, 1000, 600, 8.0)
    board.tracks["t_l2"] = _track("t_l2", "USB_DP", LAYER_BOTTOM, 1000, 600, 1500, 600, 8.0)
    board.vias["v_usb"] = _via("v_usb", "USB_DP", 1000.0, 600.0, 10.0, 20.0)

    lr = analyze_loop_and_return(board, max_return_via_dist_mm=3.0)
    assert len(lr.layer_transitions) == 1
    assert lr.layer_transitions[0].return_kind == "decoupling_cap"
    assert lr.layer_transitions[0].nearest_return_mm is None

    # Place a 2-pin 5V/GND decoupling capacitor 1.5 mm (~59 mil) away -> clears the violation
    board.components["c_ret"] = _cap("c_ret", "C99", 1050.0, 600.0, "5V", "GND")
    lr2 = analyze_loop_and_return(board, max_return_via_dist_mm=3.0)
    assert not any(f.code == "LAYER_TRANSITION_NO_RETURN_VIA" for f in lr2.findings)


def test_plane_edge_proximity_3h_detection_and_clearance():
    # 4-layer board: H(L1->L15) = 0.0175 + 0.21 + 0.00875 = 0.23625 mm -> 3H ≈ 0.71 mm (~28 mil)
    board = _make_4l_board(l15_polys=[_rect(100, 100, 1900, 1100)])
    # Track 10 mil (~0.254 mm < 3H) inside the L15 bottom boundary y=100, spanning 500 mil (~12.7 mm)
    board.tracks["t_edge"] = _track("t_edge", "CLK", LAYER_TOP, 400, 110, 900, 110, 8.0)

    lr = analyze_loop_and_return(board)
    edge_findings = [f for f in lr.findings if f.code == "PLANE_EDGE_PROXIMITY"]
    assert len(edge_findings) == 1
    assert edge_findings[0].severity == "MEDIUM"
    assert edge_findings[0].measured_value < edge_findings[0].limit_value

    # Move track inward to y=200 (100 mil ≈ 2.54 mm >> 3H) -> clears finding
    board.tracks["t_edge"] = _track("t_edge", "CLK", LAYER_TOP, 400, 200, 900, 200, 8.0)
    lr_clear = analyze_loop_and_return(board)
    assert not any(f.code == "PLANE_EDGE_PROXIMITY" for f in lr_clear.findings)


def test_subgrid_narrow_slot_severs_return_and_generates_emi_spectrum():
    # 0.25 mm (~9.84 mil) narrow C-slot cut deeply into a large L2 GND plane (grid step >> 10 mil)
    # Build U-shaped GND plane with a 10 mil wide slot from y=100 up to y=950 at x=695..705
    u_poly = [
        (100, 100), (695, 100), (695, 950), (705, 950), (705, 100),
        (1300, 100), (1300, 1100), (100, 1100), (100, 100),
    ]
    board = PcbProjectModel(
        project_dir=".", epcb2_path="narrow_slot.epcb2",
        board_outline=_rect(0, 0, 1400, 1200),
        pours={
            "g_l2": PourModel(
                pour_id="g_l2", net_name="GND", layer_id=LAYER_BOTTOM, name="GND_L2",
                filled_polygons=[u_poly], connectivity_polygons=[u_poly],
            ),
        },
        # Track crosses over the narrow slot (uncovered gap is only 10 mil = 0.254 mm, so check
        # wider crossing or geodesic directly; here widen slot to 65 mil for full split finding
        # AND test _compute_geodesic_return_detour directly on the exact 0.25 mm slot!)
    )
    from physpcb.physics.loop_return import _compute_geodesic_return_detour
    from shapely.geometry import Polygon

    det = _compute_geodesic_return_detour(
        tr_id="t_narrow", net_name="CLK_HS", sig_layer=LAYER_TOP, ref_layer=LAYER_BOTTOM,
        start_xy=(500.0, 250.0), end_xy=(900.0, 250.0),
        ref_copper=Polygon(u_poly), grid_n=28,
    )
    assert det is not None and not det.disconnected_planes
    # Direct distance = 400 mil (~10.16 mm); detour around y=950 must exceed 35 mm (> 3.4x)
    assert det.detour_ratio is not None and det.detour_ratio >= 3.0
    assert det.extra_inductance_nh is not None and det.extra_inductance_nh >= 20.0

    emi = compute_emi_spectrum(det.extra_inductance_nh, 30.0, net_name="CLK_HS")
    assert emi.worst_harmonic is not None
    assert emi.worst_margin_db is not None and emi.worst_margin_db < 0.0
    assert not emi.compliant


# ---------------------------------------------------------------------------
# 3. CISPR 32 Class B 3 m EMI harmonic spectrum analytical invariants
# ---------------------------------------------------------------------------

def test_trapezoid_fourier_harmonics_and_cispr32_limits():
    ipk = 0.010  # 10 mA
    f0 = 50e6
    # Ideal square wave (tr=0, D=0.5): even harmonics == 0, 3rd harmonic == 2*Ipk/(3*pi)
    assert trapezoid_harmonic_a(2, f0, ipk, 0.0, duty=0.5) == 0.0
    assert trapezoid_harmonic_a(4, f0, ipk, 0.0, duty=0.5) == 0.0
    assert trapezoid_harmonic_a(6, f0, ipk, 0.0, duty=0.5) == 0.0
    assert trapezoid_harmonic_a(3, f0, ipk, 0.0, duty=0.5) == pytest.approx(2.0 * ipk / (3.0 * math.pi), rel=1e-9)
    assert trapezoid_harmonic_a(5, f0, ipk, 0.0, duty=0.5) == pytest.approx(2.0 * ipk / (5.0 * math.pi), rel=1e-9)

    # Finite rise time attenuates high harmonics monotonically relative to tr=0
    assert trapezoid_harmonic_a(9, f0, ipk, 1.0e-9, duty=0.5) < trapezoid_harmonic_a(9, f0, ipk, 0.0, duty=0.5)

    # CISPR 32 Class B 3 m stepped limit
    assert cispr32_class_b_3m_limit_dbuvm(29.9e6) is None
    assert cispr32_class_b_3m_limit_dbuvm(30.0e6) == 40.0
    assert cispr32_class_b_3m_limit_dbuvm(229.9e6) == 40.0
    assert cispr32_class_b_3m_limit_dbuvm(230.0e6) == 47.0
    assert cispr32_class_b_3m_limit_dbuvm(1000.0e6) == 47.0
    assert cispr32_class_b_3m_limit_dbuvm(1000.1e6) is None


def test_emi_max_compliant_current_recomputes_to_zero_db_margin_and_svg():
    wf = EmiWaveform(clock_mhz=50.0, rise_ns=1.0, current_ma=2.0, duty=0.5)
    before = compute_emi_spectrum(12.0, 25.0, waveform=wf, net_name="CLK_50M")
    assert before.worst_harmonic is not None
    assert before.worst_margin_db is not None and before.worst_margin_db < 0.0
    assert before.max_compliant_current_ma is not None and before.max_compliant_current_ma > 0.0

    # Scaling peak current to max_compliant_current_ma must land strictly on 0 dB margin (±0.05 dB)
    wf_max = EmiWaveform(clock_mhz=50.0, rise_ns=1.0, current_ma=before.max_compliant_current_ma, duty=0.5)
    at_limit = compute_emi_spectrum(12.0, 25.0, waveform=wf_max, net_name="CLK_50M")
    assert at_limit.worst_margin_db is not None
    assert abs(at_limit.worst_margin_db) <= 0.05

    after = compute_emi_spectrum(1.2, 4.0, waveform=wf, net_name="CLK_50M")
    assert after.worst_margin_db is not None and after.worst_margin_db > before.worst_margin_db

    svg_single = render_cispr32_spectrum_svg(before, standalone=False)
    svg_cmp = render_cispr32_spectrum_svg(before, after, standalone=False)
    for svg in (svg_single, svg_cmp):
        assert svg.startswith("<svg ") and svg.endswith("</svg>")
        assert "http" not in svg
        assert "CISPR 32 Class B" in svg
        assert "CLK_50M" in svg

    # Optimization HTML report escapes untrusted EMI text and remains free of external URLs/scripts
    html_out = render_optimization({
        "status": "IMPROVED",
        "selected": "c01",
        "emi_spectrum": {
            "before": dict(before.to_dict(), net_name='<script>alert(1)</script>'),
            "after": after.to_dict(),
        },
    })
    assert "CISPR 32 Class B (3m)" in html_out
    assert "&lt;script&gt;" in html_out
    assert "<script" not in html_out
    assert "http" not in html_out


# ---------------------------------------------------------------------------
# 4. Copper-verified delta-L-minimizing op_add_return_stitching_via & E2E
# ---------------------------------------------------------------------------

def _make_dual_plane_sandbox(dest: Path, *, cutout_around_via: bool = False, all_void: bool = False) -> HardwareTransactionManager:
    """Create a real .epcb2 sandbox based on official_example with clean L1 & L2 GND copper
    in the pad-free upper corridor (y=805..875), a high-speed L1->L2 transition via at
    (550, 845), and dominant 10/20 mil board vias."""
    tx = HardwareTransactionManager.create_sandbox(OFFICIAL_EXAMPLE, dest)
    deletes = [("LINE", tid, None) for tid in list(tx.project.tracks)]
    if deletes:
        tx.append_records(deletes)

    # Clean wide VBUS_PWR at y=905 (clear of top edge y=940 and GND corridor y<=875),
    # SPI_CLK transition via at (550, 845), and 5 dominant 10/20 mil GND vias far away at x=920..1040.
    recs = [
        ("LINE", "pwr_ok", make_line_payload(
            net_name="VBUS_PWR", layer_id=LAYER_TOP,
            start_x=150.0, start_y=905.0, end_x=1050.0, end_y=905.0, width=36.0,
        )),
        ("LINE", "clk_top", make_line_payload(
            net_name="SPI_CLK", layer_id=LAYER_TOP,
            start_x=250.0, start_y=845.0, end_x=550.0, end_y=845.0, width=8.0,
        )),
        ("LINE", "clk_bot", make_line_payload(
            net_name="SPI_CLK", layer_id=LAYER_BOTTOM,
            start_x=550.0, start_y=845.0, end_x=850.0, end_y=845.0, width=8.0,
        )),
        ("VIA", "v_sig_clk", make_via_payload(
            net_name="SPI_CLK", center_x=550.0, center_y=845.0, hole_diameter=10.0, via_diameter=20.0,
        )),
    ]
    for i in range(5):
        recs.append((
            "VIA", f"v_dom_{i}", make_via_payload(
                net_name="GND", center_x=920.0 + i * 30.0, center_y=845.0, hole_diameter=10.0, via_diameter=20.0,
            ),
        ))
    tx.append_records(recs)
    op_fix_silkscreen_and_dfm(tx, min_edge_clearance_mil=12.0)

    # Stamp clean POURED copper in the pad-free upper corridor (y=805..875, x=150..1060).
    # POURED path coordinates are in 10-mil units (top-left x, y, width, height -> [x, x+w] x [y-h, y]).
    pour_ids = sorted(tx.project.pours)
    l1_pour = next(pid for pid in pour_ids if tx.project.pours[pid].layer_id == LAYER_TOP)
    l2_pour = next(pid for pid in pour_ids if tx.project.pours[pid].layer_id == LAYER_BOTTOM)

    if all_void:
        l1_fill = [{"id": "l1_far", "fill": True, "path": [["R", 90, 87.5, 16, 7.0]]}]
        l2_fill = [{"id": "l2_far", "fill": True, "path": [["R", 90, 87.5, 16, 7.0]]}]
    elif cutout_around_via:
        # Verified dual-layer copper on LEFT side only (x=150..520, y=805..875), right side x=520..900 is void
        l1_fill = [
            {"id": "l1_left", "fill": True, "path": [["R", 15, 87.5, 37, 7.0]]},
            {"id": "l1_far", "fill": True, "path": [["R", 90, 87.5, 16, 7.0]]},
        ]
        l2_fill = [
            {"id": "l2_left", "fill": True, "path": [["R", 15, 87.5, 37, 7.0]]},
            {"id": "l2_far", "fill": True, "path": [["R", 90, 87.5, 16, 7.0]]},
        ]
    else:
        # Zero-DFM, zero-split dual-plane reference layout:
        # - L1 GND covers x=575..1060, y=805..875 (cleanly covers clk_bot x=550..850; clear of clk_top & v_sig_clk)
        # - L2 GND covers x=150..525 (clk_top), bottom bar y=805..828, top bar y=862..875, right tie x=875..1060
        l1_fill = [
            {"id": "l1_right", "fill": True, "path": [["R", 57.5, 87.5, 48.5, 7.0]]},
        ]
        l2_fill = [
            {"id": "l2_left", "fill": True, "path": [["R", 15, 87.5, 37.5, 7.0]]},
            {"id": "l2_top", "fill": True, "path": [["R", 15, 87.5, 91, 1.3]]},
            {"id": "l2_bot", "fill": True, "path": [["R", 15, 82.8, 91, 2.3]]},
            {"id": "l2_right", "fill": True, "path": [["R", 87.5, 87.5, 18.5, 7.0]]},
        ]

    tx.append_records([
        ("POURED", json.dumps(["POURED", l1_pour], separators=(",", ":")), {"pourFill": l1_fill}),
        ("POURED", json.dumps(["POURED", l2_pour], separators=(",", ":")), {"pourFill": l2_fill}),
    ])
    tx.refresh(force=True)
    return tx


def test_stitching_via_operator_matches_dominant_size_avoids_voids_and_reduces_delta_l(tmp_path: Path):
    tx = _make_dual_plane_sandbox(tmp_path / "cutout_board", cutout_around_via=True)
    assert _dominant_via_size(tx.project) == (10.0, 20.0)

    out = op_add_return_stitching_via(
        tx, location_mil=(550.0, 845.0), gnd_net="GND", count=2, target_layers=[LAYER_TOP, LAYER_BOTTOM],
    )
    assert out.ok and out.records_appended >= 1
    assert out.details["copper_verified"] is True
    assert out.details["hole_mil"] == 10.0
    assert out.details["via_diam_mil"] == 20.0
    assert out.details["delta_l_after_nh"] < out.details["delta_l_before_nh"]

    # Every placed via MUST sit strictly inside verified copper on BOTH target layers (never inside void x>520!)
    tx.refresh(force=True)
    copper = CopperModel(tx.project)
    from shapely.ops import unary_union
    cu_top = unary_union([it.shape for it in copper.items if it.kind in ("POUR", "FILL") and it.net_name == "GND" and it.layer_id == LAYER_TOP])
    cu_bot = unary_union([it.shape for it in copper.items if it.kind in ("POUR", "FILL") and it.net_name == "GND" and it.layer_id == LAYER_BOTTOM])
    for vx, vy in out.details["placed_vias"]:
        pt = Point(vx, vy)
        assert cu_top.covers(pt), f"Via {(vx, vy)} landed outside L1 verified GND copper!"
        assert cu_bot.covers(pt), f"Via {(vx, vy)} landed outside L2 verified GND copper!"
        assert vx <= 520.0, f"Via {(vx, vy)} landed inside the cutout void!"


def test_stitching_via_operator_refuses_blind_placement_in_all_void_zone(tmp_path: Path):
    tx = _make_dual_plane_sandbox(tmp_path / "all_void_board", all_void=True)
    out = op_add_return_stitching_via(
        tx, location_mil=(550.0, 845.0), gnd_net="GND", count=2, target_layers=[LAYER_TOP, LAYER_BOTTOM],
    )
    assert not out.ok
    assert out.records_appended == 0


def test_optimizer_heals_layer_transition_return_via_end_to_end(tmp_path: Path):
    assert "LAYER_TRANSITION_NO_RETURN_VIA" in CRITICAL_RETURN_CODES
    assert "PLANE_EDGE_PROXIMITY" in ALL_RETURN_CHECK_CODES

    src = tmp_path / "src_lt"
    tx = _make_dual_plane_sandbox(src, cutout_around_via=False)
    pcb_uuid = tx.project.pcb_doc_uuid

    # Verify baseline indeed has LAYER_TRANSITION_NO_RETURN_VIA and non-zero delta_L
    base_lr = analyze_loop_and_return(tx.project)
    assert any(f.code == "LAYER_TRANSITION_NO_RETURN_VIA" and f.net_name == "SPI_CLK" for f in base_lr.findings)
    assert base_lr.worst_delta_l_nh > 0.0
    assert base_lr.emi_spectrum is not None

    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 905.0),
        source_layer_id=LAYER_TOP,
        loads=[{"xy": [1050.0, 905.0], "layer_id": LAYER_TOP, "current_a": 0.5}],
        max_drop_mv=80.0,
        max_temp_rise_c=30.0,
        nominal_voltage_v=5.0,
    )
    cfg = ProjectConfig(
        path=src / "physpcb.json",
        pcb_uuid=pcb_uuid,
        power_spec=spec,
        lock=ConstraintLock(),
        optimization=SearchOptions(workers=1, max_candidates=3, max_rounds=1, official_verify_budget=1),
    )

    out_dir = tmp_path / "opt_lt"
    res = optimize_project(src, out_dir, cfg, verify_cli=False)
    assert res["status"] == "IMPROVED"
    assert res["delivery"]["offline_passed"] is True
    assert res["delivery"]["checks"]["return_path"] is True
    assert all(c["return_path_violations"] == 0 for c in res["verified_corners"])
    # EMI spectrum recorded for original violation and cleared after stitching via placement
    assert res["emi_spectrum"]["before"] is not None
    assert res["emi_spectrum"]["before"]["delta_l_nh"] > 0.0
    assert res["emi_spectrum"]["after"] is None

    html_report = (out_dir / "optimization.html").read_text(encoding="utf-8")
    assert "CISPR 32 Class B (3m)" in html_report
    assert "http" not in html_report
    assert "<script" not in html_report
