"""Integrated multi-rail PDN, phasors, target curves and transient regressions."""
from dataclasses import replace

import numpy as np
import pytest

from physpcb.models import PadModel, TrackModel
from physpcb.physics.pdn_revision import _assemble, compare_pdn, ac_losses
from physpcb.physics.pdn_materials import rail_specs
from test_pdn_revision import _board


def _dual():
    board, spec = _board()
    for ref, x in (("J1", 0), ("U1", 200)):
        board.components[ref].pads.append(PadModel(ref+".3", ref, ref, "3", "VIO", 1, x, 200, 10, 10))
    board.components["C2"] = replace(board.components["C1"], comp_id="C2", designator="C2", x=75, pads=[
        PadModel("C2.1", "C2", "C2", "1", "VIO", 1, 75, 200, 10, 10),
        PadModel("C2.2", "C2", "C2", "2", "GND", 1, 75, 100, 10, 10)])
    board.tracks["VIO"] = TrackModel("VIO", 12, "VIO", 1, 0, 200, 200, 200, 8)
    spec.pdn_model = dict(rails=[dict(net_name="VIO", nominal_voltage_v=1.8, source_pad_id="J1.3",
                                     loads=[dict(pad_id="U1.3", current_a=.25)])],
                          mutual=False, proximity=False, skin=False, loss_tangent=0)
    return board, spec


def test_common_return_has_nonzero_reciprocal_transfer_and_missing_ground_rejects():
    board, spec = _dual()
    assert [s.net_name for s in rail_specs(spec)] == ["VDD","VIO"]
    solver, model = _assemble(board, spec)
    matrix = solver(5e6, port_matrix=True)
    assert abs(matrix[0,1]) > 0.001
    np.testing.assert_allclose(matrix, matrix.T, atol=1e-12)
    d = compare_pdn(board, board, spec, reparse=False)
    assert d["verified"], d["reason"]
    assert d["after"]["port_rails"] == ["VDD","VIO"]
    assert model["targets"][1][0][1] == pytest.approx(720.)
    assert d["after"]["transfer_mohm_at_worst"][0][1] > 0
    from physpcb.physics.ir_drop import track_resistance_ohm
    r = track_resistance_ohm(200, 8, 1)
    dc = ac_losses(board, spec)
    assert dc["ground_drop_mv"] == pytest.approx({"VDD": 1250*r, "VIO": 1250*r})
    assert dc["ground_joule_w"] == pytest.approx(1.25**2*r)
    assert sum(q["power_w"] for q in dc["ground_heat"]) == pytest.approx(1.25**2*r)
    board.components["C2"].pads[1].y = 125
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]


def test_rms_heat_uses_actual_spectrum_and_respects_interference():
    board, spec = _dual()
    assert ac_losses(board,spec)["ac_heat"] == []
    tone = dict(frequency_hz=5e6, rms_a=.5)
    spec.pdn_model["spectrum"] = [tone]
    first = ac_losses(board, spec)
    power = sum(q["power_w"] for q in first["ac_heat"])
    assert power > 0
    assert first["spectrum"][0]["source_w"] == pytest.approx(power + first["spectrum"][0]["off_board_vrm_w"])
    assert first["spectrum"][0]["port_rms_mv"][1] > 0
    spec.pdn_model["spectrum"].append(tone)
    second = ac_losses(board, spec)
    assert sum(q["power_w"] for q in second["ac_heat"]) == pytest.approx(4*power)
    spec.pdn_model["spectrum"][1] = dict(tone, phase_deg=180)
    assert sum(q["power_w"] for q in ac_losses(board,spec)["ac_heat"]) < 1e-18


def test_frequency_target_notch_is_not_missed_by_peak_search():
    board, spec = _board()
    frequency = 2765432.1
    spec.pdn_model = dict(target_curve=[[1e5,1e6],[frequency-100,1e6],[frequency,0.5],
                                       [frequency+100,1e6],[1e8,1e6]])
    result = compare_pdn(board,board,spec,reparse=False)
    assert result["verified"], result["reason"]
    assert result["worst_frequency_hz"] == frequency
    assert result["worst_target_mohm"] == 0.5
    assert not result["meets_target"] and result["worst_ratio"] > 1


def test_temperature_curves_and_trace_local_feedback_apply_per_item():
    board, spec = _board()
    changed = replace(spec, pdn_model=dict(capacitors=dict(C1=dict(esr_ohm=.02, temperature_c=60,
                                   esr_temperature_curve=[[20,1],[100,2]])),
                                   conductor_temperatures_c={"VDD": 80}))
    result = compare_pdn(board, board, spec, after_spec=changed, reparse=False)
    assert result["verified"] and result["changed"]
    assert result["after"]["capacitor_models"]["C1"]["esr_ohm"] == pytest.approx(.03)
    assert {25,80} == {b["temperature_c"] for b in result["after"]["electromagnetics"]["branches"]}
    changed.pdn_model["capacitors"]["C1"]["temperature_c"] = 101
    assert not compare_pdn(board, board, changed, reparse=False)["verified"]


def test_startup_and_load_step_drop_matches_exact_rl_with_dnp():
    from physpcb.physics.ir_drop import track_resistance_ohm
    from physpcb.physics.pdn_peec import grover_trace_inductance_nh

    board, spec = _board()
    spec.pdn_model = dict(dnp=["C1"], mutual=False,
        transient=dict(initial_source_v=[0], max_drop_mv=200, segments=[
            dict(duration_s=1e-6, source_v=[5], currents_a=[0]),
            dict(duration_s=1e-6, currents_a=[1])]))
    result = compare_pdn(board, board, spec, reparse=False)
    assert result["verified"], result["reason"]
    info = result["after"]["transient"]
    assert info["segments"][0]["port_v"][0] == pytest.approx(5)
    r = .015 + 2*track_resistance_ohm(200,8,1)
    # The unpopulated C1 lands remain at x=50 and split each conductor into two sections.
    l = 250e-9 + 2*sum(grover_trace_inductance_nh(x,8,1.378) for x in (50,150))*1e-9
    assert info["peak_drop_mv"] == pytest.approx(1000*(r + l/1e-6), rel=1e-5)
    assert not info["meets_target"]
    board.components["C1"].attrs["PhysPCB DNP"] = "yes"
    spec.pdn_model.pop("dnp")
    reread = compare_pdn(board, board, spec, reparse=False)
    assert reread["after"]["dnp"] == ["C1"]
    assert reread["after"]["transient"] == info


@pytest.mark.parametrize("cfg", [
    {"spectrum": [dict(port=4,rms_a=1,frequency_hz=1e6)]},
    {"transient": dict(segments=[dict(duration_s=1e-3,currents_a=[1,2])])},
    {"target_curve": [[1e6,30],[1e7,30]]},
    {"dnp": ["C2"]},
])
def test_invalid_operating_inputs_fail_closed(cfg):
    board, spec = _board()
    spec.pdn_model = cfg
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]
