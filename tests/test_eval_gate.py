"""Regression coverage for the deterministic benchmark's CI exit status."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from physpcb.agent import evaluator
from physpcb.cli import main


def _eval_args(tmp_path: Path) -> list[str]:
    return [
        "eval", "--baseline-only", "--strict", "--cases", str(tmp_path / "cases"),
        "--runs", str(tmp_path / "runs"), "--matrix-out", str(tmp_path / "matrix.md"),
    ]


def test_strict_benchmark_fails_empty_cases_even_with_old_pass(tmp_path, capsys):
    registry = tmp_path / "runs_registry.json"
    registry.write_text(
        json.dumps([{"provider_key": "baseline", "status": "PASSED", "total_cases": 5, "passed_cases": 5}]),
        encoding="utf-8",
    )
    (tmp_path / "cases").mkdir()

    assert main(_eval_args(tmp_path)) == 1
    [summary] = json.loads(capsys.readouterr().out)
    assert summary["status"] == "NO_CASES"
    assert summary["total_cases"] == summary["passed_cases"] == 0
    assert json.loads(registry.read_text(encoding="utf-8"))[0]["status"] == "PASSED"


@pytest.mark.parametrize(
    ("scenario", "exit_code", "repair_ok", "drc_status", "file_status"),
    [
        ("offline", 0, True, "not_requested", "matched"),
        ("repair_failed", 1, False, "not_requested", "matched"),
        ("drc_missing", 1, True, "unverified", "matched"),
        ("drc_failed", 1, True, "failed", "matched"),
        ("drc_passed", 0, True, "passed", "matched"),
        ("file_changed", 1, True, "unverified", "mismatch"),
    ],
)
def test_strict_benchmark_verifies_each_axis(
    tmp_path, monkeypatch, capsys, scenario, exit_code, repair_ok, drc_status, file_status
):
    case_dir = tmp_path / "cases" / "sample"
    case_dir.mkdir(parents=True)
    (case_dir / "case_spec.json").write_text(
        json.dumps({"case_id": "sample", "power_spec": {"net_name": "VCC"}}), encoding="utf-8"
    )
    pcb = tmp_path / "final.epcb2"
    original_bytes = b"final saved PCB"
    pcb.write_bytes(b"changed data" if scenario == "file_changed" else original_bytes)
    digest = hashlib.sha256(original_bytes).hexdigest()
    verifies = scenario in {"drc_passed", "file_changed"}
    requested = verifies or scenario in {"drc_missing", "drc_failed"}
    cli_after = None
    if verifies:
        cli_after = {"requested": True, "post_save_verified": True, "verified_epcb2_sha256": digest}
    elif scenario == "drc_failed":
        cli_after = {"requested": True, "drc_state": "failed", "total_drc_errors": 1}
    circuit = SimpleNamespace(
        ir_drop=SimpleNamespace(connectivity_verified=True, max_drop_mv=10.0),
        summary_metrics=lambda: {"dfm_violations": 0, "impedance_violations": 0, "clearance_violations": 0},
    )
    result = SimpleNamespace(
        physical_status="HEALED" if repair_ok else "PARTIAL",
        status="PARTIAL" if not repair_ok or scenario in {"drc_missing", "drc_failed"} else "HEALED",
        elapsed_s=0,
        timeline=[],
        lock_displacement_mm=0,
        cli_before=None,
        cli_after=cli_after,
        cli_drc_verified=verifies,
        epcb2_path=str(pcb),
        before=circuit,
        after=circuit,
        decision_source="deterministic_planner",
        sha256_before=digest,
        sha256_after=digest,
    )
    monkeypatch.setattr(evaluator, "run_healing_loop", lambda *args, **kwargs: result)
    monkeypatch.setattr(evaluator, "generate_html_report", lambda *args: None)

    assert main(_eval_args(tmp_path) + (["--verify-cli"] if requested else [])) == exit_code
    [summary] = json.loads(capsys.readouterr().out)
    [outcome] = summary["outcomes"]
    trace = Path(summary["trace_dir"]) / "sample" / "trace.json"
    for recorded in [outcome, json.loads(trace.read_text(encoding="utf-8"))]:
        assert recorded["repair_contract_passed"] is repair_ok
        assert recorded["official_drc"]["status"] == drc_status
        assert recorded["file_integrity"]["status"] == file_status
        assert recorded["passed"] is (exit_code == 0)
    matrix = (tmp_path / "matrix.md").read_text(encoding="utf-8")
    assert "修复达标" in matrix and "官方 DRC" in matrix and "文件完整性" in matrix


@pytest.mark.parametrize(
    ("verified", "final_density", "extra_finding", "trace_drop_mv", "expected_failure"),
    [
        (True, 110.0, None, 50.0, None),
        (False, 110.0, None, 50.0, "verified FDM solutions"),
        (True, 130.0, None, 50.0, "density reduction 35.0%"),
        (True, 110.0, "POUR_FDM_VOLTAGE_DROP", 50.0, "Expected residual copper pour findings"),
        (True, 110.0, None, 70.0, "electrical and thermal limits"),
    ],
)
def test_expected_partial_pour_requires_verified_improvement_and_known_findings(
    verified, final_density, extra_finding, trace_drop_mv, expected_failure
):
    expected_findings = ["POUR_CURRENT_CROWDING", "POUR_FDM_TEMPERATURE_RISE"]
    findings = expected_findings + ([extra_finding] if extra_finding else [])
    before = SimpleNamespace(
        pour_fdm=SimpleNamespace(verified=True, peak_current_density_a_mm2=200.0),
        summary_metrics=lambda: {},
    )
    after = SimpleNamespace(
        pour_fdm=SimpleNamespace(
            verified=verified,
            peak_current_density_a_mm2=final_density,
            findings=[SimpleNamespace(code=code) for code in findings],
        ),
        ir_drop=SimpleNamespace(connectivity_verified=True, max_drop_mv=trace_drop_mv, max_temp_rise_c=28.0),
        summary_metrics=lambda: {"clearance_violations": 0},
    )
    result = SimpleNamespace(
        before=before,
        after=after,
        status="PARTIAL",
        physical_status="PARTIAL",
        effective_limits={"max_drop_mv": 60.0, "max_temp_rise_c": 30.0},
        lock_displacement_mm=0.0,
    )
    contract = {
        "expect_residual_pour_findings": expected_findings,
        "min_pour_current_density_reduction_pct": 40.0,
    }

    failures = evaluator._check_contract(result, contract)

    if expected_failure is None:
        assert failures == []
    else:
        assert len(failures) == 1
        assert expected_failure in failures[0]
