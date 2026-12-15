"""Day 2 acceptance tests: unified selection/refusal/sign-off policy, residual return-path blocking,
bounded official DRC fallback to compliant alternate, and immediate hard-stop guards."""
from __future__ import annotations

from dataclasses import replace
import io
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from physpcb import web_ui
from physpcb.agent.delivery_policy import evaluate_delivery, is_offline_compliant
from physpcb.agent.disturbance import compliant, select
from physpcb.agent.optimizer import _hashes, _rank, optimize_project
from physpcb.models import ConstraintLock, LAYER_BOTTOM, LAYER_TOP, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.corners import SearchOptions
from physpcb.project_config import ProjectConfig, load_project_config
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, sha256_file

ROOT = Path(__file__).resolve().parents[1]
CASE3_PROJECT = ROOT / "cases" / "case3_narrow_corridor_rollback" / "project"
CASE3_CONFIG = ROOT / "docs" / "physpcb.case3.json"
OFFICIAL_EXAMPLE = ROOT / "tests" / "fixtures" / "official_example"


def _make_clean_board_with_return_violation(dest: Path, *, kind: str) -> tuple[Path, str]:
    """Build a self-contained board where electrical/DFM pass or are repairable, but a
    pre-existing critical return-path violation exists (SPLIT_PLANE_CROSSING or GND_FLOATING_ISLAND)."""
    tx = HardwareTransactionManager.create_sandbox(OFFICIAL_EXAMPLE, dest)
    deletes = [("LINE", tid, None) for tid in list(tx.project.tracks)]
    if deletes:
        tx.append_records(deletes)
    # Clean wide VBUS_PWR trace on L1 at y=860 (no IR/thermal violation at 1A!)
    recs = [
        ("LINE", "pwr_ok", make_line_payload(
            net_name="VBUS_PWR", layer_id=LAYER_TOP,
            start_x=150.0, start_y=860.0, end_x=1050.0, end_y=860.0, width=40.0,
        )),
    ]
    if kind == "SPLIT_PLANE_CROSSING":
        # Critical high-speed signal on L1 crossing a 160 mil split slot in L2 GND plane (x=450..610)
        recs.append(("LINE", "sig_clk", make_line_payload(
            net_name="USB_CLK", layer_id=LAYER_TOP,
            start_x=250.0, start_y=790.0, end_x=850.0, end_y=790.0, width=8.0,
        )))
    tx.append_records(recs)
    from physpcb.operators import op_fix_silkscreen_and_dfm
    op_fix_silkscreen_and_dfm(tx, min_edge_clearance_mil=12.0)

    # Stamp clean POURED copper inside board outline (0..1475, 0..940) and clear of pads.
    pour_ids = sorted(tx.project.pours)
    l1_pour = next(pid for pid in pour_ids if tx.project.pours[pid].layer_id == LAYER_TOP)
    l2_pour = next(pid for pid in pour_ids if tx.project.pours[pid].layer_id == LAYER_BOTTOM)
    if kind == "SPLIT_PLANE_CROSSING":
        # L2 has two GND halves separated by a split slot at x=450..610 right under USB_CLK (y=790)
        tx.append_records([
            ("POURED", json.dumps(["POURED", l1_pour], separators=(",", ":")), {"pourFill": [
                {"id": "l1_strip", "fill": True, "path": [["R", 15, 92.5, 110, 1.5]]},
            ]}),
            ("POURED", json.dumps(["POURED", l2_pour], separators=(",", ":")), {"pourFill": [
                {"id": "l2_left", "fill": True, "path": [["R", 15, 83, 30, 10]]},
                {"id": "l2_right", "fill": True, "path": [["R", 61, 83, 45, 10]]},
            ]}),
        ])
    else:
        # GND_FLOATING_ISLAND: two >= 15 mm^2 GND pours (L1 main + L2 isolated island) with no connecting via
        tx.append_records([
            ("POURED", json.dumps(["POURED", l1_pour], separators=(",", ":")), {"pourFill": [
                {"id": "l1_main", "fill": True, "path": [["R", 15, 92.5, 110, 4.5]]},
            ]}),
            ("POURED", json.dumps(["POURED", l2_pour], separators=(",", ":")), {"pourFill": [
                {"id": "l2_island", "fill": True, "path": [["R", 15, 83, 60, 12]]},
            ]}),
        ])
    tx.refresh(force=True)
    return dest, tx.project.pcb_doc_uuid


