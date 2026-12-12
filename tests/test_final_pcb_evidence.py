"""Check that reports and certificates describe the verification actually performed."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from physpcb import report, web_ui
from physpcb.certificate import build_signoff_certificate, verify_signoff_certificate, write_signoff_certificate
from physpcb.report import _build_cli_drc_section


def _result(cli_after: dict | None = None, *, verified: bool = False) -> SimpleNamespace:
    snapshot = SimpleNamespace(
        summary_metrics=lambda: {"max_drop_mv": 27.4},
        ir_drop=SimpleNamespace(connectivity_verified=True, endpoints=[], findings=[]),
    )
    return SimpleNamespace(
        status="HEALED" if verified else "PARTIAL",
        physical_status="",
        effective_limits={},
        project_name="Sample PCB",
        pcb_uuid="selected-board",
        decision_source="deterministic_planner",
        elapsed_s=0.5,
        sha256_before="before",
        sha256_after=hashlib.sha256(b"final PCB").hexdigest(),
        lock_displacement_mm=0.0,
        cli_drc_verified=verified,
        cli_drc_errors=0 if cli_after is not None else None,
        before=snapshot,
        after=snapshot,
        timeline=[],
        cli_before=None,
        cli_after=cli_after,
    )


def test_incomplete_official_drc_is_recorded_in_certificate_and_report() -> None:
    result = _result({
        "requested": True,
        "cli_connected": True,
        "pcb_uuid": "selected-board",
        "passed_all": False,
        "drc_state": "incomplete",
        "failed_items": 1,
        "total_drc_errors": 0,
        "physical_drc_errors": 0,
        "post_save_verified": None,
        "reason": "CLI returned <incomplete>",
    })
    certificate = build_signoff_certificate(result)
    assert certificate["fingerprints"]["pcb_uuid"] == "selected-board"
    cli = certificate["cli_verification"]
    assert cli["requested"] is True
    assert cli["verified"] is False
    assert cli["passed_all"] is False
    assert cli["physical_drc_errors"] == 0
    assert cli["drc_state"] == "incomplete"
    assert cli["failed_items"] == 1
    assert cli["post_save_verified"] is None
    assert "本次已请求" in certificate["human_signoff_required"][-1]["reason"]
    html = _build_cli_drc_section(result)
    assert "selected-board" in html
    assert "检查失败项 <strong>1</strong>" in html
    assert "CLI returned &lt;incomplete&gt;" in html


def test_file_verification_is_distinct_from_certificate_digest(tmp_path: Path) -> None:
    board = tmp_path / "sample.epcb2"
    board.write_bytes(b"final PCB")
    certificate = write_signoff_certificate(_result(), tmp_path / "certificate.json")
    raw = json.loads(certificate.read_text(encoding="utf-8"))
    assert raw["cli_verification"]["requested"] is False
    assert raw["cli_verification"]["passed_all"] is None
    assert raw["fingerprints"]["pcb_uuid"] == "selected-board"
    assert raw["power_connectivity_verified"] == {"before": True, "after": True}

    digest_only = verify_signoff_certificate(certificate)
    assert digest_only["valid"] is True
    assert digest_only["file_hash_valid"] is None
    assert digest_only["file_check"] == "not checked"

    assert verify_signoff_certificate(certificate, board)["file_hash_valid"] is True
    board.write_bytes(b"different PCB")
    changed = verify_signoff_certificate(certificate, board)
    assert changed["digest_valid"] is True
    assert changed["file_hash_valid"] is False
    assert changed["valid"] is False


def test_workbench_verifies_selected_output_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    output = sandbox / "selected.epcb2"
    output.write_bytes(b"final PCB")
    (sandbox / "another.epcb2").write_bytes(b"another PCB")
    result = _result()
    result.sandbox_dir = str(sandbox)
    result.epcb2_path = str(output)
    result.after.ir_drop.connectivity_verified = False
    monkeypatch.setattr(web_ui, "run_healing_loop", lambda *args, **kwargs: result)
    monkeypatch.setattr(web_ui, "generate_html_report", lambda result, path: path)

    status, body = web_ui.dispatch_api("POST", "/api/heal", {"project_path": str(source)}, workspace_root=tmp_path)
    assert status == 200
    assert body["power_connectivity_after"] is False
    assert body["certificate_file_hash_valid"] is True


def test_report_reanalysis_uses_selected_pcb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "selected.epcb2"
    output.touch()
    result = _result()
    result.sandbox_dir = str(tmp_path)
    result.epcb2_path = str(output)
    result.after.pdn = None
    result.after.crosstalk = None
    result.after.pour_fdm = None
    result.after.ir_drop.net_name = ""
    result.after.impedance = SimpleNamespace(stackup_code="JLC04161H-7628")
    result.before.loop_return = SimpleNamespace(floating_gnd_islands=[], geodesic_detours=[])
    parsed = []
    monkeypatch.setattr(report, "parse_epcb2", lambda path, *, pcb_uuid: parsed.append((path, pcb_uuid)))
    monkeypatch.setattr(report, "analyze_crosstalk_si", lambda *args, **kwargs: None)

    report._build_em_pdn_crosstalk_section(result)
    assert parsed == [(output, result.pcb_uuid or None)]
