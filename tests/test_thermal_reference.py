"""Three-dimensional thermal cross-checks must be independent and fail closed."""
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def check():
    path = Path(__file__).resolve().parents[1] / "scripts" / "validate_thermal.py"
    spec = spec_from_file_location("validate_thermal", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_three_dimensional_conduction_reference(check):
    result = check.run_validation()
    assert result["ok"] and result["solver"] == "scikit-fem", result
    assert [case["name"] for case in result["cases"]] == ["uniform_fr4", "patch_fr4", "patch_copper"]
    uniform, patch, copper = result["cases"]
    # Series through-board conduction plus bottom convection is in parallel
    # with convection from the heated surface for the uniform slab.
    flux = 0.1 / 0.02032**2
    top = flux / (14.0 + 1.0 / (1.5e-3 / 0.30 + 1 / 9.0))
    bottom = top / (1 + 9.0 * 1.5e-3 / 0.30)
    for extrapolation in (uniform["actual"], uniform["reference"]):
        for values in extrapolation:
            assert values["top_peak_c"] == pytest.approx(top, rel=1e-8)
            assert values["bottom_mean_c"] == pytest.approx(bottom, rel=1e-8)
    for case in result["cases"]:
        assert case["ok"] and case["max_relative_error_pct"] < 5.0
        assert case["max_refinement_delta_pct"] < 2.0
        assert case["max_energy_error_fraction"] < 1e-7
        assert case["reference"][1]["tetrahedra"] > case["reference"][0]["tetrahedra"]
        assert case["actual"][1]["dofs"] > case["actual"][0]["dofs"]
        assert set(case["relative_errors_pct"]) == {
            "top_mean_c", "top_peak_c", "bottom_mean_c", "bottom_peak_c",
        }
    for solver in ("actual", "reference"):
        assert patch[solver][1]["top_peak_c"] > copper[solver][1]["top_peak_c"] > top
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("issue", ["bottom_peak", "energy", "refinement", "invalid"])
def test_reject_bad_solution_even_with_exact_top_peak(check, issue):
    valid = dict(dofs=12, heat_rejected_w=0.1, top_peak_c=12.0, top_mean_c=11.0,
                 bottom_peak_c=11.0, bottom_mean_c=10.0)
    candidate = [dict(valid), dict(valid)]
    if issue == "bottom_peak":
        for level in candidate:
            level["bottom_peak_c"] *= 1.07
    elif issue == "energy":
        candidate[1]["heat_rejected_w"] *= 1.001
    elif issue == "refinement":
        candidate[0]["bottom_mean_c"] *= 1.03
    else:
        candidate[1]["top_mean_c"] = float("nan")
        with pytest.raises(ValueError):
            check._compare("synthetic", candidate, [valid, valid], 5)
        return
    assert not check._compare("synthetic", candidate, [valid, valid], 5)["ok"]
