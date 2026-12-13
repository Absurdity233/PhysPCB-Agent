"""Offline optimization must publish a distinct, reproducible workbench result."""
import io
import json
from pathlib import Path
from zipfile import ZipFile

from physpcb import web_ui


ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_workbench_optimize_and_download_only_selected_snapshot(tmp_path):
    assert "/api/optimize" in web_ui.WORKBENCH_HTML
    assert "离线结果，未签核" in web_ui.WORKBENCH_HTML
    code, result = web_ui.dispatch_api("POST", "/api/optimize", {
        "project_path": str(PROJECT), "config_path": str(CONFIG), "verify_cli": False,
    }, workspace_root=tmp_path)
    assert code == 200, result
    run = tmp_path / "tmp_out/ui_runs" / result["run_id"]
    assert result["official_drc"] == "not_requested"
    assert result["report_url"] == f"/reports/{run.name}/optimization.html"
    assert Path(result["report_path"]) == run / "optimization.html"
    assert result["zip_url"] == f"/api/download-zip/{run.name}"
    assert result["selected"] in result["pareto"]
    assert Path(result["best_project"]) == run / "best"
    assert result["verified_corners"] and all(c["verified"] for c in result["verified_corners"])
    with ZipFile(io.BytesIO(web_ui.build_delivery_zip_bytes(run))) as bundle:
        assert any(name.startswith("best/") and name.endswith(".epcb2") for name in bundle.namelist())
        assert not any(name.startswith(("original/", "candidates/")) for name in bundle.namelist())
        assert json.loads(bundle.read("optimization.json"))["best_sha256"] == result["best_sha256"]
        assert bundle.read("optimization.html") == Path(result["report_path"]).read_bytes()


def test_workbench_rejects_missing_config_and_missing_official_drc(tmp_path, monkeypatch):
    args = {"project_path": str(PROJECT)}
    code, result = web_ui.dispatch_api("POST", "/api/optimize", args, workspace_root=tmp_path)
    assert code == 400 and "配置" in result["error"]
    args.update(config_path=str(CONFIG), verify_cli=True)
    from types import SimpleNamespace
    monkeypatch.setattr("physpcb.agent.saved_optimization.LcedaBridge", lambda: SimpleNamespace(available=False))
    code, result = web_ui.dispatch_api("POST", "/api/optimize", args, workspace_root=tmp_path)
    assert code == 200 and result["official_drc"] == "unverified"
    assert not result["delivery"]["signed_off"]


def test_workbench_never_replaces_an_existing_run(tmp_path, monkeypatch):
    run = tmp_path / "tmp_out/ui_runs/opt_987"
    run.mkdir(parents=True)
    marker = run / "optimization.json"
    marker.write_bytes(b"previous result")
    monkeypatch.setattr(web_ui.time, "time_ns", lambda: 987)
    args = {"project_path": str(PROJECT), "config_path": str(CONFIG)}
    code, _ = web_ui.dispatch_api("POST", "/api/optimize", args, workspace_root=tmp_path)
    assert code == 409
    assert marker.read_bytes() == b"previous result"
