"""Verify physical hardware calibration against published VNA, FLIR IR, and thermocouple PCB datasets."""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def calib_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "validate_physical_calibration.py"
    spec = spec_from_file_location("validate_physical_calibration", path)
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_physical_hardware_calibration_suite_passes_and_serializes(calib_module):
    report = calib_module.run_all_calibrations()
    assert report["ok"] is True, report
    json.dumps(report, allow_nan=False)

    rf = report["domains"]["rf_microstrip_vna"]
    assert rf["summary"]["within_engineering_bound"] is True
    assert rf["summary"]["max_impedance_error_pct"] < 5.0
    assert rf["summary"]["max_er_eff_error_pct"] < 10.0
    assert rf["summary"]["mean_abs_loss_error_pct"] < 15.0

    flir = report["domains"]["four_layer_ir_thermography"]
    assert flir["summary"]["within_engineering_bound"] is True
    assert flir["summary"]["max_abs_rise_error_pct"] < 15.0
    assert abs(flir["summary"]["linearity_error_pct"]) < 5.0

    tc = report["domains"]["trace_via_thermocouple_and_dc_ir"]
    assert tc["summary"]["within_dc_bound"] is True
    assert tc["summary"]["max_dc_ir_drop_error_pct"] < 5.0
    assert tc["summary"]["all_thermal_predictions_conservative"] is True


def test_calibration_markdown_report_contains_all_published_citations(calib_module):
    report = calib_module.run_all_calibrations()
    md = calib_module.render_markdown(report)
    assert "10.1371/journal.pone.0310237" in md
    assert "ZiadHatab/SMA-PCB-mTRL-kit" in md
    assert "Vias Are Cooler Than We Think" in md
    assert "FLIR T640" in md


def test_calibration_rejects_invalid_zero_or_nan_reference(calib_module):
    with pytest.raises(ValueError):
        calib_module._err_pct(float("nan"), 50.0)
    with pytest.raises(ValueError):
        calib_module._err_pct(50.0, 0.0)
