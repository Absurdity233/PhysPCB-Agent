"""Physical contacts in the mixed trace, sheet and plated-barrel network."""

import math
from pathlib import Path
import runpy

import pytest

from physpcb.models import PadModel, PourModel, TrackModel
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.multiphysics import solve_multiphysics

_coupons = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "validate_multiphysics.py"))
_barrel_coupon = _coupons["_barrel_coupon"]
_sheet_coupon = _coupons["_sheet_coupon"]


def test_same_unqualified_via_cannot_choose_a_different_layer_for_load():
    board, spec = _barrel_coupon()
    spec.source_layer_id = None
    spec.loads[0].pop("layer_id")
    result = solve_multiphysics(board, spec, isothermal_c=20)
    assert not result.verified
    assert result.max_drop_mv is None
    assert result.diagnostics["code"] in {
        "POWER_LOAD_AT_SOURCE", "POWER_LOAD_CONFIRMATION_REQUIRED", "POWER_SOURCE_CONFIRMATION_REQUIRED",
    }


def _overlap_drop(xs, *, external_source=False):
    board, spec = _sheet_coupon(128)
    if external_source:
        board.free_pads = [pad for pad in board.free_pads if pad.pad_id != "source"]
        spec.source_pad_id = None
        spec.source_xy = (xs[0], 0)
    for i, (x1, x2) in enumerate(zip(xs, xs[1:])):
        board.tracks[str(i)] = TrackModel(str(i), i, "PWR", 1, x1, 0, x2, 0, 16)
    result = solve_multiphysics(board, spec, isothermal_c=20, step_mil=8)
    assert result.verified, result.diagnostics
    return result.max_drop_mv


def test_embedded_tracks_do_not_duplicate_sheet_conductance():
    reference = _overlap_drop([])
    assert _overlap_drop([10, 374]) == pytest.approx(reference, rel=1e-6)
    assert _overlap_drop([10 + i * 45.5 for i in range(9)]) == pytest.approx(reference, rel=1e-6)


def test_partial_sheet_overlap_preserves_drop_when_track_is_split():
    # The sheet starts at x=0. Splitting the record inside it adds no copper.
    single = _overlap_drop([-128, 64], external_source=True)
    split = _overlap_drop([-128, -32, 32, 64], external_source=True)
    assert split == pytest.approx(single, rel=1e-6)


def test_two_sheets_in_series_with_a_trace_and_four_layer_barrel():
    drops = []
    for width in (8, 16):
        board, spec = _barrel_coupon()
        for layer, left, right in ((1, -160, 16), (2, -16, 160)):
            boundary = [(left, -32), (right, -32), (right, 32), (left, 32), (left, -32)]
            board.pours[str(layer)] = PourModel(str(layer), "PWR", layer, "p", filled_polygons=[boundary])
        board.tracks["lead"] = TrackModel("lead", 1, "PWR", 1, -256, 0, -144, 0, width)
        spec.source_xy = (-256, 0)
        board.free_pads = [PadModel("load", None, "J2", "1", "PWR", 2, 152, 0, 16, 64)]
        spec.loads = [{"pad_id": "load", "current_a": 3}]
        report = solve_ir_drop(board, spec, solver_options={"isothermal_c": 20, "step_mil": 8})
        d = report.diagnostics
        assert d["verified"] and d["mesh_converged"], d
        assert {sheet["layer"] for sheet in d["sheets"]} == {1, 2}
        assert not d["layer_depths_estimated"]
        via = [branch for branch in report.branch_metrics if branch.kind == "VIA"]
        assert len(via) == 3
        # 12 mil before plating, 20 um wall. Branch metrics report whole micro-ohms.
        radius = 6 * 25.4e-6
        area = math.pi * (radius**2 - (radius - 20e-6)**2)
        expected = {1: 0.10, 15: 1.30, 16: 0.15}
        assert {branch.layer_id for branch in via} == expected.keys()
        for branch in via:
            assert branch.current_a == pytest.approx(3)
            ohm = 1.724e-8 * expected[branch.layer_id] * 1e-3 / area
            assert branch.resistance_ohm == pytest.approx(ohm, abs=0.51e-6)
        drops.append(d["drop_mv"])
    assert 0 < drops[1] < drops[0]
