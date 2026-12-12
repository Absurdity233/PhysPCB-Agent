"""Cross-layer DC and hybrid FDM invariants on small synthetic boards."""

from dataclasses import replace

import pytest

from physpcb.copper import CopperModel
from physpcb.models import (
    FillRegionModel, LayerPhysModel, PadModel, PcbProjectModel, PourModel,
    PowerSpec, TrackModel, ViaModel,
)
from physpcb.physics.ir_drop import solve_ir_drop, via_resistance_ohm
from physpcb.physics.pour_fdm import solve_pour_fdm_2d, solve_pour_transient_thermal
from physpcb.physics.stackup import copper_depths


def _line(key, layer, first, last):
    return TrackModel(key, 1, "VCC", layer, *first, *last, 12.0)


def _islands():
    left = [(0, 0), (84, 0), (84, 100), (0, 100), (0, 0)]
    right = [(116, 0), (200, 0), (200, 100), (116, 100), (116, 0)]
    return PcbProjectModel(
        "", "",
        pours={"p": PourModel("p", "VCC", 1, "", filled_polygons=[left, right])},
        vias={"a": ViaModel("a", 1, "VCC", 70, 50, 6, 20),
              "b": ViaModel("b", 1, "VCC", 130, 50, 6, 20)},
    )


def _field(board):
    return solve_pour_fdm_2d(
        board, net_name="VCC", source_xy=(20, 50), loads=[{"xy": (180, 50), "current_a": 3}],
        copper=CopperModel(board),
    )


def test_split_reverse_and_angled_straps_keep_the_same_copper_path():
    board = _islands()
    power = PowerSpec(net_name="VCC", source_xy=(20, 50), loads=[{"xy": (180, 50), "current_a": 3}])
    board.tracks = {"continuous": _line("continuous", 2, (70, 50), (130, 50))}
    ir = solve_ir_drop(board, power)
    assert ir.connectivity_verified
    initial = _field(board)
    assert initial.verified and initial.max_drop_mv > 0
    board.tracks = {
        "b": _line("b", 2, (130, 50), (110, 50)),
        "a": _line("a", 2, (90, 50), (70, 50)),
        "c": _line("c", 2, (90, 50), (110, 50)),
    }
    split = _field(board)
    split_ir = solve_ir_drop(board, power)
    assert split_ir.connectivity_verified
    assert split_ir.max_drop_mv == ir.max_drop_mv
    assert split.verified
    assert split.max_drop_mv == initial.max_drop_mv
    assert split.peak_current_density_a_mm2 == initial.peak_current_density_a_mm2
    assert split.peak_temp_rise_c == initial.peak_temp_rise_c
    board.tracks = {
        "left": _line("left", 2, (70, 50), (100, 80)),
        "right": _line("right", 2, (130, 50), (100, 80)),
    }
    angled = _field(board)
    assert angled.verified and angled.max_drop_mv > initial.max_drop_mv
    transient = solve_pour_transient_thermal(
        board, net_name="VCC", endpoints=angled.endpoints, target_grid_cells=1600,
    )
    assert transient is not None
    assert transient.steady_state_dt_c == angled.peak_temp_rise_c
    board.tracks["right"] = replace(board.tracks["right"], end_x=118, end_y=62)
    gap = _field(board)
    assert not gap.verified and gap.max_drop_mv is None


def test_break_in_an_inner_landing_cannot_be_bypassed():
    board = _islands()
    board.tracks = {"inner": _line("inner", 15, (70, 50), (130, 50))}
    assert _field(board).verified
    board.vias["b"].raw["unusedInnerLayers"] = [15]
    assert not _field(board).verified


def test_static_fill_can_supply_a_real_landing_but_an_outline_cannot():
    board = _islands()
    right = board.pours["p"].filled_polygons.pop()
    board.fill_regions["right"] = FillRegionModel("right", "VCC", 1, [right])
    board.tracks = {"continuous": _line("continuous", 2, (70, 50), (130, 50))}
    assert _field(board).verified
    board.fill_regions["right"].connectivity_polygons = []
    assert not _field(board).verified


def test_fill_and_pour_require_positive_contact_area():
    board = _islands()
    board.vias.clear()
    board.pours["p"].filled_polygons.pop()
    board.fill_regions["r"] = FillRegionModel(
        "r", "VCC", 1, [[(84, 0), (200, 0), (200, 100), (84, 100), (84, 0)]],
    )
    assert not _field(board).verified
    board.fill_regions["r"].polygons = [[(83, 0), (200, 0), (200, 100), (83, 100), (83, 0)]]
    assert _field(board).verified


def _stackup():
    # Distances between midplanes are 0.10, 1.30 and 0.15 mm.
    entries = [
        (1, "TOP", 0.035), (361, "SUBSTRATE", 0.065), (15, "SIGNAL", 0.035),
        (362, "SUBSTRATE", 1.265), (16, "SIGNAL", 0.035), (363, "SUBSTRATE", 0.115),
        (2, "BOTTOM", 0.035),
    ]
    return {lid: LayerPhysModel(lid, str(lid), kind, t, i) for i, (lid, kind, t) in enumerate(entries)}


def test_barrel_resistance_tracks_the_physical_midplanes():
    board = PcbProjectModel("", "", layers=_stackup())
    depths = copper_depths(board, CopperModel(board).layers)
    assert not depths.estimated
    assert depths.span_mm(1, 15) == pytest.approx(0.10)
    assert depths.span_mm(2, 16) == pytest.approx(0.15)
    assert depths.span_mm(1, 2) == pytest.approx(1.55)
    parts = sum(via_resistance_ohm(12, depths.span_mm(a, b)) for a, b in [(1, 15), (15, 16), (16, 2)])
    assert parts == pytest.approx(via_resistance_ohm(12, 1.55))


@pytest.mark.parametrize("plated_pad", [False, True])
def test_no_load_inner_taps_do_not_increase_barrel_resistance(plated_pad):
    board = PcbProjectModel("", "", tracks={
        "top": _line("top", 1, (0, 0), (100, 0)),
        "bottom": _line("bottom", 2, (100, 0), (200, 0)),
    })
    if plated_pad:
        board.free_pads.append(PadModel("plated", None, "P1", "1", "VCC", 12, 100, 0, 24, 24, hole_diameter=12))
    else:
        board.vias["barrel"] = ViaModel("barrel", 1, "VCC", 100, 0, 12, 24)
    power = PowerSpec(net_name="VCC", source_xy=(0, 0), loads=[{"xy": (200, 0), "current_a": 1}])
    before = solve_ir_drop(board, power)
    board.tracks["tap"] = _line("tap", 15, (100, 0), (100, 100))
    board.tracks["tap2"] = _line("tap2", 16, (100, 0), (150, -50))
    after = solve_ir_drop(board, power)
    assert before.connectivity_verified and after.connectivity_verified
    assert after.constants["layer_depths_estimated"]
    assert before.max_drop_mv == after.max_drop_mv
    original = [br.resistance_ohm for br in before.branch_metrics if br.kind == "VIA"]
    divided = [br.resistance_ohm for br in after.branch_metrics if br.kind == "VIA"]
    assert len(original) == 1 and len(divided) == 3
    assert sum(original) == pytest.approx(sum(divided), abs=2e-6)
