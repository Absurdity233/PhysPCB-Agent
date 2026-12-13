from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb import cli, mcp_server
from physpcb.agent import optimizer
from physpcb.physics.corners import SearchOptions
from physpcb.project_config import load_project_config

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_parallel_search_matches_serial_and_protects_files(tmp_path, capsys):
    config = load_project_config(SRC, CONFIG)
    src_hashes = optimizer._hashes(SRC)
    out = tmp_path / "parallel"
    assert cli.main(["optimize", str(SRC), "--config", str(CONFIG), "--out", str(out), "--no-verify-cli"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == json.loads((out / "optimization.json").read_text(encoding="utf-8"))
    assert data["status"] == "IMPROVED" and data["selected"] in data["pareto"]
    assert data["all_corners_within_limits"]
    assert len(data["verified_corners"]) == 3
    assert all(c["verified"] and c["dfm"] == 0 for c in data["verified_corners"])
    assert data["original_sha256"] != data["best_sha256"]
    assert data["topology"]["preserved"]
    assert data["adjoint"]["verified"]
    assert optimizer._hashes(out / "original") == src_hashes == optimizer._hashes(SRC)
    assert optimizer._hashes(out / "best") == data["best_files"]
    serial = replace(config, optimization=replace(config.optimization, workers=1))
    repeat = optimizer.optimize_project(SRC, tmp_path / "serial", serial, verify_cli=False)
    assert repeat["best_sha256"] == data["best_sha256"]
    assert repeat["verified_corners"] == data["verified_corners"]
    assert repeat["pareto"] == data["pareto"]
    with pytest.raises(FileExistsError):
        optimizer.optimize_project(SRC, out, config)
    with pytest.raises(ValueError):
        optimizer.optimize_project(SRC, SRC / "out", config)
    assert optimizer._hashes(out / "best") == data["best_files"]


def test_mcp_config_and_unavailable_pdn_are_fail_closed(tmp_path):
    body = json.loads(CONFIG.read_text(encoding="utf-8"))
    body["optimization"] = {"require_pdn": True, "corners": [{"name": "half", "current_scale": 0.5}]}
    custom = tmp_path / "plan.json"
    custom.write_text(json.dumps(body), encoding="utf-8")
    result = mcp_server.call_tool("heal_pcb", dict(project_path=str(SRC), optimize=True, verify_cli=False,
                                  config_path=str(custom), output_dir=str(tmp_path / "mcp")))
    data = json.loads(result["content"][0]["text"])
    assert data["status"] == "UNVERIFIED"
    assert not data["pdn"]["verified"] and not data["pareto"]
    assert data["best_sha256"] == data["original_sha256"]
    assert data["verified_corners"][1]["name"] == "half"


def test_fault_in_worker_does_not_remove_original_or_other_options(tmp_path, monkeypatch):
    config = load_project_config(SRC, CONFIG)
    dispatch = optimizer._dispatch_operator

    def simulate(tx, name, params):
        if tx.project_dir.name == "c01":
            raise RuntimeError("test worker fault")
        return dispatch(tx, name, params)

    monkeypatch.setattr(optimizer, "_dispatch_operator", simulate)
    result = optimizer.optimize_project(SRC, tmp_path / "error", config, verify_cli=False)
    assert "test worker fault" in result["candidates"][1]["reasons"][0]
    assert "c01" not in result["pareto"] and result["status"] == "IMPROVED"
    config.lock.locked_nets = ["VBUS_PWR"]
    unchanged = optimizer.optimize_project(SRC, tmp_path / "locked", config, verify_cli=False)
    assert unchanged["status"] == "UNCHANGED"
    assert unchanged["original_sha256"] == unchanged["best_sha256"]


def test_modified_winner_rejected_before_publishing(tmp_path, monkeypatch):
    config = load_project_config(SRC, CONFIG)
    sandbox = optimizer._sandbox

    def swap(src, out, cfg):
        return sandbox(out.parent / "original" if out.name == "best" else src, out, cfg)

    monkeypatch.setattr(optimizer, "_sandbox", swap)
    out = tmp_path / "swap"
    with pytest.raises(ValueError, match="snapshot mismatch"):
        optimizer.optimize_project(SRC, out, config)
    assert not (out / "optimization.json").exists()


def test_pareto_front_excludes_incomplete_dominated_and_invalid_results():
    rows = [dict(id=i, eligible=i != 4, objectives=dict(a=a, b=b))
            for i, (a, b) in enumerate([(1, 3), (3, 1), (4, 2), (2, 2), (0, 0), (0, float("nan"))])]
    assert [r["id"] for r in optimizer.pareto_front(rows)] == [0, 1, 3]


@pytest.mark.parametrize("values", [
    {"workers": 0}, {"corners": [{"name": "nominal"}]}, {"max_candidates": True},
    {"corners": [{"name": "x", "current_scale": float("nan")}]},
    {"corners": [{"name": "x", "copper_scale": 0}]}, {"corners": [{"name": "x", "unknown": 4}]},
])
def test_invalid_optimization_settings_rejected(values):
    with pytest.raises(ValueError):
        SearchOptions.parse(values)
