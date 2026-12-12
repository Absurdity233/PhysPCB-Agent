"""Rebuild the third-party numerical references as part of the offline suite."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_multiphysics.py"


def test_reference_validation_matches_fem_sheet_and_analytical_barrel(capsys):
    with pytest.raises(SystemExit) as run:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    report = json.loads(capsys.readouterr().out)
    assert run.value.code == 0 and report["ok"], report["cases"]
    assert report["solver"] == "scikit-fem" and report["solver_version"]
    rectangle, neck, barrel = report["cases"]
    for case in (rectangle, neck):
        coarse, fine = case["fem"]
        assert fine["triangles"] > coarse["triangles"]
        assert case["fem_refinement_delta_pct"] < 0.25
        assert fine["current_imbalance_fraction"] < 1e-8
    assert rectangle["reference_mv"] == pytest.approx(rectangle["analytical_mv"], rel=1e-8)
    assert rectangle["actual_mv"] == pytest.approx(rectangle["analytical_mv"], rel=0.02)
    assert neck["actual_mv"] == pytest.approx(neck["reference_mv"], rel=0.05)
    assert neck["actual_mv"] > rectangle["actual_mv"]
    assert barrel["actual_mv"] == pytest.approx(barrel["analytical_mv"], rel=0.001)
    assert all(case["verified"] and case["diagnostics"] for case in report["cases"])


def test_reference_validation_rejects_delta_unverified_and_nonfinite(capsys, monkeypatch):
    from physpcb.physics import multiphysics

    cases = iter([(True, 40), (False, 9.45), (True, float("nan"))])

    def failed_solution(*args, **kwargs):
        verified, drop = next(cases)
        return SimpleNamespace(verified=verified, max_drop_mv=drop, diagnostics={})

    monkeypatch.setattr(multiphysics, "solve_multiphysics", failed_solution)
    with pytest.raises(SystemExit) as run:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    report = json.loads(capsys.readouterr().out)
    assert run.value.code == 1 and not report["ok"]
    assert all(not case["ok"] for case in report["cases"])
    wrong, unverified, nonfinite = report["cases"]
    assert wrong["relative_error_pct"] > wrong["tolerance_pct"]
    assert unverified["relative_error_pct"] < unverified["tolerance_pct"]
    assert nonfinite["actual_mv"] is None and nonfinite["relative_error_pct"] is None
