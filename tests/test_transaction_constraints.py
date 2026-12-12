from dataclasses import replace
from pathlib import Path

import pytest

from physpcb.agent.runtime import _new_findings
from physpcb.models import ConstraintLock, PhysicsFinding
from physpcb.lceda_bridge import resolve_eprj3_manifest
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload


FIXTURE = Path(__file__).parent / "fixtures" / "official_example"


def test_create_sandbox_rejects_source_or_descendant(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        HardwareTransactionManager.create_sandbox(FIXTURE, FIXTURE)
    with pytest.raises(ValueError):
        HardwareTransactionManager.create_sandbox(FIXTURE, FIXTURE / "nested")


def test_manifest_resolution_does_not_rename_source(tmp_path: Path) -> None:
    """Opening a mismatched project path must not mutate its manifest on disk."""
    project = tmp_path / "project_dir"
    project.mkdir()
    manifest = project / "exported-name.eprj3"
    manifest.write_text("{}", encoding="utf-8")

    resolved = resolve_eprj3_manifest(project)

    assert resolved == manifest
    assert manifest.exists()
    assert not (project / "project_dir.eprj3").exists()


def test_locked_net_is_rejected_at_append_and_verify_gate(tmp_path: Path) -> None:
    initial = HardwareTransactionManager.create_sandbox(FIXTURE, tmp_path / "locked_net")
    net = next((tr.net_name for tr in initial.project.tracks.values() if tr.net_name), None)
    assert net

    tx = HardwareTransactionManager.create_sandbox(
        FIXTURE, tmp_path / "locked_net_mutation", lock=ConstraintLock(locked_nets=[net])
    )
    track = next(tr for tr in tx.project.tracks.values() if tr.net_name == net)
    with pytest.raises(PermissionError):
        tx.append_records(
            [("LINE", track.line_id, make_line_payload(
                net_name=net,
                layer_id=track.layer_id,
                start_x=track.start_x,
                start_y=track.start_y,
                end_x=track.end_x,
                end_y=track.end_y,
                width=track.width + 1,
            ))]
        )

    cp = tx.begin("locked_net_verify")
    tx.project.tracks[track.line_id] = replace(track, width=track.width + 1)
    ok, _disp, violations = tx.verify_lock_integrity(cp)
    assert not ok
    assert any("locked-net" in item.lower() for item in violations)


def test_board_outline_lock_is_checked(tmp_path: Path) -> None:
    tx = HardwareTransactionManager.create_sandbox(
        FIXTURE, tmp_path / "locked_outline", lock=ConstraintLock(lock_board_outline=True)
    )
    assert tx.project.board_outline
    cp = tx.begin("outline_verify")
    x, y = tx.project.board_outline[0]
    tx.project.board_outline[0] = (x + 1.0, y)
    ok, _disp, violations = tx.verify_lock_integrity(cp)
    assert not ok
    assert any("outline" in item.lower() for item in violations)


def test_new_violation_is_detected_even_when_the_count_stays_the_same() -> None:
    old_overlap = PhysicsFinding(
        finding_id="silk", engine="DFM_GEOM", severity="MEDIUM",
        code="SILKSCREEN_ON_PAD", title="Silkscreen overlap", target_ids=["silk", "pad1"],
    )
    new_overlap = replace(old_overlap, target_ids=["silk", "pad2"])
    assert _new_findings([old_overlap], [new_overlap]) == [new_overlap]
