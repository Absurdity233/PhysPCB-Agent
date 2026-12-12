import math
from types import SimpleNamespace

import numpy as np
import pytest

from physpcb.agent import runtime
from physpcb.models import ConstraintLock, PadModel, PcbProjectModel, PourModel, PowerEndpoint, PowerSpec, TrackModel, ViaModel
from physpcb.physics import pour_fdm


def _rectangle(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def _board(*rings):
    return PcbProjectModel(
        project_dir="",
        epcb2_path="",
        pours={"plane": PourModel("plane", "VCC", 1, "VCC", filled_polygons=list(rings))},
    )


def _solve(project, source=(20, 50), load=(180, 50), **kwargs):
    return pour_fdm.solve_pour_fdm_2d(
        project, net_name="VCC", source_xy=source, loads=[{"xy": load, "current_a": 3}], **kwargs,
    )


def _assert_unverified(result):
    assert not result.verified
    assert result.max_drop_mv is None
    assert result.peak_current_density_a_mm2 is None
    assert result.peak_temp_rise_c is None
    assert not result.field_svg
    assert [finding.code for finding in result.findings] == ["POUR_FDM_UNVERIFIED"]


def test_subgrid_gap_stays_open_in_steady_and_transient_models():
    project = _board(_rectangle(0, 0, 98, 100), _rectangle(99, 0, 200, 100))
    _assert_unverified(_solve(project))
    transient = pour_fdm.solve_pour_transient_thermal(
        project, net_name="VCC", source_xy=(20, 50), loads=[{"xy": (180, 50), "current_a": 3}],
    )
    assert transient is None


def test_adjacent_floating_copper_does_not_receive_an_artificial_injection():
    project = _board(_rectangle(0, 0, 200, 100), _rectangle(15, 103, 190, 180))
    result = _solve(project, source=(20, 87), load=(180, 87))
    assert result.verified
    assert result.max_drop_mv > 0


def test_nearby_off_copper_points_and_unpoured_outlines_are_unverified():
    project = _board(_rectangle(0, 0, 200, 100))
    _assert_unverified(_solve(project, source=(-1, 50)))
    _assert_unverified(_solve(project, load=(201, 50)))
    project.pours["plane"].outline_polygons = project.pours["plane"].filled_polygons
    project.pours["plane"].connectivity_polygons = []
    _assert_unverified(_solve(project))


def test_nearby_vias_need_actual_copper_overlap_to_bridge():
    project = _board(_rectangle(0, 0, 92, 100), _rectangle(108, 0, 200, 100))
    project.tracks["strap"] = TrackModel("strap", 1, "VCC", 2, 80, 50, 120, 50, 16)
    project.vias["left"] = ViaModel("left", 1, "VCC", 80, 50, 6, 18)
    project.vias["right"] = ViaModel("right", 1, "VCC", 120, 72, 6, 18)
    _assert_unverified(_solve(project))
    project.vias["right"].y = 50
    result = _solve(project)
    assert result.verified
    assert result.max_drop_mv > 0


def test_fdm_uses_verified_pad_footprints_and_independent_limits():
    project = _board(_rectangle(0, 0, 200, 100))
    project.free_pads = [
        PadModel("feed", None, "J1", "1", "VCC", 1, 20, 50, 16, 26),
        PadModel("load", None, "J2", "1", "VCC", 1, 180, 50, 16, 26),
    ]
    endpoints = [
        PowerEndpoint("source", "J1.1", (20, 50), 1, 3, "feed"),
        PowerEndpoint("load", "J2.1", (180, 50), 1, 3, "load"),
    ]
    result = pour_fdm.solve_pour_fdm_2d(
        project, net_name="VCC", endpoints=endpoints, max_j_a_mm2=0.01, max_drop_mv=0.01,
        max_temp_rise_c=0.01,
    )
    assert result.verified
    assert result.endpoints == endpoints
    assert {finding.code for finding in result.findings} == {
        "POUR_CURRENT_CROWDING", "POUR_FDM_VOLTAGE_DROP", "POUR_FDM_TEMPERATURE_RISE",
    }
    assert all(finding.measured_value > finding.limit_value for finding in result.findings)

    project.free_pads[1].layer_id = 2
    _assert_unverified(pour_fdm.solve_pour_fdm_2d(project, net_name="VCC", endpoints=endpoints))


def test_multiple_pour_layers_require_layer_evidence():
    geometry = [_rectangle(0, 0, 200, 100)]
    project = _board(*geometry)
    project.pours["bottom"] = PourModel("bottom", "VCC", 2, "VCC", filled_polygons=geometry)
    _assert_unverified(_solve(project))
    assert _solve(project, layer_id=1).verified

    endpoints = [
        PowerEndpoint("source", "供电", (20, 50), 2, 3),
        PowerEndpoint("load", "负载", (180, 50), 2, 3),
    ]
    fdm = pour_fdm.solve_pour_fdm_2d(project, net_name="VCC", endpoints=endpoints)
    assert fdm.verified and fdm.layer_id == 2


def test_bridge_uses_the_verified_pour_layer(monkeypatch):
    geometry = [_rectangle(0, 0, 200, 100)]
    project = _board(*geometry)
    project.pours["bottom"] = PourModel("bottom", "VCC", 2, "VCC", filled_polygons=geometry)
    spec = PowerSpec(
        net_name="VCC", source_xy=(20, 50), source_layer_id=2,
        loads=[{"xy": (180, 50), "layer_id": 2, "current_a": 3}],
    )
    lock = ConstraintLock()
    snap = runtime.analyze_project(project, spec, lock, pour_net="VCC", pour_max_j_a_mm2=1)
    plan = runtime._deterministic_choose_next(snap, project, spec, lock, [], None)
    assert plan["operator"] == "bridge_pour_neck"
    assert plan["params"]["pour_layer_id"] == 2

    calls = []
    monkeypatch.setattr(runtime, "op_bridge_pour_neck", lambda tx, **kwargs: calls.append(kwargs))
    tx = SimpleNamespace(project=project)
    runtime._dispatch_operator(tx, "bridge_pour_neck", plan["params"])
    assert len(calls) == 1
    assert calls[0]["pour_layer_id"] == 2

    missing_layer = {**plan["params"], "pour_layer_id": None}
    assert not runtime._dispatch_operator(tx, "bridge_pour_neck", missing_layer).ok
    assert len(calls) == 1


def test_transient_thermal_reuses_the_verified_load_and_heat():
    project = _board(_rectangle(0, 0, 200, 100))
    fdm = pour_fdm.solve_pour_fdm_2d(
        project, net_name="VCC", source_xy=(20, 50), loads=[{"xy": (180, 50), "current_a": 3, "heat_w": 0.1}],
    )
    assert fdm.verified
    result = pour_fdm.solve_pour_transient_thermal(
        project, net_name="VCC", endpoints=fdm.endpoints, target_grid_cells=1600,
    )
    assert result is not None
    assert result.pulse_current_a == 3
    assert result.steady_state_dt_c == fdm.peak_temp_rise_c


@pytest.mark.parametrize("invalid_solve", [1, 2])
def test_nonfinite_electrical_or_thermal_solution_exposes_no_metrics(monkeypatch, invalid_solve):
    project = _board(_rectangle(0, 0, 200, 100))
    original = pour_fdm.spsolve
    count = 0

    def nonfinite_on_requested_solve(matrix, rhs):
        nonlocal count
        count += 1
        if count == invalid_solve:
            return np.full(rhs.shape, math.nan)
        return original(matrix, rhs)

    monkeypatch.setattr(pour_fdm, "spsolve", nonfinite_on_requested_solve)
    _assert_unverified(_solve(project))
