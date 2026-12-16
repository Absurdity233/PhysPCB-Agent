"""Official repour and post-save replay on an isolated copy of the selected design."""
from __future__ import annotations

from pathlib import Path

from physpcb.agent.delivery_policy import HARD_STOP_FAILURES, evaluate_delivery
from physpcb.agent.runtime import _official_drc_passed
from physpcb.copper import CopperModel
from physpcb.lceda_bridge import LcedaBridge
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager, sha256_file


class _OfficialHardStop(Exception):
    def __init__(self, status: str, failure_kind: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.failure_kind = failure_kind
        self.reason = reason


def _classify_failure(proof: dict, *, passed: bool, reopened: bool) -> tuple[str, str]:
    if not proof.get("files_stable"):
        return "integrity_error", "Project files changed during official verification"
    if not proof.get("format_valid"):
        return "integrity_error", "Saved PCB failed official format validation"
    rebuild = proof.get("rebuild") or {}
    reopen = proof.get("reopen") or {}
    rebuild_complete = (
        rebuild.get("cli_connected") is True
        and rebuild.get("drc_state") in ("passed", "failed")
        and type(rebuild.get("failed_items")) is int
        and rebuild.get("failed_items") == 0
        and type(rebuild.get("total_drc_errors")) is int
    )
    reopen_complete = (
        reopen.get("cli_connected") is True
        and reopen.get("drc_state") in ("passed", "failed")
        and type(reopen.get("failed_items")) is int
        and reopen.get("failed_items") == 0
        and type(reopen.get("total_drc_errors")) is int
    )
    if not (rebuild_complete and reopen_complete):
        return "drc_incomplete", "Official DRC did not complete cleanly"
    if not passed:
        if rebuild.get("drc_state") == "failed" and rebuild.get("total_drc_errors", 0) > 0:
            return "candidate_drc_failed", (
                f"Official DRC reported {rebuild['total_drc_errors']} error(s) on candidate"
            )
        return "drc_incomplete", "Official DRC did not report a passing rebuild check"
    if not reopened:
        return "reopen_inconsistent", "Official DRC passed after rebuild but failed after reopening the saved PCB"
    if not proof.get("delivery", {}).get("offline_passed"):
        return "post_save_physics_failed", "Post-save physics or delivery gates failed"
    return "integrity_error", "Official DRC, format or post-save physics failed"


def verify_optimization(best, checkpoint, config, bridge, replay, base, selected, *, stage_dir: Path | None = None):
    from physpcb.agent.optimizer import _hashes, _require_locks
    bridge = bridge or LcedaBridge()
    uuid = config.pcb_uuid
    proof = dict(
        status="unverified",
        requested=True,
        pcb_uuid=uuid,
        post_save_verified=False,
        original_candidate_sha256=sha256_file(best.epcb2_path),
        failure_kind=None,
        retryable=False,
        hard_stop=False,
    )
    if not getattr(bridge, "available", False):
        proof.update(
            reason="Official CLI unavailable",
            failure_kind="tool_unavailable",
            retryable=False,
            hard_stop=True,
        )
        return proof, None
    target_dir = Path(stage_dir) if stage_dir is not None else best.project_dir.parent / "official_saved"
    try:
        # Keep the pre-save and saved trees distinct even when the editor rewrites multiple files.
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        stage = HardwareTransactionManager.create_sandbox(
            best.project_dir, target_dir, lock=config.lock, pcb_uuid=uuid,
        )

        def check(rebuild: bool) -> bool:
            response = bridge.verify_and_render_with_cli(
                stage.project_dir,
                expected_pcb_uuid=uuid,
                rebuild_pour=rebuild,
                save_after_rebuild=rebuild,
                headless=True,
            )
            proof["rebuild" if rebuild else "reopen"] = {
                key: response.get(key)
                for key in (
                    "pcb_uuid", "cli_connected", "passed_all", "drc_state", "total_drc_errors",
                    "failed_items", "physical_drc_errors", "poured_groups", "groups", "reason",
                )
            }
            if response.get("cli_connected") is not True or not response.get("pcb_uuid"):
                raise _OfficialHardStop(
                    "unverified",
                    "tool_unavailable",
                    response.get("reason") or "Official CLI session unavailable",
                )
            if response.get("pcb_uuid") != uuid:
                raise _OfficialHardStop(
                    "failed",
                    "uuid_mismatch",
                    response.get("reason") or f"Official board UUID mismatch: expected {uuid}, got {response.get('pcb_uuid')}",
                )
            return _official_drc_passed(response, uuid)

        passed = check(True)
        if type(proof["rebuild"]["poured_groups"]) is not int or proof["rebuild"]["poured_groups"] < 0:
            raise _OfficialHardStop("failed", "integrity_error", "Missing copper rebuild evidence")
        board = stage.refresh()
        if (
            board.pcb_doc_uuid != uuid
            or stage.epcb2_path.relative_to(stage.project_dir) != best.epcb2_path.relative_to(best.project_dir)
        ):
            raise _OfficialHardStop("failed", "uuid_mismatch", "Official save changed PCB identity")
        try:
            _require_locks(stage, checkpoint)
        except ValueError as exc:
            raise _OfficialHardStop("failed", "integrity_error", str(exc)) from exc
        hashes = _hashes(stage.project_dir)
        proof["saved_sha256"] = sha256_file(stage.epcb2_path)
        proof["format_valid"] = bool(bridge.validate_file(stage.epcb2_path, lenient=True).ok)
        assessment, pdn = replay(board)
        geometry = CopperModel(board)
        topology = compare_topology(base.models[0], geometry).summary()
        if not compare_topology(selected.models[0], geometry).preserved:
            topology["preserved"] = False
        proof.update(
            verified_corners=assessment.data["corners"],
            design_limits=assessment.data.get("design_limits"),
            uncertainty=assessment.data["uncertainty"],
            pdn_corners=pdn.get("corners", []),
            reasons=assessment.data["reasons"],
            topology=topology,
        )
        required = config.optimization.require_pdn or bool(pdn.get("corners"))
        proof["delivery"] = evaluate_delivery(assessment.data, pdn=pdn, require_pdn=required, topology=topology)
        reopened = check(False)
        final_files = _hashes(stage.project_dir)
        proof["changed_files"] = sorted(
            k for k in set(hashes) | set(final_files) if hashes.get(k) != final_files.get(k)
        )
        proof["files_stable"] = not proof["changed_files"]
        proof["drc_passed"] = passed and reopened
        proof["delivery"]["official_drc"] = "passed" if proof["drc_passed"] else "failed"
        if not (reopened and passed and proof["format_valid"] and proof["files_stable"] and proof["delivery"]["offline_passed"]):
            failure_kind, reason = _classify_failure(proof, passed=passed, reopened=reopened)
            proof.update(
                status="failed",
                reason=reason,
                failure_kind=failure_kind,
                retryable=(failure_kind == "candidate_drc_failed"),
                hard_stop=(failure_kind in HARD_STOP_FAILURES),
            )
            return proof, None
        proof.update(
            status="passed",
            post_save_verified=True,
            verified_epcb2_sha256=proof["saved_sha256"],
            failure_kind=None,
            retryable=False,
            hard_stop=False,
        )
        return proof, (assessment, pdn, stage)
    except _OfficialHardStop as exc:
        proof.update(
            status=exc.status,
            reason=exc.reason,
            failure_kind=exc.failure_kind,
            retryable=False,
            hard_stop=True,
        )
        return proof, None
    except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
        proof.update(
            status="failed",
            reason=str(exc),
            failure_kind="integrity_error",
            retryable=False,
            hard_stop=True,
        )
        return proof, None
