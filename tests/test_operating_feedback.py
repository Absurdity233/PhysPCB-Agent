"""Checks on the nonlinear steady and time-dependent operating point."""
from dataclasses import replace
import json

import pytest

from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.physics.pdn_revision import compare_pdn
from physpcb.physics.thermal_3d import validate_thermal_model
from test_pdn_revision import _board


def _case():
    board, spec = _board()
    board.board_outline = [(-50,-50),(250,-50),(250,150),(-50,150),(-50,-50)]
    spec.thermal_model = dict(grid_mm=.6, h_top=80, h_bottom=80, devices=[
        dict(designator="C1", power_w=0, capacity_j_k=.001, theta_jb_k_w=100)])
    spec.pdn_model = dict(spectrum=[dict(frequency_hz=5e6, rms_a=.4)], capacitors={
        "C1": dict(temperature_curve=[[20,1],[120,.65]], esr_temperature_curve=[[20,1],[120,2]],
                   esr_ohm=.05)})
    return board, spec


def test_coupled_capacitor_and_loss_channels_exclude_offboard_power():
    b,s = _case()
    d = solve_ir_drop(b, s).diagnostics
    assert d["verified"], d.get("reason")
    f = d["feedback"]
    json.dumps(f, allow_nan=False)
    assert f["frequency_converged"] and f["convergence"]["converged"]
    t = f["iterations"][-1]
    for metric in ("max_delta_c", "power_change", "impedance_change"):
        assert t[metric] <= f["tolerance"][metric]
    assert f["peak_frequency_change"] <= f["tolerance"]["peak_frequency_change"]
    assert f["sweep_change"] <= f["tolerance"]["sweep_change"]
    cold, hot = (f[key]["C1"] for key in ("cold_capacitor_models", "capacitor_models"))
    assert hot["effective_f"] < cold["effective_f"]
    assert hot["esr_ohm"] > cold["esr_ohm"]
    assert hot["temperature_c"] == pytest.approx(d["thermal_3d"]["devices"][0]["junction_c"])
    tone, = f["spectrum"]
    assert tone["off_board_vrm_w"] > 0
    assert tone["source_w"] == pytest.approx(tone["board_w"] + tone["off_board_vrm_w"])
    assert tone["board_w"] == pytest.approx(sum(tone[key] for key in (
        "copper_dc_w","skin_w","proximity_w","dielectric_w","capacitor_esr_w")))
    assert tone["capacitor_esr_w"] == tone["capacitor_losses_w"]["C1"] > 0
    assert tone["impedance_mohm"] != f["cold_spectrum"][0]["impedance_mohm"]
    assert t["ac_w"] == pytest.approx(tone["board_w"], rel=1e-3)
    assert d["heat_rejected_w"] == pytest.approx(t["dc_w"][0]+t["ground_w"]+t["ac_w"])
    # A zero-RMS comparison still solves DC and its return, on the same board.
    s.pdn_model["spectrum"][0]["rms_a"] = 0.
    idle = solve_ir_drop(b, s).diagnostics
    assert idle["feedback"]["iterations"][-1]["ac_w"] == 0.
    assert idle["thermal_3d"]["devices"][0]["junction_c"] < hot["temperature_c"]


def test_probe_does_not_become_operating_heat():
    b,s = _case()
    s.pdn_model.pop("spectrum")
    probe = compare_pdn(b,b,s,reparse=False)
    assert probe["verified"] and probe["after"]["electromagnetics"]["peak_power"]["source_w"] > 0
    assert probe["after"]["spectrum"] == [] and probe["after"]["ac_heat"] == []
    d = solve_ir_drop(b,s).diagnostics
    assert d["verified"] and d["thermal_3d"]["ac_heat_w"] == 0
    assert d["heat_rejected_w"] == pytest.approx(d["joule_w"])


def test_working_tones_follow_switching_not_device_power():
    b,s = _case()
    s.thermal_model["waveform"] = dict(segments=[
        dict(duration_s=.02, current_scale=0., spectrum_scale=1, power_scale=0),
        dict(duration_s=.02, current_scale=1., spectrum_scale=.5, power_scale=0),
        dict(duration_s=.02, current_scale=0., power_scale=1)])
    d = solve_ir_drop(b,s).diagnostics
    assert d["verified"], d.get("reason")
    first, run, stop = d["transient"]["steps"]
    assert first["ac_w"] > 0 and first["ground_w"] == first["joule_w"] == 0
    assert first["applied_w"] == pytest.approx(first["ac_w"])
    assert run["ac_w"] == pytest.approx(.25*first["ac_w"], rel=.02)
    assert run["ground_w"] > 0
    assert stop["ac_w"] == stop["ground_w"] == stop["applied_w"] == 0
    assert first["impedance_mohm"] != run["impedance_mohm"]
    assert first["effective_f"] != run["effective_f"]
    stored = 0.
    for step in d["transient"]["steps"]:
        stored += .02*(step["applied_w"]+step["joule_w"]-step["heat_rejected_w"])
        assert stored == pytest.approx(step["stored_j"], rel=1e-6)
    with pytest.raises(ValueError, match="spectrum_scale"):
        validate_thermal_model(dict(waveform=dict(segments=[
            dict(duration_s=1, current_scale=1, spectrum_scale=-1)])))


def test_frequency_convergence_is_required_for_direct_and_joint_solves(monkeypatch):
    from physpcb.physics import pdn_revision
    b,s = _case()
    def failed(*args):
        raise ValueError("sweep not converged")
    monkeypatch.setattr(pdn_revision, "_adaptive", failed)
    result = solve_ir_drop(b,s)
    d = result.diagnostics
    assert not result.connectivity_verified and not d["verified"] and not d["feedback"]["converged"]
    assert "sweep not converged" in d["reason"]
    # An isothermal screening run may skip the expensive coupled solve.
    assert solve_ir_drop(b,s,solver_options={"isothermal_c":25}).connectivity_verified


def test_direct_invalid_spectrum_fails_closed():
    b,s = _case()
    s = replace(s, pdn_model={"spectrum":[dict(port=15, frequency_hz=1e6, rms_a=1)]})
    result = solve_ir_drop(b,s)
    assert not result.connectivity_verified and "missing PDN port" in result.diagnostics["reason"]