class _PassingBridge:
    available = True

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=True)

    def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs):
        return {
            "pcb_uuid": expected_pcb_uuid,
            "cli_connected": True,
            "passed_all": True,
            "drc_state": "passed",
            "total_drc_errors": 0,
            "failed_items": 0,
            "physical_drc_errors": 0,
            "poured_groups": 2 if rebuild_pour else None,
        }


def test_unified_policy_rules_agree_across_selection_refusal_and_delivery() -> None:
    def row(key: str, cost: float, drop: float, ret_viol: int = 0) -> dict:
        return {
            "id": key,
            "disturbance": {"cost": cost},
            "objectives": {"drop_mv": drop, "temp_c": 5.0, "dfm": 0, "edits": 1, "return_path": ret_viol},
            "eligible": True,
            "file_verified": True,
            "fidelity": "full",
            "edits": 1,
            "reasons": [],
            "topology_preserved": True,
            "corners": [{
                "name": "nominal",
                "verified": True,
                "within_limits": drop <= 50.0,
                "dfm": 0,
                "impedance": 0,
                "element_violations": [],
                "return_path_violations": ret_viol,
            }],
        }

    spec = PowerSpec("V", max_drop_mv=50.0, max_temp_rise_c=25.0)
    orig = row("original", 0.0, 60.0, ret_viol=1)
    bad_ret = row("c01", 2.0, 20.0, ret_viol=1)
    good = row("c02", 6.0, 35.0, ret_viol=0)

    # All gates agree: residual required return-path violation blocks compliance, selection, and delivery.
    assert compliant(bad_ret) is False
    assert is_offline_compliant(bad_ret, require_file_verified=False) is False
    assert evaluate_delivery(bad_ret)["offline_passed"] is False
    assert "return_path" in evaluate_delivery(bad_ret)["failed"]

    assert compliant(good) is True
    assert evaluate_delivery(good)["offline_passed"] is True
    assert _rank(good, spec) < _rank(bad_ret, spec)

    chosen, decision = select([orig, bad_ret, good], orig, spec)
    assert chosen is good and decision["outcome"] == "REPAIRED"

    # When no candidate clears the residual return-path violation, autonomous mode refuses with advice.
    refused, refusal = select([orig, bad_ret], orig, spec)
    assert refused is orig and refusal["outcome"] == "REFUSED"
    assert any("回流" in tip for tip in refusal["advice"])


@pytest.mark.parametrize("kind", ["SPLIT_PLANE_CROSSING", "GND_FLOATING_ISLAND"])
def test_residual_critical_return_violation_blocks_release(tmp_path: Path, kind: str) -> None:
    """Pre-existing SPLIT_PLANE_CROSSING / GND_FLOATING_ISLAND must block selection & sign-off."""
    src, uuid = _make_clean_board_with_return_violation(tmp_path / f"board_{kind}", kind=kind)
    cfg = ProjectConfig(
        path=tmp_path / "cfg.json",
        pcb_uuid=uuid,
        stackup_code="JLC04161H-7628",
        power_spec=PowerSpec(
            net_name="VBUS_PWR",
            source_xy=(150.0, 860.0),
            source_layer_id=LAYER_TOP,
            loads=[{"xy": (1050.0, 860.0), "layer_id": LAYER_TOP, "current_a": 1.0}],
            nominal_voltage_v=12.0,
            max_drop_mv=60.0,
            max_temp_rise_c=25.0,
            thermal_model={"ambient_c": 25.0},
        ),
        # Forbid layer changes so stitching vias cannot be placed -> violation stays residual!
        lock=ConstraintLock(locked_designators=["C1", "R1"], forbid_layer_change=True),
        thresholds={"min_clearance_mil": 5.0, "min_edge_clearance_mil": 12.0, "impedance_tolerance_pct": 10.0},
        optimization=SearchOptions.parse({
            "workers": 1,
            "max_candidates": 2,
            "max_rounds": 1,
            "corners": [],
        }),
    )

    # 1. Autonomous mode must REFUSE and never sign off
    auto = optimize_project(
        src, tmp_path / f"auto_{kind}", cfg, verify_cli=True, bridge=_PassingBridge(), autonomous=True,
    )
    assert auto["decision"]["outcome"] == "REFUSED"
    assert auto["delivery"]["checks"]["return_path"] is False
    assert "return_path" in auto["delivery"]["failed"]
    assert auto["delivery"]["offline_passed"] is False
    assert auto["delivery"]["signed_off"] is False
    html = Path(auto["report_path"]).read_text(encoding="utf-8")
    assert "回流路径未通过" in html and kind in html

    # 2. Non-autonomous mode must ALSO block offline_passed & signed_off even if mock DRC passes
    plain = optimize_project(
        src, tmp_path / f"plain_{kind}", cfg, verify_cli=True, bridge=_PassingBridge(), autonomous=False,
    )
    assert plain["delivery"]["checks"]["return_path"] is False
    assert "return_path" in plain["delivery"]["failed"]
    assert plain["delivery"]["offline_passed"] is False
    assert plain["delivery"]["signed_off"] is False


