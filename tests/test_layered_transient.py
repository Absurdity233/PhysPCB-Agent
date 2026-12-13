"""Layered board and package heat flow under steady, startup and cyclic loads."""
from copy import deepcopy

import numpy as np
import pytest

from physpcb.copper import CopperModel
from physpcb.models import ComponentModel, LayerPhysModel, PadModel, PcbProjectModel, PowerSpec, TrackModel, ViaModel
from physpcb.physics.element_limits import check_elements
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.thermal_3d import LayeredBoard, validate_thermal_model


def _device_board():
    stack = [(1, "TOP", .035), (361, "SUBSTRATE", .165), (15, "SIGNAL", .035),
             (362, "SUBSTRATE", 1.065), (16, "SIGNAL", .035),
             (363, "SUBSTRATE", .165), (2, "BOTTOM", .035)]
    board = PcbProjectModel(
        "", "", board_thickness_mm=1.535,
        board_outline=[(0, 0), (800, 0), (800, 800), (0, 800), (0, 0)],
        layers={lid: LayerPhysModel(lid, str(lid), kind, t, i) for i, (lid, kind, t) in enumerate(stack)},
        tracks={"line": TrackModel("line", 1, "VDD", 1, 100, 320, 700, 320, 12)},
        vias={"thermal": ViaModel("thermal", 1, "GND", 700, 400, 12, 24)},
    )
    chip = ComponentModel("chip", "U1", "", "", "", "", "QFN", "", "", 700, 400, 0, 1)
    chip.pads = [PadModel("U1.1", "chip", "U1", "1", "VDD", 1, 700, 320, 18, 20),
                 PadModel("U1.EP", "chip", "U1", "EP", "GND", 1, 700, 400, 80, 80)]
    board.components["chip"] = chip
    model = dict(ambient_c=25.0, grid_mm=1.27, h_top=14.0, h_bottom=9.0, k_fr4=0.3,
                 devices=[dict(designator="U1", power_w=0.05, theta_jb_k_w=12.0,
                               pad_ids=["U1.EP"], capacity_j_k=0.02, max_junction_c=100)])
    spec = PowerSpec("VDD", source_xy=(100, 320), source_layer_id=1, thermal_model=model,
                     loads=[dict(pad_id="U1.1", current_a=0.5)])
    return board, spec


def _waveform():
    return dict(cycles=2, segments=[
        dict(duration_s=0.5, current_scale=4, power_scale=20, steps=5),
        dict(duration_s=0.5, current_scale=1, power_scale=1, steps=5),
        dict(duration_s=1.0, current_scale=0, power_scale=0, steps=10),
    ])


def test_exposed_pad_has_expected_package_path_and_barrel_spreading():
    board, spec = _device_board()
    network = LayeredBoard(board, CopperModel(board), 1, spec.thermal_model)
    assert network.layers == (1, 15, 16, 2) and not network.estimated and network.barrels == 1
    with pytest.raises(ValueError, match="outside"):
        network.xy_index([(-1, 400)])
    assert np.diff(network.z) == pytest.approx([0.0002, 0.0011, 0.0002])
    t = network.solve(network.heat)
    desc = network.describe(t)
    device = desc["devices"][0]
    assert device["contacts"] == ["U1.EP"] and device["within_limits"]
    assert device["junction_c"] == pytest.approx(25.0 + t[-1])
    # A single 12 K/W path feeds four top cells in proportion to the overlap.
    ids = network.indices(1, [[675, 375], [725, 375], [675, 425], [725, 425]])
    assert t[-1] - t[ids].mean() == pytest.approx(0.05 * 12.0)
    assert network.cooling @ t == pytest.approx(0.05)
    assert desc["layers"][0]["peak_rise_c"] > desc["layers"][-1]["peak_rise_c"] > 0
    board.vias.clear()
    bare = LayeredBoard(board, CopperModel(board), 1, spec.thermal_model)
    assert bare.barrels == 0
    assert bare.solve(bare.heat)[-1] > t[-1]


