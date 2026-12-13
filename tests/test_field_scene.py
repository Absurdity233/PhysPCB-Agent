"""File-backed workbench tests with actual electrical and temperature fields."""
import json
from pathlib import Path

import pytest

from physpcb.scene import viewer_data
from physpcb.web_ui import dispatch_api

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_layered_scene_uses_solver_frames_and_signed_current(tmp_path):
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    raw["power_spec"]["thermal_model"] = {
        "ambient_c": 23, "waveform": {"segments": [
            {"duration_s": .01, "current_scale": 1, "steps": 2},
            {"duration_s": .1, "current_scale": 0, "power_scale": 0, "steps": 2},
        ]}
    }
    conf = tmp_path / "input.json"
    conf.write_text(json.dumps(raw), encoding="utf-8")
    code, meta = dispatch_api("POST", "/api/viewer", dict(project_path=str(PROJECT), config_path=str(conf)),
                              workspace_root=tmp_path)
    assert code == 200
    scene = viewer_data(tmp_path, meta["run_id"])
    board = scene["board"]
    assert board["warning"] == ""
    assert len(board["layers"]) == 2
    assert board["layers"][0]["z"] > board["layers"][1]["z"]
    assert board["flows"][0]["a"] == pytest.approx(3.5)
    assert board["flows"][0]["x1"] == pytest.approx(150 * .0254)
    assert board["flows"][0]["x2"] == pytest.approx(1050 * .0254)
    frames = board["frames"]
    assert frames[0]["t"] == 0 and frames[-1]["t"] is None
    assert frames[-2]["t"] == pytest.approx(.11)
    assert frames[-2]["amps"] == [0.]
    assert frames[-1]["hotspot"]["c"] == pytest.approx(23+board["rise_c"])
    for frame in frames:
        assert max(map(max, frame["temps"].values())) == pytest.approx(frame["hotspot"]["c"], abs=.0001)
        assert len(frame["amps"]) == len(board["flows"])
    assert board["issues"]
    json.dumps(scene, allow_nan=False)


def test_failed_field_cannot_reuse_a_previous_result(tmp_path):
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    raw["power_spec"]["net_name"] = "missing"
    conf = tmp_path / "input.json"
    conf.write_text(json.dumps(raw), encoding="utf-8")
    _, meta = dispatch_api("POST", "/api/viewer", dict(project_path=str(PROJECT), config_path=str(conf)),
                           workspace_root=tmp_path)
    board = viewer_data(tmp_path, meta["run_id"])["board"]
    assert board["warning"] and not board["frames"] and not board["flows"]
    assert board["drop_mv"] is board["rise_c"] is None


def test_workbench_uses_exact_candidate_and_full_fidelity_metrics(tmp_path):
    code, data = dispatch_api("POST", "/api/optimize", dict(project_path=str(PROJECT), config_path=str(CONFIG),
                             search="hybrid", verify_cli=False), workspace_root=tmp_path)
    assert code == 200, data
    run = data["run_id"]
    assert data["viewer_url"] == f"/viewer/?run={run}"
    scene = viewer_data(tmp_path, run)
    assert scene["original"]["sha256"] == data["original_sha256"]
    assert scene["board"]["sha256"] == data["best_sha256"]
    assert scene["board"]["sha256"] != data["original_sha256"]
    assert scene["board"]["rise_c"] == pytest.approx(data["verified_corners"][0]["temp_c"])
    assert scene["board"]["drop_mv"] == pytest.approx(data["verified_corners"][0]["drop_mv"])
    assert viewer_data(tmp_path, run, "original")["board"]["sha256"] == data["original_sha256"]
    full = {r["id"] for r in data["candidates"] if r["fidelity"] == "full"}
    assert set(r["id"] for r in scene["candidates"]) <= full
    with pytest.raises(ValueError):
        viewer_data(tmp_path, run, "../")
    with pytest.raises(ValueError):
        viewer_data(tmp_path, "../")
    # Simulate an unrelated manifest, never edit any PCB.
    manifest = tmp_path / "tmp_out/ui_runs" / run / "optimization.json"
    data["original_sha256"] = "0"*64
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        viewer_data(tmp_path, run)
