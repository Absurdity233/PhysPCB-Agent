"""Independent ngspice AC reference and fail-closed handling of missing evidence."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


@pytest.fixture
def validation():
    script = Path(__file__).resolve().parents[1] / "scripts" / "validate_spice.py"
    spec = spec_from_file_location("validate_spice", script)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ngspice_ac_equivalence(validation):
    if not validation._find_ngspice():
        pytest.skip("ngspice console executable not installed")
    result = validation.run_validation()
    assert result["available"] and result["ok"], result
    assert result["solver"] == "ngspice" and result["solver_version"]
    assert [case["name"] for case in result["cases"]] == ["nominal", "derated", "coupled"]
    nominal, derated, coupled = result["cases"]
    for case in result["cases"]:
        assert case["points"] == 3001 and case["ok"]
        assert case["max_relative_error_pct"] <= case["tolerance_pct"] == 0.001
        assert case["reference_peak_hz"] == case["actual_peak_hz"]
        assert case["reference_peak_mohm"] == pytest.approx(case["actual_peak_mohm"], rel=1e-5)
    assert derated["actual_peak_hz"] > nominal["actual_peak_hz"]
    assert "C1 c gdec 63n" in derated["netlist"]
    assert coupled["netlist"].count("\nK") == 6
    assert abs(coupled["actual_peak_mohm"] - nominal["actual_peak_mohm"]) > 1.0
    json.dumps(result, allow_nan=False)


def test_missing_engine_does_not_claim_validation(validation, tmp_path, monkeypatch):
    monkeypatch.setenv("PHYSPCB_NGSPICE", str(tmp_path / "unavailable"))
    result = validation.run_validation()
    assert not result["ok"] and not result["available"] and not result["cases"]
    assert "ngspice" in result["reason"]


def test_truncated_ngspice_output_is_rejected(validation, monkeypatch):
    def incomplete(args, **options):
        (options["cwd"] / "port.dat").write_text("1e5 5\n1e8 9\n", encoding="ascii")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(validation.subprocess, "run", incomplete)
    with pytest.raises(ValueError, match="frequency grid"):
        validation._reference("ngspice", validation._deck("nominal"))


def test_one_bad_frequency_fails_even_when_peak_is_correct(validation, monkeypatch):
    hz = np.array([1e5, 1e6, 1e7])
    ref = np.array([10.0, 50.0, 1.0])
    monkeypatch.setattr(validation, "_reference", lambda *args: (hz, ref))
    monkeypatch.setattr(validation, "_assemble", lambda *args: (
        lambda f: np.array([10.01 if f == hz[0] else ref[hz == f][0]]), {}))
    case = validation._compare("nominal", "ngspice")
    assert not case["ok"]
    assert case["actual_peak_mohm"] == case["reference_peak_mohm"]
    assert case["worst_frequency_hz"] == hz[0]
    assert case["max_relative_error_pct"] == pytest.approx(0.1)
