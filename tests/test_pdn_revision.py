"""A saved board change, missing evidence and port-specific PDN checks."""
from copy import deepcopy
import json
from pathlib import Path

import numpy as np
import pytest

from physpcb.models import (
    ComponentModel, ConstraintLock, PadModel, PcbProjectModel, PowerSpec, TrackModel,
)
from physpcb.physics.ir_drop import track_resistance_ohm
from physpcb.physics.pdn_peec import grover_trace_inductance_nh
from physpcb.physics.pdn_revision import _extract, compare_pdn
from physpcb.project_config import load_project_config
from physpcb.tx_engine import HardwareTransactionManager, sha256_file


def _board():
    p = PcbProjectModel("", "", pcb_doc_uuid="board")
    for ref, x in (("J1", 0), ("C1", 50), ("U1", 200)):
        c = ComponentModel(ref, ref, "100nF" if ref == "C1" else "", "", "", "", "0402",
                           "", "", x, 50, 0, 1)
        c.pads = [PadModel(f"{ref}.{pin}", ref, ref, pin, net, 1, x, y, 10, 10)
                  for pin, net, y in (("1", "VDD", 0), ("2", "GND", 100))]
        p.components[ref] = c
    for net, y in (("VDD", 0), ("GND", 100)):
        p.tracks[net] = TrackModel(net, 1, net, 1, 0, y, 200, y, 8)
    spec = PowerSpec("VDD", source_pad_id="J1.1", loads=[{"pad_id": "U1.1", "current_a": 1}])
    return p, spec


def test_pdn_saved_four_layer_revision_reads_actual_tracks(tmp_path):
    root = Path(__file__).resolve().parents[1] / "cases" / "case5_official_4layer_ai_board"
    config = json.loads((root / "case_spec.json").read_text(encoding="utf-8"))
    spec = PowerSpec(**config["power_spec"])
    original = root / "project"
    src = next(original.rglob("*.epcb2"))
    digest = sha256_file(src)
    tx = HardwareTransactionManager.create_sandbox(original, tmp_path / "sandbox",
                                                    lock=ConstraintLock(**config["lock"]))
    checkpoint = tx.begin()
    line = "3e95b5e2345587b4"
    stale = tx.project
    assert stale.tracks[line].width == 8
    tx.append_records([("LINE", line, {**tx.record_payload("LINE", line), "width": 12.0})])
    assert tx.verify_lock_integrity(checkpoint)[:2] == (True, 0.0)
    # A stale in-memory model must never stand in for the file being signed.
    report = compare_pdn(src, stale, spec)
    assert report["verified"] and report["file_bound"], report["reason"]
    assert report["frequency_converged"] and report["frequency_points"] > 301
    assert [p["ground"] for p in report["after"]["port_references"]] == [
        "J1.B1A12", "U2.1", "U3.1", "U4.2",
    ]
    assert all(p["resolution"] == "explicit" for p in report["after"]["port_references"])
    assert report["before_sha256"] == digest == sha256_file(src)
    assert report["after_sha256"] == sha256_file(tx.epcb2_path) != digest
    assert report["changed"] and report["improved"] and not report["regressed"]
    assert report["before_peak_mohm"] > report["after_peak_mohm"] > report["target_mohm"]
    assert not report["meets_target"]
    assert report["after"]["decaps_f"]["C5"] == pytest.approx(1e-6)
    assert report["after"]["plane_cap_pf"] > 0
    em = report["after"]["electromagnetics"]
    losses = em["peak_power"]
    assert em["mutual_pair_count"] > 0
    assert losses["frequency_hz"] == report["after"]["peak_freq_hz"]
    assert losses["rms_a"] == 1.0
    assert all(losses[k] > 0 for k in ("copper_dc_w", "proximity_w", "skin_w", "dielectric_w"))
    assert losses["balance_relative"] < 1e-6
    assert len(report["after"]["port_peaks_mohm"]) == 3
    assert len(report["after_mohm"]) == len(report["before_mohm"]) == len(report["frequency_hz"])
    assert max(report["after_mohm"]) == report["after_peak_mohm"]
    json.dumps(report, allow_nan=False)


