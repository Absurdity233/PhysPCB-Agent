"""Regression gates for publication receipts, including incorrect positive and negative results."""
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import release_audit
    return release_audit


def test_release_case_and_settings_are_frozen(audit):
    pins = audit.read(audit.ROOT / "scripts/release_inputs.json")
    audit.check_inputs({"case3": audit.CASE3}, pins)
    pins["case3"]["config_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="configuration changed"):
        audit.check_inputs({"case3": audit.CASE3}, pins)
    robot = pins["robot_power"]
    archived = audit.read(audit.ROOT / "docs/optimization-robot_power.json")
    assert robot["files"]["pcb/PCB1.epcb2"] == archived["original_sha256"]
    assert robot["project_sha256"] == audit._digest(archived["original_files"])


def test_release_protects_inputs_and_existing_outputs(audit, tmp_path):
    with pytest.raises(ValueError, match="separate"):
        audit.run(tmp_path / "source" / "run", tmp_path / "source", False)
    assert not (tmp_path / "source").exists()
    with pytest.raises(FileExistsError):
        audit.run(tmp_path, tmp_path / "source", False)


def test_skipped_tests_are_not_a_release_pass(audit, tmp_path, monkeypatch):
    def run(args, **kwargs):
        xml = Path(args[-1].split("=", 1)[1])
        xml.write_text("<testsuite><testcase><skipped/></testcase></testsuite>", encoding="utf-8")

    monkeypatch.setattr(audit.subprocess, "run", run)
    with pytest.raises(ValueError, match="skipped"):
        audit.tests(tmp_path)


@pytest.mark.parametrize("live", [False, True])
def test_offline_results_survive_unavailable_editor_and_check_detects_changes(
        audit, tmp_path, monkeypatch, live):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit, "fingerprints", lambda: {"installed_version": audit.physpcb.__version__})
    monkeypatch.setattr(audit, "check_inputs", lambda *args: {})
    monkeypatch.setattr(audit, "run_json", lambda *args: dict(ok=True, passed=20, total=20))
    for name in ("paired", "tests", "showcase", "certificate"):
        monkeypatch.setattr(audit, name, lambda *args: {})
    monkeypatch.setattr(audit, "LcedaBridge", lambda: SimpleNamespace(
        doctor=lambda: SimpleNamespace(ok=False, data=None)))
    out = Path("release")
    result = audit.run(out, tmp_path / "sources", live)
    assert result["offline_passed"] and result["ok"] is not live
    assert result["official"]["status"] == ("unverified" if live else "not_requested")
    assert "signed_off" not in result
    digest = audit.sha256_file(out / audit.REPORT)
    assert audit.check(out, digest) == result
    with pytest.raises(ValueError, match="SHA-256"):
        audit.check(out, "0" * 64)
    (out / "evidence" / "unexpected").write_bytes(b"changed")
    with pytest.raises(ValueError, match="evidence changed"):
        audit.check(out, digest)


def test_official_evidence_requires_two_complete_checks_and_saved_pcb(audit, tmp_path):
    from test_robust_delivery import Editor
    cfg = audit.load_project_config(audit.CASE3, audit.ROOT / "docs/physpcb.seed_case3.json")
    data = audit.optimize_project(audit.CASE3, tmp_path / "live", cfg, bridge=Editor(None), autonomous=True)
    assert audit.check_official(data, cfg.pcb_uuid, True)["delivery"]["signed_off"]
    proof = data["official"]
    proof["reopen"]["total_drc_errors"] = False
    with pytest.raises(ValueError, match="positive"):
        audit.check_official(data, cfg.pcb_uuid, True)
    proof.update(status="failed", post_save_verified=False)
    data["delivery"].update(official_drc="failed", signed_off=False)
    for stage in ("rebuild", "reopen"):
        proof[stage].update(passed_all=False, drc_state="failed", total_drc_errors=2)
    assert audit.check_official(data, cfg.pcb_uuid, False)["reopen_errors"] == 2
    proof["reopen"]["cli_connected"] = False
    with pytest.raises(ValueError, match="rejection"):
        audit.check_official(data, cfg.pcb_uuid, False)


def test_release_rejects_incomplete_seed_coverage_or_missing_design_limit(audit):
    summary = audit.read(audit.ROOT / "docs/ablation-paired-case3.json")
    seeds = summary["seeds"]
    summary["reused_seeds"] = list(seeds)
    limits = summary["settings"]["design_limits"]
    assert audit.check_batch("case3", summary, limits, seeds)["passed"]["autonomous"] == 3
    summary["reused_seeds"].pop()
    with pytest.raises(ValueError, match="seed replay"):
        audit.check_batch("case3", summary, limits, seeds)
    summary["reused_seeds"] = list(seeds)
    arm = next(a for a in summary["arms"] if a["mode"] == "autonomous")
    arm["seeds"][0]["design_limits"]["checks"].pop("max_via_changes")
    with pytest.raises(ValueError, match="design limits"):
        audit.check_batch("case3", summary, limits, seeds)


def test_usb_audit_requires_full_search_repair_and_keeps_rules_as_negative_control(audit):
    def trial(mode):
        if mode == "rules":
            return dict(seed=11, offline_passed=False, failed=["dfm"], worst=dict(drop_mv=1, dfm=2))
        return dict(seed=11, offline_passed=True, selected="c01", failed=[], worst=dict(drop_mv=1, dfm=0),
                    design_limits=dict(passed=True, checks={}), disturbance=dict(moved_components=0, via_changes=0))

    arms = [dict(mode=mode, comparable_seeds=1, seeds=[trial(mode)], passed_seeds=int(mode != "rules"))
            for mode in audit.holdout.MODES]
    batch = dict(complete=True, seeds=[11], reused_seeds=[11], signed_off=False, official_drc="not_requested",
                 runs=[], arms=arms)
    assert audit.check_batch("aht20", batch, {}, [11])["passed"]["autonomous"] == 1
    baseline = next(a["seeds"][0] for a in arms if a["mode"] == "rules")
    baseline.update(offline_passed=True)
    with pytest.raises(ValueError, match="DFM rejection"):
        audit.check_batch("aht20", batch, {}, [11])
    baseline.update(offline_passed=False)
    search = next(a["seeds"][0] for a in arms if a["mode"] == "hybrid")
    search["worst"]["dfm"] = 1
    with pytest.raises(ValueError, match="clear DFM"):
        audit.check_batch("aht20", batch, {}, [11])