def test_configured_required_return_check_blocks_case3_residual_gnd_unverified(tmp_path: Path) -> None:
    """When project config explicitly requires GND_GEOMETRY_UNVERIFIED, residual violations block release."""
    cfg = load_project_config(CASE3_PROJECT, CASE3_CONFIG)
    cfg.optimization = replace(
        cfg.optimization,
        max_candidates=2,
        max_rounds=1,
        required_return_checks=("SPLIT_PLANE_CROSSING", "GND_FLOATING_ISLAND", "GND_GEOMETRY_UNVERIFIED"),
    )
    res = optimize_project(
        CASE3_PROJECT, tmp_path / "out_req_gnd", cfg, verify_cli=True, bridge=_PassingBridge(), autonomous=True,
    )
    assert res["decision"]["outcome"] == "REFUSED"
    assert res["delivery"]["checks"]["return_path"] is False
    assert "return_path" in res["delivery"]["failed"]
    assert res["delivery"]["offline_passed"] is False
    assert res["delivery"]["signed_off"] is False


class _FallbackBridge:
    """Fails primary attempt with candidate-specific DRC errors, then passes alternate attempt."""

    available = True

    def __init__(self, *, fail_attempts: int = 1, stamp_tag: bool = True) -> None:
        self.fail_attempts = fail_attempts
        self.stamp_tag = stamp_tag
        self.calls: list[tuple[str, bool]] = []
        self._attempt_dirs: list[str] = []

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=True)

    def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs):
        project_dir = Path(project_dir)
        assert save_after_rebuild == rebuild_pour
        if project_dir.name not in self._attempt_dirs:
            self._attempt_dirs.append(project_dir.name)
        attempt_no = self._attempt_dirs.index(project_dir.name) + 1
        self.calls.append((project_dir.name, bool(rebuild_pour)))
        fail = attempt_no <= self.fail_attempts
        if rebuild_pour and not fail and self.stamp_tag:
            # Simulate editor save touching a harmless comment/trailing whitespace or leaving epcb2 valid:
            # append a valid non-conflicting same-net line update or leave intact (already distinct candidate SHA!).
            pass
        return {
            "pcb_uuid": expected_pcb_uuid,
            "cli_connected": True,
            "passed_all": not fail,
            "drc_state": "failed" if fail else "passed",
            "total_drc_errors": 2 if fail else 0,
            "failed_items": 0,
            "physical_drc_errors": 2 if fail else 0,
            "poured_groups": 2 if rebuild_pour else None,
        }