def test_pdn_baseline_and_actual_capacitor_location():
    board, spec = _board()
    same = compare_pdn(board, board, spec, reparse=False)
    assert same["verified"] and not same["file_bound"] and not same["changed"]
    assert not same["improved"] and not same["regressed"]
    changed = deepcopy(board)
    cap = changed.components["C1"]
    cap.x = 160
    for pad in cap.pads:
        pad.x = cap.x
    forward = compare_pdn(board, changed, spec, reparse=False)
    reverse = compare_pdn(changed, board, spec, reparse=False)
    assert forward["verified"] and forward["changed"]
    assert forward["improved"] and reverse["regressed"]
    assert forward["before_peak_mohm"] == reverse["after_peak_mohm"]
    assert forward["peak_reduction_db"] == pytest.approx(-reverse["peak_reduction_db"])


def test_single_port_sweep_matches_series_parallel_solution():
    # The supply pair runs 50 mil to a 100 nF 0402 capacitor, then another
    # 150 mil to the port. Solve by impedance reduction independent of MNA.
    board, spec = _board()
    spec.pdn_model = dict(skin=False, proximity=False, mutual=False, loss_tangent=0)
    curves, details = _extract(board, spec)
    jw = 2j * np.pi * np.array(details["frequency_hz"])

    def pair(distance):
        r = track_resistance_ohm(distance, 8, 1)
        l_h = grover_trace_inductance_nh(distance, 8) * 1e-9
        return 2 * (r + jw * l_h)

    feed = 0.015 + jw * 250e-9 + pair(50)
    cap = 0.035 + jw * 0.5e-9 + 1 / (jw * 100e-9)
    expected = pair(150) + feed * cap / (feed + cap)
    np.testing.assert_allclose(curves[:, 0], np.abs(expected) * 1000, rtol=1e-9)


@pytest.mark.parametrize("split", [51, 90])
def test_record_splits_and_reversals_do_not_invent_a_pdn_improvement(split):
    board, spec = _board()
    modified = deepcopy(board)
    modified.tracks["VDD"].end_x = split
    modified.tracks["a"] = TrackModel("a", 2, "VDD", 1, 130, 0, split, 0, 8)
    modified.tracks["b"] = TrackModel("b", 3, "VDD", 1, 200, 0, 130, 0, 8)
    modified.tracks["GND"] = TrackModel("GND", 4, "GND", 1, 200, 100, 0, 100, 8)
    report = compare_pdn(board, modified, spec, reparse=False)
    assert report["verified"] and not report["changed"]
    assert report["before_peak_mohm"] == pytest.approx(report["after_peak_mohm"])


@pytest.mark.parametrize("change", ["uuid", "missing", "value", "supply", "return", "load", "short"])
def test_pdn_missing_evidence_yields_no_peak(change):
    board, spec = _board()
    modified = deepcopy(board)
    cap = modified.components["C1"]
    if change == "uuid":
        modified.pcb_doc_uuid = "different-pcb"
    elif change == "missing":
        modified.components.pop("C1")
    elif change == "value":
        cap.value = "={Value}"
    elif change == "supply":
        cap.pads[0].y = 35
    elif change == "return":
        cap.pads[1].y = 55
    elif change == "load":
        modified.components["U1"].pads[1].y = 165
    else:
        modified.tracks["short"] = TrackModel("short", 2, "GND", 1, 100, 100, 100, 0, 5)
    result = compare_pdn(board, modified, spec, reparse=False)
    assert not result["verified"] and result["reason"]
    assert result["before_peak_mohm"] is result["after_peak_mohm"] is None
    assert result["peak_reduction_db"] is None


@pytest.mark.parametrize("device", ["U1", "J1"])
@pytest.mark.parametrize("coordinates", [True, False])
def test_disconnected_return_pin_never_replaced_with_another_device(device, coordinates):
    board, spec = _board()
    if coordinates:
        spec.source_pad_id = None
        spec.source_xy = (0, 0)
        spec.loads[0] = {"xy": (200, 0), "current_a": 1.0}
    assert compare_pdn(board, board, spec, reparse=False)["verified"]
    board.components[device].pads[1].y = 160
    result = compare_pdn(board, board, spec, reparse=False)
    assert not result["verified"] and "Disconnected return pad" in result["reason"]
    assert result["after_peak_mohm"] is result["meets_target"] is None


