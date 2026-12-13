"""Physical pulse limits, time-grid closure and periodic heat accumulation."""
import math

import pytest

from physpcb.models import ComponentModel, PadModel, PcbProjectModel, PowerSpec, TrackModel
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.element_limits import check_elements


def _wire():
    board = PcbProjectModel("", "", tracks={"wire": TrackModel("wire", 1, "VDD", 1, 100, 200, 300, 200, 40)},
                            board_outline=[(0, 0), (400, 0), (400, 400), (0, 400), (0, 0)])
    spec = PowerSpec("VDD", source_xy=(100, 200), loads=[dict(xy=(300, 200), current_a=0.5)],
                     element_limits={"TRACK": dict(max_current_a=1, max_current_density_a_mm2=30)},
                     thermal_model={"grid_mm": 2, "waveform": {"segments": [
                         dict(duration_s=0.1, current_scale=4), dict(duration_s=0.9, current_scale=0)]}})
    return board, spec


def _chip():
    board, spec = _wire()
    spec.element_limits.clear()
    chip = ComponentModel("ic", "U1", "", "", "", "", "QFN", "", "", 300, 200, 0, 1)
    chip.pads = [PadModel("U1.EP", "ic", "U1", "EP", "GND", 1, 300, 280, 100, 100)]
    board.components["ic"] = chip
    spec.thermal_model["devices"] = [dict(designator="U1", power_w=0.03, theta_jb_k_w=12.0, pad_ids=["U1.EP"],
                                           capacity_j_k=0.02, max_junction_c=70.0)]
    return board, spec


def _solve(board, spec):
    report = solve_ir_drop(board, spec)
    assert report.connectivity_verified and report.diagnostics["verified"], report.diagnostics.get("reason")
    return report.diagnostics["transient"], {v["field"] for v in check_elements(report, spec)}


def test_cold_start_overload_is_not_hidden_by_thermal_inertia():
    board, spec = _wire()
    t, fields = _solve(board, spec)
    assert t["peak_rise_c"] < 1
    assert fields == {"peak_current_a", "peak_current_density_a_mm2"}
    row, = t["branches"]
    assert row["element_id"] == "wire"
    assert row["peak_current_a"] == pytest.approx(2)
    assert row["peak_current_density_a_mm2"] == pytest.approx(2 / (40 * 0.0254 * 0.035))
    assert row["longest_overload_s"] == pytest.approx(0.1)
    assert row["i2t_a2s"] == pytest.approx(0.4)
    assert row["rms_current_a"] == pytest.approx(math.sqrt(0.4))


def test_pulse_window_does_not_waive_rms_or_i2t():
    board, spec = _wire()
    limits = spec.element_limits["TRACK"]
    limits.update(max_pulse_current_a=2.1, max_pulse_current_density_a_mm2=60,
                  max_pulse_duration_s=0.1, max_i2t_a2s=0.401)
    assert _solve(board, spec)[1] == set()
    spec.thermal_model["waveform"]["segments"][0]["duration_s"] = 0.6
    assert _solve(board, spec)[1] == {"rms_current_a", "rms_current_density_a_mm2",
                                      "longest_overload_s", "i2t_a2s"}


def test_periodic_streak_crossing_period_boundary_and_cycle_closure():
    board, spec = _wire()
    wave = spec.thermal_model["waveform"]
    wave.update(periodic=True, max_cycle_swing_c=0.001, max_restart_rise_c=0.001)
    wave["segments"].append(dict(duration_s=0.1, current_scale=4))
    spec.element_limits["TRACK"].update(max_pulse_current_a=2.1, max_pulse_current_density_a_mm2=60,
                                         max_pulse_duration_s=0.15)
    t, fields = _solve(board, spec)
    steady = t["periodic"]
    assert t["branches"][0]["longest_overload_s"] == pytest.approx(0.1)
    assert steady["branches"][0]["longest_overload_s"] == pytest.approx(0.2)
    assert steady["closure_c"] <= 0.01 and steady["closure_correction_c"] <= 0.01
    assert steady["peak_rise_c"] > t["peak_rise_c"]
    assert {"longest_overload_s", "max_cycle_swing_c", "max_restart_rise_c"} <= fields


@pytest.mark.parametrize("budget", [dict(max_steps=1), dict(max_refinements=1, temperature_tol_c=1e-10),
                                    dict(periodic=True, max_cycles=1, cycle_tol_c=1e-12)])
def test_unconverged_time_or_periodic_solution_fails_closed(budget):
    board, spec = _wire()
    spec.thermal_model["waveform"].update(budget)
    report = solve_ir_drop(board, spec)
    assert not report.connectivity_verified and not report.diagnostics["verified"]
    assert "transient" not in report.diagnostics


def test_coarse_single_step_and_fine_reference_converge_to_same_peak():
    board, spec = _chip()
    wave = spec.thermal_model["waveform"]
    wave["segments"] = [dict(duration_s=0.5, power_scale=65, current_scale=1)]
    t, _ = _solve(board, spec)
    wave["segments"][0]["steps"] = 40
    fine, _ = _solve(board, spec)
    assert t["time_convergence"]["converged"]
    assert t["internal_steps"] > 2
    assert t["peak_junction_times_s"]["U1"] == pytest.approx(0.5)
    assert t["peak_junctions_c"]["U1"] == pytest.approx(fine["peak_junctions_c"]["U1"], abs=0.12)
    assert t["time_convergence"]["levels"][-1]["peak_time_delta_s"] <= 0.005
