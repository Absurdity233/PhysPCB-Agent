from pathlib import Path
from types import SimpleNamespace

import pytest

from physpcb.agent.runtime import run_healing_loop
from physpcb.models import PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, sha256_file


SOURCE = Path(__file__).parent.parent / "cases" / "case3_narrow_corridor_rollback" / "project"


class Desktop:
    def __init__(self, mode):
        self.mode = mode
        self.available = mode != "unavailable"
        self.calls = []

    def validate_file(self, path, **kwargs):
        return SimpleNamespace(ok=True)

    def verify_and_render_with_cli(self, project_dir, *, expected_pcb_uuid, rebuild_pour, **kwargs):
        self.calls.append((Path(project_dir), expected_pcb_uuid, rebuild_pour))
        if rebuild_pour:
            tx = HardwareTransactionManager(project_dir)
            trace = next(t for t in tx.project.tracks.values() if t.net_name == "VBUS_PWR")
            replacement = make_line_payload(
                net_name=trace.net_name, layer_id=trace.layer_id, start_x=trace.start_x, start_y=trace.start_y,
                end_x=trace.end_x, end_y=trace.end_y, width=trace.width + 5,
            )
            tx.append_records([("LINE", trace.line_id, replacement)])
        if self.mode == "changed_on_reopen" and len(self.calls) == 3:
            with Path(parse_epcb2(project_dir).epcb2_path).open("ab") as f:
                f.write(b"\n")
        render_path = kwargs.get("render_png_path")
        if render_path is not None:
            render_path.write_bytes(b"verified candidate" if len(self.calls) == 3 else b"original")
        failed = (self.mode == "drc_error" and rebuild_pour) or (self.mode == "incomplete" and len(self.calls) == 3)
        return {
            "pcb_uuid": "different-board" if self.mode == "wrong_board" and rebuild_pour else expected_pcb_uuid,
            "cli_connected": True, "drc_state": "failed" if failed else "passed",
            "passed_all": not failed, "physical_drc_errors": 0,
            "total_drc_errors": int(self.mode == "drc_error" and rebuild_pour),
            "failed_items": int(self.mode == "incomplete" and len(self.calls) == 3),
            "render_png": str(render_path) if render_path is not None else None,
        }


@pytest.mark.parametrize("mode", ["unavailable", "drc_error", "incomplete", "wrong_board", "changed_on_reopen", "pass"])
def test_official_drc_and_saved_file_must_match(tmp_path, mode, monkeypatch):
    from physpcb.agent import runtime

    def analyze(project, spec, **kwargs):
        width = next(t.width for t in project.tracks.values() if t.net_name == spec.net_name)
        return SimpleNamespace(
            ir_drop=SimpleNamespace(feasible=True, connectivity_verified=True, max_drop_mv=100 / width, max_temp_rise_c=0),
            dfm=SimpleNamespace(total_violations=0),
            impedance=SimpleNamespace(findings=[]),
        )

    monkeypatch.setattr(runtime, "analyze_project", analyze)
    desktop = Desktop(mode)
    source_hash = sha256_file(parse_epcb2(SOURCE).epcb2_path)
    result = run_healing_loop(
        SOURCE, tmp_path / "output", PowerSpec(net_name="VBUS_PWR"), bridge=desktop,
        verify_with_cli_drc=True, max_rounds=0,
    )
    assert sha256_file(parse_epcb2(SOURCE).epcb2_path) == source_hash
    assert sha256_file(result.epcb2_path) == result.sha256_after
    assert result.cli_after["requested"] is True
    assert result.cli_after["post_save_verified"] is (mode == "pass")
    if mode == "pass":
        assert result.status == "HEALED"
        assert result.cli_drc_verified
        assert result.cli_after["verified_epcb2_sha256"] == result.sha256_after != source_hash
        assert result.after.ir_drop.max_drop_mv < result.before.ir_drop.max_drop_mv
        assert [call[2] for call in desktop.calls] == [False, True, False]
        assert all(call[1] == result.pcb_uuid for call in desktop.calls)
        assert desktop.calls[1][0] == desktop.calls[2][0] != Path(result.sandbox_dir)
        assert Path(result.cli_after["render_png"]).read_bytes() == b"verified candidate"
    else:
        assert result.status == "PARTIAL"
        assert not result.cli_drc_verified
        assert result.sha256_after == source_hash
        assert result.after.ir_drop.max_drop_mv == result.before.ir_drop.max_drop_mv
        assert not (tmp_path / "cli_after_render.png").exists()
