"""Official repour and post-save replay on an isolated copy of the selected design."""
from physpcb.agent.runtime import _official_drc_passed
from physpcb.copper import CopperModel
from physpcb.lceda_bridge import LcedaBridge
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager, sha256_file


def verify_optimization(best, checkpoint, config, bridge, replay, base, selected):
    from physpcb.agent.optimizer import _hashes, _require_locks, _delivery
    bridge = bridge or LcedaBridge()
    uuid = config.pcb_uuid
    proof = dict(status="unverified", requested=True, pcb_uuid=uuid, post_save_verified=False,
                 original_candidate_sha256=sha256_file(best.epcb2_path))
    if not bridge.available:
        proof["reason"] = "Official CLI unavailable"
        return proof, None
    try:
        # Keep the pre-save and saved trees distinct even when the editor rewrites multiple files.
        stage = HardwareTransactionManager.create_sandbox(best.project_dir, best.project_dir.parent / "official_saved",
                                                         lock=config.lock, pcb_uuid=uuid)
        def check(rebuild):
            response = bridge.verify_and_render_with_cli(stage.project_dir, expected_pcb_uuid=uuid,
                rebuild_pour=rebuild, save_after_rebuild=rebuild, headless=True)
            proof["rebuild" if rebuild else "reopen"] = {key:response.get(key) for key in
                ("pcb_uuid","cli_connected","passed_all","drc_state","total_drc_errors",
                 "failed_items","physical_drc_errors","poured_groups","groups","reason")}
            if response.get("pcb_uuid") != uuid or response.get("cli_connected") is not True:
                raise ValueError(response.get("reason") or "Official board UUID or session mismatch")
            return _official_drc_passed(response, uuid)

        passed = check(True)
        if type(proof["rebuild"]["poured_groups"]) is not int or proof["rebuild"]["poured_groups"] < 0:
            raise ValueError("Missing copper rebuild evidence")
        board = stage.refresh()
        if board.pcb_doc_uuid != uuid or stage.epcb2_path.relative_to(stage.project_dir) != best.epcb2_path.relative_to(best.project_dir):
            raise ValueError("Official save changed PCB identity")
        _require_locks(stage, checkpoint)
        hashes = _hashes(stage.project_dir)
        proof["saved_sha256"] = sha256_file(stage.epcb2_path)
        proof["format_valid"] = bool(bridge.validate_file(stage.epcb2_path, lenient=True).ok)
        assessment, pdn = replay(board)
        geometry = CopperModel(board)
        topology = compare_topology(base.models[0], geometry).summary()
        if not compare_topology(selected.models[0], geometry).preserved:
            topology["preserved"] = False
        proof.update(verified_corners=assessment.data["corners"], uncertainty=assessment.data["uncertainty"],
                     pdn_corners=pdn.get("corners",[]), reasons=assessment.data["reasons"], topology=topology)
        required = config.optimization.require_pdn or bool(pdn.get("corners"))
        proof["delivery"] = _delivery(assessment.data, pdn, required, topology)
        reopened = check(False)
        final_files = _hashes(stage.project_dir)
        proof["changed_files"] = sorted(k for k in set(hashes) | set(final_files)
                                        if hashes.get(k) != final_files.get(k))
        proof["files_stable"] = not proof["changed_files"]
        proof["drc_passed"] = passed and reopened
        proof["delivery"]["official_drc"] = "passed" if proof["drc_passed"] else "failed"
        if not proof["files_stable"]:
            proof.update(status="failed", reason="Project files changed during official verification")
            return proof, None
        if not (reopened and passed and proof["format_valid"] and proof["delivery"]["offline_passed"]):
            proof.update(status="failed",reason="Official DRC, format or post-save physics failed")
            return proof, None
        proof.update(status="passed",post_save_verified=True,verified_epcb2_sha256=proof["saved_sha256"])
        return proof, (assessment, pdn, stage)
    except (OSError, ValueError, RuntimeError, ArithmeticError) as exc:
        proof["reason"] = str(exc)
        return proof, None
