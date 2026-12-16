from dataclasses import replace
from pathlib import Path

import pytest

from physpcb.agent.delivery_policy import evaluate_delivery, first_failure_code, is_offline_compliant
from physpcb.agent.design_limits import apply_design_limits, validate_design_limits
from physpcb.project_config import load_project_config


ROOT = Path(__file__).resolve().parents[1]


def _row():
    corners = [
        dict(name="nominal", verified=True, drop_mv=50.0, temp_c=20.0,
             pdn_verified=True, pdn_ratio=0.8),
        dict(name="peak", verified=True, drop_mv=58.0, temp_c=27.0,
             pdn_verified=True, pdn_ratio=0.9),
    ]
    return dict(corners=corners, disturbance=dict(changed_copper_mm2=45.0, via_changes=8))


def test_design_limit_schema_rejects_unknown_boolean_nonfinite_and_unbounded_margin():
    for value in (
        {"unknown": 1},
        {"drop_headroom_pct": True},
        {"thermal_headroom_pct": float("nan")},
        {"pdn_headroom_pct": 100},
        {"max_via_changes": 1.5},
    ):
        with pytest.raises(ValueError):
            validate_design_limits(value)


def test_engineering_margins_use_worst_verified_corner_and_physical_budget(monkeypatch):
    monkeypatch.setattr("physpcb.agent.design_limits.measure", lambda before, after: {
        "changed_copper_mm2": 45., "via_changes": 8, "cost": 53.
    })
    config = load_project_config(
        ROOT / "cases/case3_narrow_corridor_rollback/project",
        ROOT / "docs/physpcb.case3.json",
    )
    options = replace(config.optimization, design_limits={
        "drop_headroom_pct": 2,
        "thermal_headroom_pct": 5,
        "pdn_headroom_pct": 5,
        "max_changed_copper_mm2": 50,
        "max_via_changes": 8,
    })
    bounded = replace(config, optimization=options)
    row = _row()
    actual = apply_design_limits(row, bounded, None, None)
    assert actual["passed"]
    assert actual["checks"]["drop_headroom_pct"]["actual"] == 58.0
    assert actual["checks"]["drop_headroom_pct"]["limit"] == 58.8
    assert actual["checks"]["pdn_headroom_pct"]["actual"] == 0.9
    assert evaluate_delivery(dict(
        eligible=True, fidelity="full", file_verified=True, topology_preserved=True,
        objectives={"drop_mv": 58., "temp_c": 27.},
        corners=[dict(verified=True, within_limits=True, element_violations=[],
                      dfm=0, impedance=0, return_path_violations=0)],
        design_limits=actual,
    ))["offline_passed"]
    assert first_failure_code({"design_limits": {"failed": ["max_via_changes"]}}) == "design_limits"


def test_missing_corner_result_and_exceeded_design_budget_fail_closed(monkeypatch):
    monkeypatch.setattr("physpcb.agent.design_limits.measure", lambda before, after: {
        "changed_copper_mm2": 45., "via_changes": 8, "cost": 53.
    })
    config = load_project_config(
        ROOT / "cases/case3_narrow_corridor_rollback/project",
        ROOT / "docs/physpcb.case3.json",
    )
    bounded = replace(config, optimization=replace(config.optimization, design_limits={
        "drop_headroom_pct": 5,
        "max_changed_copper_mm2": 40,
        "max_via_changes": 4,
    }))
    row = _row()
    row["corners"][0]["verified"] = False
    limits = apply_design_limits(row, bounded, None, None)
    assert not limits["passed"]
    assert limits["checks"]["drop_headroom_pct"]["verified"] is False
    assert "max_changed_copper_mm2" in limits["failed"]
    assert "max_via_changes" in limits["failed"]


def test_failed_design_limit_excludes_candidate_from_every_delivery_queue():
    row = dict(
        eligible=True, file_verified=True, fidelity="full", topology_preserved=True,
        objectives={"drop_mv": 40., "temp_c": 20.},
        corners=[dict(verified=True, within_limits=True, element_violations=[],
                      dfm=0, impedance=0, return_path_violations=0)],
        design_limits={"passed": False, "failed": ["max_via_changes"]},
    )
    assert evaluate_delivery(row)["checks"]["design_limits"] is False
    assert not is_offline_compliant(row)


def test_zero_copper_budget_rolls_back_before_full_solve_and_prevents_submission(tmp_path):
    from physpcb.agent.optimizer import _hashes, optimize_project
    project = ROOT / "cases/case3_narrow_corridor_rollback/project"
    config = load_project_config(project, ROOT / "docs/physpcb.seed_case3.json")
    bounded = replace(config, optimization=replace(
        config.optimization, design_limits={"max_changed_copper_mm2": 0, "max_via_changes": 0}))
    before = _hashes(project)
    result = optimize_project(project, tmp_path / "zero", bounded, autonomous=True, bridge=object())
    assert result["decision"]["outcome"] == "REFUSED"
    assert not result["delivery"]["signed_off"]
    assert result["official"]["failure_kind"] == "no_compliant_candidate"
    assert result["original_sha256"] == result["best_sha256"]
    blocked = [c for c in result["candidates"] if c.get("design_limits", {}).get("failed")]
    assert blocked and all(c["rolled_back"] and "corners" not in c for c in blocked)
    assert _hashes(project) == before


def test_official_save_crosses_via_budget_despite_passing_drc(tmp_path):
    from physpcb.agent.optimizer import _hashes, optimize_project
    from physpcb.tx_engine import HardwareTransactionManager, make_via_payload
    from test_robust_delivery import Editor

    project = ROOT / "cases/case3_narrow_corridor_rollback/project"
    config = load_project_config(project, ROOT / "docs/physpcb.seed_case3.json")
    bounded = replace(config, optimization=replace(config.optimization, design_limits={"max_via_changes": 8}))

    class ExtraVias(Editor):
        def verify_and_render_with_cli(self, path, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs):
            if rebuild_pour:
                # The editor receives a protected copy, distinct from the original and the trial.
                tx = HardwareTransactionManager(path, pcb_uuid=expected_pcb_uuid, lock=config.lock)
                checkpoint = tx.begin("simulate-editor-save")
                tx.append_records([("VIA", f"editor-{n}", make_via_payload(
                    net_name="GND", center_x=300 + 50*n, center_y=150)) for n in range(9)])
                assert tx.verify_lock_integrity(checkpoint)[:2] == (True, 0.0)
            return super().verify_and_render_with_cli(
                path, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs)

    before = _hashes(project)
    editor = ExtraVias(None)
    result = optimize_project(project, tmp_path / "out", bounded, autonomous=True, bridge=editor)
    assert editor.calls == [True, False]
    assert result["design_limits"]["passed"] and result["delivery"]["offline_passed"]
    proof = result["official"]
    assert proof["drc_passed"] and proof["failure_kind"] == "post_save_physics_failed"
    assert proof["design_limits"]["failed"] == ["max_via_changes"]
    assert proof["delivery"]["checks"]["design_limits"] is False
    assert not result["delivery"]["signed_off"]
    assert _hashes(project) == before
