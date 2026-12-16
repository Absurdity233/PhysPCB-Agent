"""Paired seed summaries stay descriptive and bind every search arm to each seed."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb.agent import ablation
from physpcb import cli
from physpcb.project_config import load_project_config

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def _run(seed, *, complete=True, autonomous_pass=True, rules_pass=True):
    modes = [
        ("rules", rules_pass, 12., 4., 6.),
        ("hybrid", True, 10.+seed/100, 4.+seed/100, 7.),
        ("bayesian", True, 11., 5., 8.),
        ("nsga2", True, 9., 5., 9.),
        ("autonomous", autonomous_pass, 12., 3., 5.),
    ]
    arms = []
    for mode, passed, drop, area, cost in modes:
        arms.append(dict(mode=mode, provider=None, comparable=complete, passed=passed,
                         offline_passed=passed, state="COMPLETED" if complete else "ERROR",
                         worst=dict(drop_mv=drop, temp_c=2.), disturbance=dict(
                             cost=cost, changed_copper_mm2=area, via_changes=1),
                         elapsed_s=1., planning_s=.5, fallback_count=0))
    run_result=dict(complete=complete,all_offline_passed=complete and autonomous_pass and rules_pass,
                    project_sha256="b"*64,original_sha256="a"*64,pcb_uuid="seed-board",
                    benchmark_sha256="c"*64,arms=arms)
    return dict(seed=seed,run_id=f"seed-{seed}",complete=complete,
                all_offline_passed=complete and autonomous_pass and rules_pass,
                original_sha256="a"*64,result=run_result)


def test_seed_parser_is_bounded_unique_and_ordered():
    assert ablation.parse_seeds("8,3,12") == [8,3,12]
    for raw in ("3", "1,1", "1,2,3,4,5,6,7,8,9,10,11,12,13", "-1,2", "x,2", ""):
        with pytest.raises(ValueError):
            ablation.parse_seeds(raw)


def test_paired_seed_summary_reports_repeatability_without_significance_claims():
    seeds=[3,8,12]
    summary=ablation.aggregate_repeated([_run(seed,rules_pass=False) for seed in seeds],seeds)
    assert summary["complete"] and summary["all_search_methods_passed"]
    assert not summary["all_offline_passed"] and not summary["baseline_all_seeds_passed"]
    assert summary["statistical_significance_claimed"] is False
    arms={item["mode"]:item for item in summary["arms"]}
    assert arms["autonomous"]["pass_rate"] == 1
    assert arms["autonomous"]["disturbance_cost"]["median"] == 5.
    assert arms["hybrid"]["drop_mv"]["n"] == len(seeds)
    pair=next(item for item in summary["paired_comparisons"]
              if item["method"]=="autonomous" and item["reference"]=="hybrid")
    assert pair["paired_passed_seeds"]==seeds
    assert pair["first_lower_disturbance"]==len(seeds)
    assert pair["delta_first_minus_reference"]["disturbance_cost"]["median"]==-2.


def test_paired_seed_summary_fails_closed_on_missing_or_incomplete_runs():
    with pytest.raises(ValueError,match="seed order"):
        ablation.aggregate_repeated([_run(8),_run(3)],[3,8])
    runs=[_run(3,complete=False),_run(8),_run(12,autonomous_pass=False)]
    summary=ablation.aggregate_repeated(runs,[3,8,12])
    assert not summary["complete"]
    assert not summary["all_offline_passed"]
    autonomous=next(row for row in summary["arms"] if row["mode"]=="autonomous")
    assert autonomous["comparable_seeds"]==2
    assert autonomous["passed_seeds"]==1
    pair=next(row for row in summary["paired_comparisons"]
              if row["method"]=="autonomous" and row["reference"]=="hybrid")
    assert pair["paired_passed_seeds"]==[8]


def test_seed_runs_must_share_project_and_benchmark_fingerprints():
    one,two=_run(4),_run(9)
    two["result"]["original_sha256"]="d"*64
    with pytest.raises(ValueError,match="original_sha256"):
        ablation.aggregate_repeated([one,two],[4,9])


def test_duplicate_or_missing_search_arm_cannot_finish_batch():
    one, two = _run(4), _run(9)
    missing = two["result"]["arms"].pop()
    assert not ablation.aggregate_repeated([one, two], [4, 9])["complete"]
    two["result"]["arms"].extend([missing, missing])
    with pytest.raises(ValueError, match="duplicate arm"):
        ablation.aggregate_repeated([one, two], [4, 9])


def test_search_seed_summary_distinguishes_failed_rule_baseline():
    result = ablation.aggregate_repeated([_run(7,rules_pass=False),_run(9,rules_pass=False)],[7,9])
    assert result["all_search_methods_passed"] is True
    assert result["baseline_all_seeds_passed"] is False
    assert result["all_requested_arms_passed"] is False
    assert result["all_offline_passed"] is False


def test_repeated_runner_recovers_after_interruption_and_verifies_completed_snapshots(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    src = root / "cases/case3_narrow_corridor_rollback/project"
    cfg = load_project_config(src, root / "docs/physpcb.case3.json")
    config = replace(cfg, optimization=replace(cfg.optimization, workers=1, max_candidates=1, max_rounds=1))
    out = tmp_path / "paired"
    seen = []
    before = ablation._hashes(src)

    def fake_compare(src, output, cfg, **kwargs):
        seed = cfg.optimization.exploration["seed"]
        seen.append((seed, kwargs["include_search_methods"], output.name))
        output.mkdir()
        # Test marker lives in the run directory. The source PCB is read-only.
        (output / "test-marker").write_text(str(seed), encoding="utf-8")
        if len(seen) == 2:
            raise KeyboardInterrupt
        result = _run(seed)["result"]
        result.update(project_sha256=ablation._digest(before), pcb_uuid=cfg.pcb_uuid,
                      benchmark_sha256=ablation._fingerprint(src, False), search_seed=seed)
        (output / "ablation.json").write_text(json.dumps(result), encoding="utf-8")
        return result

    monkeypatch.setattr(ablation, "compare", fake_compare)
    with pytest.raises(KeyboardInterrupt):
        ablation.compare_repeated(src, out, config, seeds="7,19")
    assert (out / "seed-19" / "test-marker").exists()
    assert not (out / "repeated-ablation.json").exists()
    summary = ablation.compare_repeated(src, out, config, seeds="7,19", resume=True)
    assert seen == [(7, True, "seed-7"), (19, True, "seed-19"), (19, True, "seed-19-retry-1")]
    assert summary["seeds"] == [7, 19]
    assert summary["reused_seeds"] == [7]
    assert (out / "repeated-ablation.json").is_file()
    assert (out / "repeated-ablation.md").is_file()
    with pytest.raises(FileExistsError):
        ablation.compare_repeated(src, out, config, seeds=[7, 19])
    with pytest.raises(ValueError, match="manifest"):
        ablation.compare_repeated(src, out, config, seeds=[7, 20], resume=True)
    (out / "seed-7" / "test-marker").write_text("modified", encoding="utf-8")
    with pytest.raises(ValueError, match="files changed"):
        ablation.compare_repeated(src, out, config, seeds=[7, 19], resume=True)
    assert ablation._hashes(src) == before


def test_paired_strict_gate_requires_baseline_as_well_as_all_search_methods(tmp_path, monkeypatch):
    monkeypatch.setattr(ablation, "compare_repeated",
                        lambda *args, **kwargs: ablation.aggregate_repeated(
                            [_run(7, rules_pass=False), _run(8, rules_pass=False)], [7, 8]))
    code = cli.main(["ablate", str(SRC), "--config", str(CONFIG), "--seeds", "7,8",
                     "--strict", "--out", str(tmp_path/"strict-paired")])
    assert code == 1


def test_repeated_resume_refuses_changed_input_pcb(tmp_path, monkeypatch):
    from physpcb.tx_engine import HardwareTransactionManager

    original = SRC
    original_hashes = ablation._hashes(original)
    src = tmp_path / "input"
    config = load_project_config(original, CONFIG)
    tx = HardwareTransactionManager.create_sandbox(original, src, lock=config.lock, pcb_uuid=config.pcb_uuid)
    out = tmp_path / "paired"

    def stop_after_first_seed(src, output, cfg, **kwargs):
        output.mkdir()
        (output / "partial").write_text("interrupted", encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(ablation, "compare", stop_after_first_seed)
    with pytest.raises(KeyboardInterrupt):
        ablation.compare_repeated(src, out, config, seeds=[7,19])
    checkpoint = tx.begin("change-source")
    tx.append_records([("NET", "test-new-net", {"name": "test-new-net"})])
    assert tx.verify_lock_integrity(checkpoint)[:2] == (True, 0.0)
    with pytest.raises(ValueError, match="manifest"):
        ablation.compare_repeated(src, out, config, seeds=[7,19], resume=True)
    assert ablation._hashes(original) == original_hashes
