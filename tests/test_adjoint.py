"""Independent finite differences for the production DC objective."""
from concurrent.futures import ThreadPoolExecutor
from itertools import cycle

import numpy as np
import pytest

from physpcb.models import LayerPhysModel, PadModel, PcbProjectModel, PourModel, PowerSpec, TrackModel, ViaModel
from physpcb.physics import adjoint
from physpcb.physics.ir_drop import solve_ir_drop


def _diamond():
    paths = [
        ((-100, 0), (0, 0)),
        ((0, 0), (60, 60)), ((60, 60), (120, 0)),
        ((0, 0), (60, -60)), ((60, -60), (120, 0)),
        ((120, 0), (180, 0)),
    ]
    board = PcbProjectModel(
        "", "", tracks={str(i): TrackModel(str(i), i, "P", 1, *a, *b, 10 + i)
                        for i, (a, b) in enumerate(paths)},
        vias={"v": ViaModel("v", 1, "P", 180, 0, 12, 24)},
        layers={lid: LayerPhysModel(lid, str(lid), "SIGNAL", 0.035, lid) for lid in (15, 16)},
        free_pads=[PadModel("load", None, "J", "1", "P", 2, 316, 0, 8, 64)],
        pours={"plane": PourModel("plane", "P", 2, "trace", filled_polygons=[
            [(160, -32), (320, -32), (320, 32), (160, 32), (160, -32)],
        ])},
    )
    spec = PowerSpec("P", source_xy=(-100, 0),
                     loads=[{"pad_id": "load", "current_a": 2}, {"xy": (60, -60), "current_a": 0.7}])
    return board, spec


def _cold(board, spec):
    d = solve_ir_drop(board, spec, solver_options={"isothermal_c": 20, "step_mil": 8}).diagnostics
    assert d["verified"], d
    return d


def test_one_adjoint_solve_matches_all_mixed_parallel_width_perturbations(monkeypatch):
    board, spec = _diamond()
    calls = []
    solve = adjoint.spsolve

    def counted(matrix, rhs):
        calls.append(matrix.shape[0])
        return solve(matrix, rhs)

    monkeypatch.setattr(adjoint, "spsolve", counted)
    d = _cold(board, spec)
    a = d["adjoint"]
    assert a["verified"] and a["active_load_indices"] == [0]
    assert len(calls) == 1 and calls[0] > d["cells"] > 0
    assert a["reciprocity_relative"] < 1e-7 and a["adjoint_residual"] < 1e-7
    assert len(a["tracks"]) == len(board.tracks) == 6
    assert a["tracks"][0]["element_id"] == "0"
    for row in a["tracks"]:
        track = board.tracks[row["element_id"]]
        width = track.width
        h = 0.01
        track.width = width + h
        plus = _cold(board, spec)["drop_mv"]
        track.width = width - h
        minus = _cold(board, spec)["drop_mv"]
        track.width = width
        assert row["d_drop_mv_per_mil"] == pytest.approx((plus - minus) / (2 * h), rel=3e-5)


def test_barrel_resistance_derivative_matches_each_segment(monkeypatch):
    from physpcb.physics import multiphysics as mp

    board, spec = _diamond()
    segments = _cold(board, spec)["adjoint"]["via_segments"]
    assert [(row["layer_id"], row["to_layer_id"]) for row in segments] == [(1, 15), (15, 16), (16, 2)]
    original = mp.via_resistance_ohm
    h = 1e-6
    for i, row in enumerate(segments):
        def perturb(offset):
            counter = cycle(range(len(segments)))

            def resistance(*args):
                return original(*args) + (offset if next(counter) == i else 0.0)

            monkeypatch.setattr(mp, "via_resistance_ohm", resistance)
            return _cold(board, spec)["drop_mv"]

        # The assembly is repeated at each grid level.
        assert row["d_drop_mv_per_ohm"] == pytest.approx((perturb(h) - perturb(-h)) / (2 * h), rel=1e-4)


def _series():
    board = PcbProjectModel("", "", tracks={
        "a": TrackModel("a", 1, "P", 1, 0, 0, 50, 0, 10),
        "b": TrackModel("b", 2, "P", 1, 150, 0, 50, 0, 10),
    })
    return board, PowerSpec("P", source_xy=(0, 0), loads=[{"xy": (150, 0), "current_a": 0.5}])


@pytest.mark.parametrize("options", [None, {"isothermal_c": 20}])
def test_reversed_series_branches_keep_their_own_sensitivity(options):
    board, spec = _series()
    d = solve_ir_drop(board, spec, solver_options=options).diagnostics
    a = d["adjoint"]
    assert a["verified"]
    long, short = a["tracks"]
    assert long["element_id"] == "b" and short["element_id"] == "a"
    assert long["d_drop_mv_per_mil"] == pytest.approx(2 * short["d_drop_mv_per_mil"])
    assert short["d_drop_mv_per_mil"] == pytest.approx(-d["drop_mv"] / 30)


def test_tied_load_subgradient_independent_of_load_order():
    board, spec = _series()
    board.tracks["b"].start_x = 100
    spec.source_xy = (50, 0)
    spec.loads = [{"xy": (100, 0), "current_a": 1}, {"xy": (0, 0), "current_a": 1}]
    d = _cold(board, spec)
    spec.loads.reverse()
    assert d["adjoint"] == _cold(board, spec)["adjoint"]
    assert d["adjoint"]["active_load_indices"] == [0, 1]
    for row in d["adjoint"]["tracks"]:
        assert row["d_drop_mv_per_mil"] == pytest.approx(-d["drop_mv"] / 20)


def test_adjoint_failure_never_publishes_rankings(monkeypatch):
    board, spec = _series()
    monkeypatch.setattr(adjoint, "spsolve", lambda matrix, rhs: np.zeros_like(rhs))
    d = _cold(board, spec)
    assert not d["adjoint"]["verified"] and not d["adjoint"]["tracks"]
    spec.source_xy = (900, 0)
    d = solve_ir_drop(board, spec).diagnostics
    assert not d["verified"] and not d["adjoint"]["verified"] and not d["adjoint"]["tracks"]


def test_concurrent_operating_points_are_independent():
    def solve(current):
        board, spec = _diamond()
        spec.loads[0]["current_a"] = current
        return _cold(board, spec)["adjoint"]["tracks"][0]["d_drop_mv_per_mil"]

    currents = [0.9, 1.5, 2.0, 2.7]
    expected = [solve(value) for value in currents]
    assert len(set(expected)) == len(currents)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(solve, currents)) == pytest.approx(expected)