def test_startup_cyclic_load_cooling_and_integrated_heat_balance():
    board, spec = _device_board()
    spec.thermal_model["waveform"] = _waveform()
    result = solve_ir_drop(board, spec)
    d = result.diagnostics
    assert result.connectivity_verified and d["verified"], d
    wave = d["transient"]
    samples = wave["steps"]
    assert wave["start_c"] == 25 and wave["verified"]
    assert wave["duration_s"] == pytest.approx(4.0) and len(samples) == 40
    assert wave["max_energy_relative"] < 1e-7
    for start in (0, 20):
        pulse, run, off = samples[start:start+5], samples[start+5:start+10], samples[start+10:start+20]
        assert all(x["cycle"] == 1 + start // 20 for x in pulse + run + off)
        assert pulse[-1]["drop_mv"] > pulse[0]["drop_mv"] > run[0]["drop_mv"]
        assert pulse[0]["joule_w"] > 10 * run[0]["joule_w"]
        assert all(x["applied_w"] == 1 for x in pulse)
        assert all(x["drop_mv"] == x["joule_w"] == x["applied_w"] == 0 for x in off)
        assert off[-1]["stored_j"] < off[0]["stored_j"]
        assert off[-1]["junctions_c"]["U1"] < off[0]["junctions_c"]["U1"]
    assert samples[20]["stored_j"] > samples[0]["stored_j"]
    stored, last = 0.0, 0.0
    for sample in samples:
        stored += (sample["applied_w"] + sample["joule_w"] - sample["heat_rejected_w"]) * (sample["time_s"] - last)
        assert sample["stored_j"] == pytest.approx(stored, abs=1e-9)
        last = sample["time_s"]
    assert wave["peak_junctions_c"]["U1"] == max(x["junctions_c"]["U1"] for x in samples)


@pytest.mark.parametrize("pulse", [False, True])
def test_junction_limit_blocks_steady_or_transient_excess(pulse):
    board, spec = _device_board()
    if pulse:
        spec.thermal_model["waveform"] = _waveform()
        spec.thermal_model["waveform"]["segments"][0]["power_scale"] = 40.0
    spec.thermal_model["devices"][0]["max_junction_c"] = 70.0 if pulse else 26.0
    result = solve_ir_drop(board, spec)
    d = result.diagnostics
    assert d["verified"], d
    device = d["thermal_3d"]["devices"][0]
    violations = check_elements(result, spec)
    over = next(v for v in violations if v["field"] == "junction_c")
    assert over["element_id"] == "U1" and over["value"] > over["limit"]
    if pulse:
        assert device["junction_c"] < over["limit"]
        assert over["value"] == d["transient"]["peak_junctions_c"]["U1"]
    else:
        assert device["junction_c"] == over["value"]


@pytest.mark.parametrize("change", ["missing", "outside", "wrong_device", "wrong_layer", "wrong_side"])
def test_missing_or_disconnected_thermal_landing_is_unverified(change):
    board, spec = _device_board()
    ep = board.components["chip"].pads[-1]
    dev = spec.thermal_model["devices"][0]
    if change == "missing":
        dev["pad_ids"] = ["U1.BAD"]
    elif change == "outside":
        ep.x = 950
    elif change == "wrong_device":
        dev["designator"] = "U2"
    elif change == "wrong_side":
        ep.layer_id = 2
    else:
        ep.layer_id = 99
    result = solve_ir_drop(board, spec)
    assert not result.connectivity_verified and not result.diagnostics["verified"]
    assert "thermal_3d" not in result.diagnostics


@pytest.mark.parametrize("invalid", ["theta", "capacity", "no_steps", "power", "cycle_budget", "grid", "duplicate"])
def test_invalid_thermal_settings_are_not_silently_accepted(invalid):
    _, spec = _device_board()
    model = spec.thermal_model
    wave = model["waveform"] = _waveform()
    dev = model["devices"][0]
    if invalid == "theta":
        dev["theta_jb_k_w"] = 0
    elif invalid == "capacity":
        del dev["capacity_j_k"]
    elif invalid == "no_steps":
        wave["segments"] = []
    elif invalid == "power":
        dev["power_w"] = float("nan")
    elif invalid == "cycle_budget":
        wave["cycles"] = 10000
    elif invalid == "grid":
        model["grid_mm"] = 0
    else:
        model["devices"].append(deepcopy(dev))
    with pytest.raises(ValueError):
        validate_thermal_model(model)