def test_ambiguous_or_missing_reference_requires_identification():
    board, spec = _board()
    extra = PadModel("J1.3", "J1", "J1", "3", "GND", 1, 30, 100, 10, 10)
    board.components["J1"].pads.append(extra)
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]
    spec.source_return = {"designator": "J1", "pin": "3"}
    spec.loads[0]["return_pad"] = {"pad_id": "U1.2", "layer_id": 1}
    resolved = compare_pdn(board, board, spec, reparse=False)
    assert resolved["verified"]
    assert resolved["after"]["port_references"][0]["ground"] == "J1.3"
    extra.y = 150
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]
    spec.source_return = {"pad_id": "U1.2"}
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]
    spec.source_return = {"pad_id": "J1.2", "layer_id": 2}
    assert not compare_pdn(board, board, spec, reparse=False)["verified"]


def test_return_pad_config_validates_forms_and_matches_case5():
    root = Path(__file__).resolve().parents[1]
    config = load_project_config(root, root / "docs" / "physpcb.case5.json")
    spec = config.power_spec
    assert spec.source_return == {"designator": "J1", "pin": "B1A12"}
    assert spec.loads[1]["return_pad"] == {"designator": "U3", "pin": "1"}
    from physpcb.project_config import _power_spec
    for invalid in ({}, {"pin": "1"}, {"designator": "U3"}, {"pad_id": "", "layer_id": 2},
                    {"designator": "U2", "pin": "1", "pad_id": "U2.1"}, {"pad_id": "U2.1", "layer_id": -1}):
        with pytest.raises(ValueError):
            _power_spec(dict(net_name="VDD", source_return=invalid))
        with pytest.raises(ValueError):
            _power_spec(dict(net_name="VDD", loads=[{"return_pad": invalid}]))


def test_adaptive_frequency_grid_recovers_missed_antiresonance():
    board, spec = _board()
    spec.pdn_model = dict(skin=False, proximity=False, mutual=False, loss_tangent=0)
    board.components["C1"].value = "47nF"
    spec.loads[0]["current_a"] = 0.006
    report = compare_pdn(board, board, spec, reparse=False)
    assert report["verified"] and report["frequency_converged"]
    assert not report["meets_target"]
    assert 301 < report["frequency_points"] < 3001
    # Independent direct formula sampled on a 30,001-point log grid.
    jw = 2j * np.pi * np.geomspace(1e5, 1e8, 30001)
    def pair(length):
        return 2 * (track_resistance_ohm(length, 8, 1) + jw * grover_trace_inductance_nh(length, 8) * 1e-9)
    feed = 0.015 + jw * 250e-9 + pair(50)
    capacitor = 0.035 + jw * 0.5e-9 + 1 / (jw * 47e-9)
    z = np.abs(pair(150) + feed * capacitor / (feed + capacitor)) * 1000
    assert z[::100].max() < report["target_mohm"] < z.max()
    assert report["after_peak_mohm"] == pytest.approx(z.max(), rel=1e-4)
    assert report["after"]["peak_freq_hz"] == pytest.approx(abs(jw[z.argmax()]) / (2*np.pi), rel=1e-4)
    log = report["after"]["convergence"]
    assert log["converged"]
    assert all(log["levels"][-1][k] <= limit for k, limit in log["limits"].items())


@pytest.mark.parametrize("limits", [{"max_levels": 1}, {"max_points": 600}, {"max_levels": 0}])
def test_nonconverged_pdn_cannot_publish_pass_or_improvement(limits):
    board, spec = _board()
    report = compare_pdn(board, board, spec, reparse=False, **limits)
    assert not report["verified"] and not report["frequency_converged"] and not report["improved"]
    assert report["reason"] and report["meets_target"] is report["after_peak_mohm"] is None


def test_prediction_grid_includes_band_edges_and_peak_in_display():
    from physpcb.physics.pdn_peec import analyze_pdn_peec

    board, spec = _board()
    report = analyze_pdn_peec(board, net_name=spec.net_name)
    assert len(report.freq_hz) == len(report.z_mag_ohm) == 220
    assert {1e5, 1e8} <= set(report.freq_hz)
    assert report.frequency_convergence["converged"]
    assert report.frequency_convergence["points"] > 301
    assert round(report.max_z_freq_mhz * 1e6, 1) in report.freq_hz
    i = report.freq_hz.index(round(report.max_z_freq_mhz * 1e6, 1))
    assert report.z_mag_ohm[i] == pytest.approx(report.max_z_in_band_ohm, abs=5.01e-6)
    assert "prediction" in report.frequency_convergence["scope"]
