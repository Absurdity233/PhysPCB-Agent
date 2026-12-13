"""Agent execution playback must bind each scene to the matching project."""
import json
from pathlib import Path

import pytest

from physpcb import web_ui
from physpcb.scene import viewer_data

ROOT = Path(__file__).resolve().parents[1]
ARGS = dict(project_path=str(ROOT / "cases/case3_narrow_corridor_rollback/project"),
            config_path=str(ROOT / "docs/physpcb.case3.json"), autonomous=True, verify_cli=False)


def test_real_agent_snapshot_replay(tmp_path):
    emitted = []
    code, data = web_ui.dispatch_api("POST", "/api/optimize", ARGS, workspace_root=tmp_path,
                                     on_event=emitted.append)
    assert code == 200, data.get("error")
    run = data["run_id"]
    scene = viewer_data(tmp_path, run)
    trace = scene["trace"]
    assert trace["events"] == emitted
    assert trace["decision"]["outcome"] == "REPAIRED"
    assert not trace["signed_off"]
    assert scene["board"]["sha256"] == data["best_sha256"]
    changes = trace["changes"]
    assert changes["metrics"] == trace["decision"]["delivered_disturbance"]
    for side in ("added", "removed"):
        area = sum(p["area_mm2"] for p in changes["patches"] if p["action"] == side)
        assert area == pytest.approx(changes["metrics"][f"{side}_copper_mm2"], abs=1e-6)
    trial = next(e for e in emitted if e["phase"] == "trial" and e["candidate"] == scene["candidate"])
    replay = viewer_data(tmp_path, run, step=str(trial["seq"]))
    assert replay["trace"]["active"] == trial["seq"]
    assert replay["board"]["sha256"] == scene["board"]["sha256"]
    assert replay["board"]["drop_mv"] is None and not replay["board"]["frames"]
    assert scene["board"]["frames"]
    with pytest.raises(ValueError):
        viewer_data(tmp_path, run, candidate=scene["candidate"], step=trial["seq"])
    with pytest.raises(ValueError):
        viewer_data(tmp_path, run, step="../../")
    # Only mutate the JSON transcript, never edit PCB files.
    trial["sha256"] = "0"*64
    data["exploration"]["agent"]["events"] = emitted
    report = tmp_path / "tmp_out/ui_runs" / run / "optimization.json"
    report.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        viewer_data(tmp_path, run, step=trial["seq"])


def test_agent_provider_requires_explicit_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(web_ui, "list_builtin_providers", lambda: [])
    for extra in (dict(provider="unknown"), dict(autonomous="false"), dict(memory_dir=[1]),
                  dict(autonomous=False, provider="openai")):
        code, data = web_ui.dispatch_api("POST", "/api/optimize", {**ARGS, **extra}, workspace_root=tmp_path)
        assert code == 400 and "error" in data
    assert not (tmp_path / "tmp_out").exists()
