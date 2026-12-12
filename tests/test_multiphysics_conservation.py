"""Exercise invalid solves, energy balance and the second rail's release gate."""
from pathlib import Path
from runpy import run_path

import pytest

from physpcb.agent import runtime
from physpcb.models import PcbProjectModel, PowerSpec, TrackModel
from physpcb.physics import ir_drop, multiphysics as mp

_sheet = run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "validate_multiphysics.py"))["_sheet_coupon"]


@pytest.mark.parametrize("args,reason", [
    ({"max_levels": 1}, "Mesh convergence"),
    ({"max_iterations": 1}, "feedback"),
    ({"max_cells": 20}, "cell budget"),
    ({"max_levels": 1.5}, "positive integers"),
    ({"step_mil": float("nan")}, "finite"),
])
def test_solver_never_publishes_partial_values(args, reason):
    board, spec = _sheet(128)
    result = mp.solve_multiphysics(board, spec, **args)
    assert not result.verified
    assert result.max_drop_mv is result.max_temp_rise_c is None
    assert reason in result.diagnostics["reason"]


@pytest.mark.parametrize("corrupt", ["kcl_relative", "electrical_energy_relative", "thermal_energy_relative"])
def test_corrupt_electrical_or_thermal_solution_blocks_release(monkeypatch, corrupt):
    board, spec = _sheet(128)
    if corrupt == "thermal_energy_relative":
        original = mp.factorized

        def broken_factorization(a):
            solve = original(a)
            return lambda rhs: solve(rhs) * 1.05

        monkeypatch.setattr(mp, "factorized", broken_factorization)
    else:
        solve = mp.spsolve
        monkeypatch.setattr(mp, "spsolve", lambda a, b: solve(a, b) * 1.05)
        if corrupt == "electrical_energy_relative":
            # Isolate power balance from the tighter current tolerance.
            monkeypatch.setitem(mp.LIMITS, "kcl_relative", 1)
    result = mp.solve_multiphysics(board, spec, step_mil=16)
    assert not result.verified and result.max_drop_mv is None
    assert corrupt in result.diagnostics["reason"]


@pytest.mark.parametrize("outline", [True, False])
def test_electrothermal_feedback_closes_both_energy_balances(outline):
    board, spec = _sheet(32)
    if outline:
        board.board_outline = [(-100, -200), (500, -200), (500, 200), (-100, 200), (-100, -200)]
    cold = mp.solve_multiphysics(board, spec, isothermal_c=25, step_mil=8)
    spec.loads[0]["heat_w"] = 0.10
    hot = mp.solve_multiphysics(board, spec, step_mil=8)
    d = hot.diagnostics
    assert cold.verified and hot.verified, d
    assert hot.max_drop_mv > cold.max_drop_mv
    assert d["thermal_boundary"] == ("lumped_substrate" if outline else "fixed_source")
    assert d["iterations"] > 1 and d["iteration_delta_c"] < 0.1
    assert d["joule_w"] == pytest.approx(3 * hot.max_drop_mv / 1000, rel=1e-6)
    assert d["heat_rejected_w"] == pytest.approx(0.10 + d["joule_w"], rel=1e-6)
    assert d["mesh_converged"] and len(d["levels"]) >= 2
    assert all(d[k] <= tol for k, tol in d["limits"].items())


def test_trace_current_balance_failure(monkeypatch):
    board = PcbProjectModel("", "", tracks={"t": TrackModel("t", 1, "V", 1, 0, 0, 100, 0, 10)})
    spec = PowerSpec("V", source_xy=(0, 0), loads=[{"xy": (100, 0), "current_a": 0.2}])
    original = mp.spsolve
    monkeypatch.setattr(mp, "spsolve", lambda a, b: original(a, b) * 1.05)
    result = ir_drop.solve_ir_drop(board, spec)
    assert not result.connectivity_verified
    assert "kcl_relative residual exceeds tolerance: 0.05" in result.diagnostics["reason"]


def test_secondary_solver_can_veto_acceptable_fdm(monkeypatch):
    board, spec = _sheet(128)
    spec.max_temp_rise_c = 0.01
    spec.max_drop_mv = 0.01
    from types import SimpleNamespace

    monkeypatch.setattr(runtime, "solve_pour_fdm_2d", lambda *args, **kw: SimpleNamespace(
        verified=True, layer_id=1, findings=[], endpoints=[]))
    result = runtime.analyze_project(board, spec, pour_net="PWR")
    assert result.pour_diagnostics["verified"]
    assert {f.code for f in result.pour_fdm.findings} == {
        "POUR_FVM_VOLTAGE_DROP", "POUR_FVM_TEMPERATURE_RISE",
    }
    assert "POWER_THERMAL_HOTSPOT" in {f.code for f in result.ir_drop.findings}
