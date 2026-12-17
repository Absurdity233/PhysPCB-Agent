"""A delivery restart consumes a frozen pool and always needs new official evidence."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb import cli
from physpcb.agent import delivery_checkpoint as dc, optimizer, saved_optimization
from physpcb.project_config import load_project_config
from physpcb.tx_engine import HardwareTransactionManager, sha256_file
from test_robust_delivery import Editor


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def _no_search(*args, **kwargs):
    pytest.fail("A delivery retry must not plan or edit a candidate")


def _config():
    config = load_project_config(SOURCE, CONFIG)
    config.optimization = replace(config.optimization, max_candidates=2, max_rounds=1, workers=1,
                                  design_limits={"max_via_changes": 32, "drop_headroom_pct": 2})
    return config


@pytest.fixture(scope="module")
def offline(tmp_path_factory):
    run = tmp_path_factory.mktemp("frozen") / "run"
    report = optimizer.optimize_project(SOURCE, run, _config(), verify_cli=False, autonomous=True)
    assert report["delivery"]["offline_passed"] and not report["delivery"]["signed_off"]
    return run, report


def _change_trace(tx):
    check = tx.begin("simulated edit")
    line = next(track for track in tx.project.tracks.values() if not track.locked)
    tx.append_records([("LINE", line.line_id, dict(tx.record_payload("LINE", line.line_id), width=1.5))])
    assert tx.verify_lock_integrity(check)[:2] == (True, 0.)


def test_official_interruption_then_resume_in_fresh_output(tmp_path, monkeypatch, capsys):
    run, new = tmp_path / "interrupted", tmp_path / "retry"
    config = _config()

    class Interrupted(Editor):
        def verify_and_render_with_cli(self, path, **options):
            assert (run / dc.FILENAME).is_file()
            _change_trace(HardwareTransactionManager(path))
            raise KeyboardInterrupt

    source = optimizer._hashes(SOURCE)
    with pytest.raises(KeyboardInterrupt):
        optimizer.optimize_project(SOURCE, run, config, bridge=Interrupted(None), autonomous=True)
    assert not (run / "optimization.json").exists()
    pool = json.loads((run / dc.FILENAME).read_text(encoding="utf-8"))
    frozen_files = optimizer._hashes(run)
    digest = sha256_file(run / dc.FILENAME)
    for name in ("_run_search", "_proposals", "_dispatch_operator"):
        monkeypatch.setattr(optimizer, name, _no_search)
    bridge = Editor(None)
    monkeypatch.setattr(saved_optimization, "LcedaBridge", lambda: bridge)
    raw = json.loads(CONFIG.read_text(encoding="utf-8"))
    raw["optimization"] = dict(workers=1, max_candidates=2, max_rounds=1,
                               design_limits=config.optimization.design_limits)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    code = cli.main(["optimize", str(SOURCE), "--config", str(config_path), "--resume-delivery", str(run),
                     "--out", str(new), "--checkpoint-sha256", digest, "--strict"])
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result["delivery"]["signed_off"] and result["official"]["post_save_verified"]
    assert bridge.calls == [True, False]
    assert result["delivery_checkpoint"]["search_reused"]
    assert result["delivery_checkpoint"]["resumed_from_sha256"] == digest
    assert result["telemetry"]["timings_s"]["search_s"] == 0
    assert result["search_rounds"] == pool["search_rounds"]
    selected = next(r for r in pool["candidates"] if r["id"] == result["selected"])
    assert selected["sha256"] == result["best_sha256"] == result["official"]["verified_epcb2_sha256"]
    assert selected["corners"] == result["verified_corners"]
    assert selected["design_limits"] == result["design_limits"]
    assert Path(result["best_project"]).is_relative_to(new)
    assert optimizer._hashes(SOURCE) == source and optimizer._hashes(run) == frozen_files


def test_resume_never_reuses_a_passed_signature(tmp_path, offline, monkeypatch):
    run, before = offline
    monkeypatch.setattr(optimizer, "_run_search", _no_search)
    first = optimizer.optimize_project(SOURCE, tmp_path / "ok", _config(), bridge=Editor(None),
                                       resume_delivery=run / dc.FILENAME)
    assert first["delivery"]["signed_off"]
    assert first["best_sha256"] == before["best_sha256"]
    editor = Editor("reopen")
    result = optimizer.optimize_project(SOURCE, tmp_path / "fail", _config(), bridge=editor,
                                        resume_delivery=tmp_path / "ok")
    assert editor.calls == [True, False]
    assert not result["delivery"]["signed_off"]
    assert result["official"]["failure_kind"] == "reopen_inconsistent"


def test_immutable_inputs_and_distinct_outputs(tmp_path, offline, monkeypatch):
    run, before = offline
    cfg = _config()
    bridge = Editor(None)

    def reject(match, *, src=SOURCE, config=cfg, out=tmp_path / "invalid", **kw):
        with pytest.raises((ValueError, FileExistsError), match=match):
            optimizer.optimize_project(src, out, config, bridge=bridge, resume_delivery=run, **kw)

    reject("official verification", verify_cli=False)
    reject("separate", out=run / "nested")
    reject("SHA-256 mismatch", expected_checkpoint_sha256="0" * 64)
    reject("configuration", config=replace(cfg, power_spec=replace(cfg.power_spec, max_drop_mv=100.)))
    reject("configuration", config=replace(cfg, pcb_uuid="another"))
    reject("configuration", config=replace(cfg, optimization=replace(cfg.optimization, design_limits={})))
    changed = HardwareTransactionManager.create_sandbox(SOURCE, tmp_path / "edited")
    _change_trace(changed)
    reject("Source project changed", src=changed.project_dir)
    monkeypatch.setattr(dc, "solver_digest", lambda: "1" * 64)
    reject("solver changed")
    assert not bridge.calls and not (tmp_path / "invalid").exists()


def test_corrupt_or_stale_manifest_cannot_certify(tmp_path, monkeypatch):
    cfg, bridge = _config(), Editor(None)
    run = tmp_path / "mutable"
    before = optimizer.optimize_project(SOURCE, run, cfg, verify_cli=False, autonomous=True)
    file = run / dc.FILENAME
    body = json.loads(file.read_text(encoding="utf-8"))
    winner = next(r for r in body["candidates"] if r["id"] == before["selected"])
    monkeypatch.setattr(optimizer, "_run_search", _no_search)

    def retry(out):
        return optimizer.optimize_project(SOURCE, tmp_path / out, cfg, bridge=bridge, resume_delivery=run)

    untouched = file.read_bytes()
    winner["corners"][0]["drop_mv"] = 0
    file.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValueError, match="content changed"):
        retry("corrupt")
    # A checksum is no replacement for independent analysis.
    body.pop("content_sha256")
    body["content_sha256"] = dc._digest(body)
    file.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValueError, match="Independent replay differs"):
        retry("stale")
    body.pop("content_sha256")
    winner["id"] = "../other"
    body["content_sha256"] = dc._digest(body)
    file.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValueError, match="candidate list"):
        retry("escape")
    file.write_bytes(untouched)
    _change_trace(HardwareTransactionManager(run / "candidates" / before["selected"]))
    with pytest.raises(ValueError, match="Frozen candidate"):
        retry("edited")
    assert not bridge.calls