@pytest.mark.parametrize("autonomous", [True, False])
def test_primary_drc_failure_falls_back_to_compliant_alternate_and_binds_report(tmp_path: Path, autonomous: bool) -> None:
    """When primary fails candidate DRC, verify 1 compliant alternate, record both attempts,
    and bind all report/delivery/ZIP fingerprints to the actually delivered alternate."""
    cfg = load_project_config(CASE3_PROJECT, CASE3_CONFIG)
    cfg.optimization = replace(
        cfg.optimization,
        workers=1,
        max_candidates=6,
        max_rounds=2,
        official_verify_budget=2,
        exploration={"method": "hybrid", "seed": 15} if autonomous else {},
    )
    src_hashes = _hashes(CASE3_PROJECT.resolve())
    bridge = _FallbackBridge(fail_attempts=1)
    run_dir = tmp_path / f"opt_fallback_{int(autonomous)}"
    res = optimize_project(
        CASE3_PROJECT, run_dir, cfg, verify_cli=True, bridge=bridge, autonomous=autonomous,
    )

    assert _hashes(CASE3_PROJECT.resolve()) == src_hashes
    assert res["delivery"]["signed_off"] is True, res["official"]
    assert res["delivery"]["offline_passed"] is True
    assert res["official"]["status"] == "passed"
    assert res["official"]["post_save_verified"] is True
    assert res["official"]["fallback_used"] is True
    assert res["official"]["stopped_early"] is False
    assert len(res["official"]["attempts"]) == 2

    first, second = res["official"]["attempts"]
    assert first["attempt"] == 1 and first["role"] == "primary"
    assert first["status"] == "failed" and first["failure_kind"] == "candidate_drc_failed"
    assert first["retryable"] is True and first["rebuild"]["total_drc_errors"] == 2
    assert second["attempt"] == 2 and second["role"] == "fallback"
    assert second["status"] == "passed" and second["failure_kind"] is None
    assert second["rebuild"]["total_drc_errors"] == 0 and second["reopen"]["total_drc_errors"] == 0
    assert first["candidate"] != second["candidate"]

    # Delivered report, JSON, disk file, and ZIP must all bind strictly to the winning alternate.
    assert res["selected"] == second["candidate"] == res["official"]["delivered_candidate"]
    assert res["official"]["primary_candidate"] == first["candidate"]
    best_dir = Path(res["best_project"])
    assert best_dir == run_dir / "official_saved"
    delivered_pcb = parse_epcb2(best_dir, pcb_uuid=cfg.pcb_uuid)
    assert delivered_pcb.pcb_doc_uuid == res["pcb_uuid"] == cfg.pcb_uuid
    assert sha256_file(delivered_pcb.epcb2_path) == res["best_sha256"] == second["verified_epcb2_sha256"]
    assert res["best_sha256"] != first["original_candidate_sha256"]
    assert _hashes(best_dir) == res["best_files"]

    html = Path(res["report_path"]).read_text(encoding="utf-8")
    for token in ("官方复验记录", "第 1 次（首选）", "第 2 次（备选）",
                  first["candidate"], second["candidate"], res["best_sha256"], "官方保存复验通过"):
        assert token in html

    if autonomous:
        assert res["decision"]["primary_candidate"] == first["candidate"]
        assert res["decision"]["delivered_candidate"] == second["candidate"]
        assert res["decision"]["fallback_used"] is True

    # Delivery ZIP must bundle the delivered official_saved alternate matching best_sha256.
    with ZipFile(io.BytesIO(web_ui.build_delivery_zip_bytes(run_dir))) as zf:
        epcb_entries = [n for n in zf.namelist() if n.endswith(".epcb2")]
        assert len(epcb_entries) == 1 and epcb_entries[0].startswith("official_saved/")
        import hashlib
        assert hashlib.sha256(zf.read(epcb_entries[0])).hexdigest() == res["best_sha256"]


