"""Continuity, energy and branch evidence for the shared steady-state solver."""
from pathlib import Path
import math
import random

import pytest

from physpcb.models import PcbProjectModel, PowerSpec, TrackModel
from physpcb.parser import parse_epcb2
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.multiphysics import solve_multiphysics
from physpcb.project_config import load_project_config


ROOT = Path(__file__).resolve().parents[1]


def _wire(width=10, current=1.0):
    board = PcbProjectModel("", "", tracks={"wire": TrackModel("wire", 1, "VDD", 1, 0, 0, 100, 0, width)})
    spec = PowerSpec("VDD", source_xy=(0, 0), loads=[{"xy": (100, 0), "current_a": current}])
    return board, spec


def test_case3_no_model_switch_at_zero_power():
    folder = ROOT / "cases/case3_narrow_corridor_rollback/project"
    spec = load_project_config(folder, ROOT / "docs/physpcb.case3.json").power_spec
    board = parse_epcb2(folder)
    for current in (1.1, 3.5):
        spec.loads[0]["current_a"] = current
        baseline = solve_ir_drop(board, spec)
        explicit = solve_multiphysics(board, spec)
        assert baseline.connectivity_verified and explicit.verified
        assert baseline.diagnostics["drop_mv"] == explicit.max_drop_mv
        assert baseline.diagnostics["temperature_rise_c"] == explicit.max_temp_rise_c
        for heat in (0, 1e-15, 1e-12, 1e-10):
            spec.loads[0]["heat_w"] = heat
            measured = solve_ir_drop(board, spec)
            assert measured.connectivity_verified
            assert measured.findings == baseline.findings
            for key in ("joule_w", "drop_mv", "temperature_rise_c", "ipc_peak_rise_c"):
                assert measured.diagnostics[key] == pytest.approx(baseline.diagnostics[key], rel=1e-8)
        spec.loads[0].pop("heat_w")


@pytest.mark.parametrize("seed", [107, 304, 781])
def test_random_thermal_port_continuity_and_split_invariance(seed):
    rng = random.Random(seed)
    for _ in range(8):
        width = rng.uniform(6, 16)
        board, spec = _wire(width, rng.uniform(0.1, 0.9))
        board.board_outline = [(-20, -50), (120, -50), (120, 50), (-20, 50), (-20, -50)]
        spec.loads.append({"xy": (50, 0), "current_a": 0, "heat_w": 0})
        ref = solve_ir_drop(board, spec)
        spec.loads[-1]["heat_w"] = 10 ** rng.uniform(-15, -12)
        cuts = [0, *sorted(rng.sample(range(15, 85), 2)), 100]
        wires = {}
        for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
            if rng.choice([False, True]):
                b, a = a, b
            wires[str(i)] = TrackModel(str(i), 1, "VDD", 1, a, 0, b, 0, width)
        board.tracks = wires
        result = solve_ir_drop(board, spec)
        assert ref.connectivity_verified and result.connectivity_verified
        for key in ("joule_w", "drop_mv", "temperature_rise_c"):
            assert result.diagnostics[key] == pytest.approx(ref.diagnostics[key], rel=1e-7)
        assert result.diagnostics["thermal_energy_relative"] < 1e-8


def test_analytical_fixed_source_electrothermal_feedback():
    board, spec = _wire(width=10, current=1.5)
    spec.loads[0]["heat_w"] = 0.02
    report = solve_ir_drop(board, spec)
    assert report.connectivity_verified
    # The free end absorbs half of I²R plus its applied heat. A linear
    # temperature field gives the mean wire temperature at half the rise.
    area = 10 * 25.4e-6 * 35e-6
    length = 100 * 25.4e-6
    r20 = 1.724e-8 * length / area
    conductance = 385 * area / length
    half_power = 1.5 ** 2 * r20 / 2
    dt = (0.02 + half_power * (1 + 0.00393 * 5)) / (conductance - half_power * 0.00393 / 2)
    resistance = r20 * (1 + 0.00393 * (5 + dt / 2))
    stats = report.diagnostics
    assert stats["temperature_rise_c"] == pytest.approx(dt, abs=0.01)
    assert stats["drop_mv"] == pytest.approx(1.5 * resistance * 1000, rel=3e-4)
    assert stats["heat_rejected_w"] == pytest.approx(0.02 + stats["joule_w"])
    assert stats["elements"][0]["current_density_a_mm2"] == pytest.approx(1.5 / (area * 1e6))


def test_board_spreading_matches_integrated_trace_resistance():
    board, spec = _wire()
    board.board_outline = [(0, -50), (100, -50), (100, 50), (0, 50), (0, -50)]
    d = solve_ir_drop(board, spec).diagnostics
    # Symmetric wire with heat divided equally at its ends. The board
    # node sees both convecting faces and a 45-degree widening heat path.
    depth = board.board_thickness_mm * 1e-3 / 2
    area = (100 * 25.4e-6) ** 2
    spreading = math.log1p(2 * depth / (10 * 25.4e-6)) / (2 * 0.30 * 100 * 25.4e-6)
    assert d["temperature_rise_c"] == pytest.approx(d["joule_w"] * (1 / (2 * 14 * area) + spreading))
    assert d["elements"][0]["ipc_temp_rise_c"] != pytest.approx(d["temperature_rise_c"])


def test_positive_submil_geometry_has_no_hidden_floor():
    board, spec = _wire(width=0.25, current=0.01)
    spec.copper_oz = 0.25
    result = solve_multiphysics(board, spec, isothermal_c=20)
    expected = 0.01 * 1e3 * 1.724e-8 * 100 / (0.25 * 0.25 * 35e-6)
    assert result.verified and result.max_drop_mv == pytest.approx(expected)
    sensitivity = result.diagnostics["adjoint"]["tracks"][0]
    assert sensitivity["d_drop_mv_per_mil"] == pytest.approx(-expected / 0.25)
