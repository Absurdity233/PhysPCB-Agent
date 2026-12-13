"""Multi-fidelity search must preserve delivery evidence independently of prediction quality."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb.agent import optimizer
from physpcb.agent.search_experience import retrieve, validate
from physpcb.agent.search_model import posterior, nsga_order
from physpcb.physics.corners import SearchOptions
from physpcb.project_config import load_project_config
from test_robust_delivery import Editor

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_expected_improvement_and_failed_observations():
    x = [[0., 1.], [1., 0.]]
    obs = [dict(features=x[0], feasible=False, failure="topology", residual=None, noise=.2)]
    bad, good = posterior(obs, x, [1,1], 1)
    assert bad["failure_probability"] > good["failure_probability"]
    assert bad["failure_risks"]["topology"] > good["failure_risks"]["topology"]
    assert bad["constrained_ei"] < good["constrained_ei"]
    obs.append(dict(features=x[1], feasible=True, failure=None, residual=-.5, noise=.02))
    bad, good = posterior(obs, x, [1,1], 1)
    assert bad["predicted_cost"] > good["predicted_cost"]
    assert good["sigma"] < bad["sigma"]
    assert good["constrained_ei"] == pytest.approx(
        good["expected_improvement"] * (1-good["failure_probability"]))


def test_constraint_dominance_and_crowding():
    rows = [dict(id=i, axes=[x,y], violation=v) for i,(x,y,v) in enumerate([
        (1,3,0), (2,2,0), (3,1,0), (3,3,0), (.1,.1,1), (.01,.01,2)])]
    order = nsga_order(rows)
    assert [r["id"] for r in order] == [0,2,1,3,4,5]
    assert rows[1]["crowding"] == 2
    assert [r["rank"] for r in rows] == [0,0,0,1,2,3]


@pytest.mark.parametrize("exploration", [
    None, [], {"method":"invalid"}, {"seed":True}, {"screen_factor":1}, {"promotion_factor":4},
    {"experience":"injected-path"}, {"experience":[dict(schema=1)]}, {"max_candidates":1}])
def test_invalid_search_settings(exploration):
    with pytest.raises(ValueError):
        SearchOptions.parse({"exploration":exploration})


def test_nonfinal_evidence_never_enters_pareto():
    rows = [dict(id=f, fidelity=f, objectives=dict(drop=score), eligible=True)
            for f, score in [("coarse",0.), ("adaptive",.1), ("full",10.)]]
    assert optimizer.pareto_front(rows) == [rows[-1]]
    rows[-1]["file_verified"] = False
    assert optimizer.pareto_front(rows) == []


def test_independent_reparse_rejects_wrong_board(tmp_path, monkeypatch):
    cfg = load_project_config(SRC, CONFIG)
    cfg.optimization = SearchOptions(max_candidates=1, max_rounds=1, exploration={"method":"hybrid"})
    actual = optimizer.Tx

    class WrongBoard(actual):
        def __init__(self, folder, *args, **kwargs):
            if folder.parent.name == "candidates" and folder.is_dir():
                # Simulate an editor returning the wrong saved snapshot, without
                # altering any actual candidate or the protected source.
                folder = folder.parent.parent / "original"
            super().__init__(folder, *args, **kwargs)

    # Leave sandbox construction unchanged; inject only on the independent read.
    monkeypatch.setattr(WrongBoard,"create_sandbox",actual.create_sandbox)
    monkeypatch.setattr(optimizer,"Tx",WrongBoard)
    result = optimizer.optimize_project(SRC,tmp_path/"changed",cfg,verify_cli=False)
    assert result["selected"] == "original"
    failed = [row for row in result["candidates"] if row.get("file_verified") is False]
    assert failed and all(not row["eligible"] for row in failed)
    assert all("Candidate changed" in row["reasons"][0] for row in failed)
    assert result["delivery"]["signed_off"] is False


def test_stages_sampling_and_official_binding(tmp_path):
    cfg = load_project_config(SRC, CONFIG)
    cfg.optimization = replace(cfg.optimization, max_candidates=4, max_rounds=2,
        sampling=dict(method="latin_hypercube",samples=2,seed=1,ranges={"current_scale":[.96,1.03]}),
        exploration=dict(method="hybrid", seed=15))
    editor = Editor(None)
    result = optimizer.optimize_project(SRC,tmp_path/"hybrid",cfg,bridge=editor)
    summary = result["exploration"]
    assert 0 < summary["full"] <= 4
    assert summary["full"] < summary["adaptive"] <= 8
    assert summary["adaptive"] < summary["coarse"] <= summary["attempted"] <= 16
    assert summary["generated_offspring"] and summary["failures"]
    assert editor.calls == [True,False]
    assert result["delivery"]["signed_off"]
    assert len(result["official"]["verified_corners"]) == 5
    assert result["best_sha256"] == result["official"]["verified_epcb2_sha256"]
    assert "多保真度搜索" in (tmp_path/"hybrid/optimization.html").read_text(encoding="utf-8")
    for item in result["candidates"][1:]:
        if item["fidelity"] == "full":
            assert item["file_verified"] and len(item["corners"]) == 5
            assert item["corners"][0]["thermal_convergence"]["converged"]
        else:
            assert not item["eligible"] and item["id"] not in result["pareto"]
        if item.get("adaptive"):
            assert len(item["adaptive"]["corners"]) == 1
            assert item["coarse"]["verified"] is False
            assert item["coarse"]["drop_mv"] > 0
    # Reuse only dimensionless decisions, never the original host's files or IDs.
    record_path = tmp_path/"hybrid/experience.json"
    record = validate(json.loads(record_path.read_text(encoding="utf-8")))
    assert record["wins"][0]["signed_off"]
    assert "track_ids" not in json.dumps(record)
    cfg.optimization = SearchOptions(max_candidates=1, max_rounds=1)
    repeat = optimizer.optimize_project(SRC,tmp_path/"again",cfg,verify_cli=False,experience_paths=[record_path])
    assert repeat["exploration"]["retrieved"][0]["similarity"] == 1
    assert repeat["candidates"][1]["experience_similarity"] == 1
    assert not repeat["delivery"]["signed_off"]
    bad = deepcopy(record)
    bad["wins"][0]["counts"]["unapproved_operator"] = 2
    with pytest.raises(ValueError):
        validate(bad)
    assert retrieve(record["profile"], [record], []) == ([], [])
    distant = dict(record["profile"],current_a=5000)
    assert retrieve(distant, [record], [(record["wins"][0]["strategy"], {})]) == ([], [])


@pytest.mark.parametrize("method", ["bayesian", "nsga2"])
def test_reproducible_search_modes_and_lock_constraints(tmp_path, method):
    cfg = load_project_config(SRC, CONFIG)
    cfg.optimization = SearchOptions(max_candidates=2, max_rounds=2, workers=2,
                                    exploration={"method":method, "seed":42})
    first = optimizer.optimize_project(SRC,tmp_path/"first",cfg,verify_cli=False)
    cfg.optimization = replace(cfg.optimization,workers=1)
    again = optimizer.optimize_project(SRC,tmp_path/"second",cfg,verify_cli=False)
    assert first["exploration"] == again["exploration"]
    assert first["pareto"] == again["pareto"]
    assert first["verified_corners"] == again["verified_corners"]
    assert first["best_sha256"] == again["best_sha256"]
    cfg.lock.locked_nets = [cfg.power_spec.net_name]
    locked = optimizer.optimize_project(SRC,tmp_path/"locked",cfg,verify_cli=False)
    assert locked["exploration"]["attempted"] == 0
    assert locked["selected"] == "original"