class _HardStopBridge:
    def __init__(self, fault: str) -> None:
        self.fault = fault
        self.available = fault != "tool_unavailable_init"
        self.calls: list[tuple[str, bool]] = []

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=(self.fault != "format_invalid"))

    def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, save_after_rebuild, **kwargs):
        project_dir = Path(project_dir)
        self.calls.append((project_dir.name, bool(rebuild_pour)))
        if self.fault == "tool_disconnected":
            return {"cli_connected": False, "pcb_uuid": expected_pcb_uuid, "passed_all": False, "reason": "CLI offline"}
        if self.fault == "uuid_mismatch_rebuild" and rebuild_pour:
            return {"cli_connected": True, "pcb_uuid": "wrong-uuid", "passed_all": True, "drc_state": "passed",
                    "total_drc_errors": 0, "failed_items": 0, "poured_groups": 2}
        if self.fault == "uuid_mismatch_reopen" and not rebuild_pour:
            return {"cli_connected": True, "pcb_uuid": "wrong-uuid", "passed_all": True, "drc_state": "passed",
                    "total_drc_errors": 0, "failed_items": 0}
        if self.fault == "files_mutated_on_reopen" and not rebuild_pour:
            epcb = parse_epcb2(project_dir, pcb_uuid=expected_pcb_uuid).epcb2_path
            with Path(epcb).open("ab") as fh:
                fh.write(b"\n")
        if self.fault == "drc_incomplete":
            return {"cli_connected": True, "pcb_uuid": expected_pcb_uuid, "passed_all": False,
                    "drc_state": "incomplete", "total_drc_errors": 0, "failed_items": 1, "poured_groups": 2}
        if self.fault == "reopen_inconsistent" and not rebuild_pour:
            return {"cli_connected": True, "pcb_uuid": expected_pcb_uuid, "passed_all": False,
                    "drc_state": "failed", "total_drc_errors": 1, "failed_items": 0}
        return {
            "cli_connected": True,
            "pcb_uuid": expected_pcb_uuid,
            "passed_all": True,
            "drc_state": "passed",
            "total_drc_errors": 0,
            "failed_items": 0,
            "physical_drc_errors": 0,
            "poured_groups": 2 if rebuild_pour else None,
        }


@pytest.mark.parametrize(
    "fault, expected_kind",
    [
        ("tool_unavailable_init", "tool_unavailable"),
        ("tool_disconnected", "tool_unavailable"),
        ("uuid_mismatch_rebuild", "uuid_mismatch"),
        ("uuid_mismatch_reopen", "uuid_mismatch"),
        ("files_mutated_on_reopen", "integrity_error"),
        ("format_invalid", "integrity_error"),
        ("drc_incomplete", "drc_incomplete"),
        ("reopen_inconsistent", "reopen_inconsistent"),
    ],
)
def test_hard_stop_immediately_blocks_fallback_on_tool_uuid_or_integrity_errors(
    tmp_path: Path, fault: str, expected_kind: str,
) -> None:
    """Tool unavailability, UUID mismatch, or integrity errors must stop immediately without retrying alternates."""
    cfg = load_project_config(CASE3_PROJECT, CASE3_CONFIG)
    cfg.optimization = replace(cfg.optimization, workers=1, max_candidates=6, max_rounds=2, official_verify_budget=2)
    src_hashes = _hashes(CASE3_PROJECT.resolve())
    bridge = _HardStopBridge(fault)
    res = optimize_project(CASE3_PROJECT, tmp_path / f"stop_{fault}", cfg, verify_cli=True, bridge=bridge)

    assert _hashes(CASE3_PROJECT.resolve()) == src_hashes
    assert res["delivery"]["signed_off"] is False
    assert res["official"]["failure_kind"] == expected_kind
    assert res["official"]["hard_stop"] is True
    assert res["official"]["retryable"] is False
    assert res["official"]["delivered_candidate"] is None
    # Must NEVER attempt a second candidate even though official_verify_budget=2 and alternates exist!
    assert len(res["official"]["attempts"]) == 1
    assert res["official"]["stopped_early"] is True


def test_budget_one_stops_after_single_candidate_drc_failure(tmp_path: Path) -> None:
    cfg = load_project_config(CASE3_PROJECT, CASE3_CONFIG)
    cfg.optimization = replace(cfg.optimization, workers=1, max_candidates=6, max_rounds=2, official_verify_budget=1)
    bridge = _FallbackBridge(fail_attempts=1)
    res = optimize_project(CASE3_PROJECT, tmp_path / "budget1", cfg, verify_cli=True, bridge=bridge)
    assert res["delivery"]["signed_off"] is False
    assert res["official"]["failure_kind"] == "candidate_drc_failed"
    assert len(res["official"]["attempts"]) == 1
    assert len(bridge.calls) == 2  # single attempt: rebuild + reopen only


@pytest.mark.parametrize(
    "bad",
    [
        {"official_verify_budget": 0},
        {"official_verify_budget": 5},
        {"official_verify_budget": True},
        {"required_return_checks": "SPLIT_PLANE_CROSSING"},
        {"required_return_checks": ["UNKNOWN_RETURN_CHECK"]},
    ],
)
def test_invalid_policy_and_budget_settings_rejected(bad: dict) -> None:
    with pytest.raises(ValueError):
        SearchOptions.parse(bad)
