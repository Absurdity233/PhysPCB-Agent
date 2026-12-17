"""Interrupt a real optimizer in mid-batch and compare with an uninterrupted run."""
from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb import cli
from physpcb.agent import delivery_checkpoint as dc, optimizer
from physpcb.agent.search_checkpoint import SearchJournal
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file
from test_delivery_checkpoint import _change_trace


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CFG = ROOT / "docs/physpcb.seed_case3.json"


def config():
    return load_project_config(SRC, CFG)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def comparable(result):
    return {k: result[k] for k in ("best_sha256", "best_files", "selected", "search_rounds", "pareto",
                                    "decision", "delivery", "verified_corners", "exploration")}


def test_resume_after_first_full_solve_matches_uninterrupted_cli(tmp_path, capsys):
    before = optimizer._hashes(SRC)
    full, run, new = [tmp_path / p for p in ("full", "stop", "resumed")]
    optimizer.optimize_project(SRC, full, config(), autonomous=True, verify_cli=False)
    assert not (full / dc.SEARCH_FILENAME).exists()

    def stop(event):
        if event["phase"] == "full":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        optimizer.optimize_project(SRC, run, config(), autonomous=True, verify_cli=False,
                                   on_event=stop, checkpoint_search=True)
    file = run / dc.SEARCH_FILENAME
    digest = sha256_file(file)
    state = read(file)["search_state"]
    assert len(state["frames"][-1]["done"]) == 1
    assert state["generations"][0]["rng_state"] and state["choices"]
    assert not (run / dc.FILENAME).exists()
    old = optimizer._hashes(run)
    assert cli.main(["optimize", str(SRC), "--config", str(CFG), "--no-verify-cli",
                     "--resume-search", str(file), "--checkpoint-sha256", digest, "--out", str(new)]) == 0
    capsys.readouterr()
    result, reference = [read(p / "optimization.json") for p in (new, full)]
    assert comparable(result) == comparable(reference)
    assert [(r["id"], r.get("sha256"), r.get("corners")) for r in result["candidates"]] == [
        (r["id"], r.get("sha256"), r.get("corners")) for r in reference["candidates"]]
    receipt = result["search_checkpoint"]
    assert receipt["reused"]["full"] == 1 and receipt["resumed_from_sha256"] == digest
    assert receipt["sha256"] == sha256_file(new / dc.SEARCH_FILENAME)
    assert result["delivery"]["offline_passed"] and not result["delivery"]["signed_off"]
    assert optimizer._hashes(run) == old and optimizer._hashes(SRC) == before


def test_partial_edit_and_saved_choices_do_not_call_model_again(tmp_path, monkeypatch):
    class Client:
        configured = True
        calls = 0

        def complete_json(self, prompt, context):
            self.calls += 1
            info = json.loads(context)
            return {"tool": info["tools"][0], "operators": info["operators"]}

    client = Client()
    cfg = config()
    cfg.optimization = replace(cfg.optimization, max_candidates=2, max_rounds=1)
    run = tmp_path / "partial"
    flush = SearchJournal.flush

    def interrupt(self):
        flush(self)
        if self.state["frames"] and self.state["frames"][-1]["done"]:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(SearchJournal, "flush", interrupt)
        with pytest.raises(KeyboardInterrupt):
            optimizer.optimize_project(SRC, run, cfg, verify_cli=False, llm_client=client, checkpoint_search=True)
    assert client.calls == 1
    result = optimizer.optimize_project(SRC, tmp_path / "retry", cfg, verify_cli=False,
                                        resume_search=run, llm_client=client)
    assert result["search_checkpoint"]["reused"] == {"edit": 1}
    assert client.calls == result["exploration"]["agent"]["llm_calls"] == 1


def test_invalid_search_state_or_changed_files_fail_closed(tmp_path):
    run = tmp_path / "stop"

    def stop(event):
        if event["phase"] == "adaptive":
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        optimizer.optimize_project(SRC, run, config(), verify_cli=False, autonomous=True,
                                   checkpoint_search=True, on_event=stop)
    file = run / dc.SEARCH_FILENAME

    def retry(name, cfg=None, verify=False, **kw):
        return optimizer.optimize_project(SRC, tmp_path / name, cfg or config(), verify_cli=verify,
                                          resume_search=run, **kw)

    with pytest.raises(ValueError, match="SHA-256"):
        retry("wrong-hash", expected_checkpoint_sha256="0" * 64)
    with pytest.raises(ValueError, match="combine"):
        retry("both", resume_delivery=run)
    with pytest.raises(ValueError, match="verification"):
        retry("mode", verify=True)
    with pytest.raises(ValueError, match="configuration"):
        retry("new-method", cfg=config().with_search("nsga2"))
    with pytest.raises(ValueError, match="memory"):
        retry("prior", memory_dir=tmp_path / "memory")
    initial = file.read_bytes()
    body = read(file)
    body["search_state"]["frames"][0]["queue"].reverse()
    file.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValueError, match="content changed"):
        retry("corrupt")
    body.pop("content_sha256")
    body["content_sha256"] = dc._digest(body)
    file.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(ValueError, match="queue diverged"):
        retry("queue")
    file.write_bytes(initial)
    candidate = next(r for r in body["candidates"][1:] if r.get("files"))
    _change_trace(optimizer.Tx(run / "candidates" / candidate["id"]))
    with pytest.raises(ValueError, match="Frozen candidate"):
        retry("edited")


def test_interrupted_editor_resumes_from_pre_repour_snapshot(tmp_path):
    from test_official_signoff_day1 import _dynamic_pour_fixture, _RepourDesktopBridge
    src, hashes, cfg = _dynamic_pour_fixture(tmp_path)

    class Interrupted(_RepourDesktopBridge):
        def verify_and_render_with_cli(self, project_dir, **kwargs):
            super().verify_and_render_with_cli(project_dir, **kwargs)
            raise KeyboardInterrupt

    run = tmp_path / "stop"
    with pytest.raises(KeyboardInterrupt):
        optimizer.optimize_project(src, run, cfg, autonomous=True, bridge=Interrupted(), checkpoint_search=True)
    old = optimizer._hashes(run)
    assert not (run / dc.FILENAME).exists()
    bridge = _RepourDesktopBridge()
    retry = optimizer.optimize_project(src, tmp_path / "next", cfg, bridge=bridge, resume_search=run)
    assert retry["delivery"]["signed_off"] and retry["official"]["post_save_verified"]
    assert retry["search_checkpoint"]["reused"]["adaptive"] > 0
    assert optimizer._hashes(run) == old and optimizer._hashes(src) == hashes


def test_mcp_plain_search_restores_without_repeating_an_edit(tmp_path, monkeypatch):
    from physpcb.mcp_server import call_tool
    cfg = config()
    data = read(CFG)
    data["optimization"] = {"max_candidates": 1, "max_rounds": 1, "workers": 1}
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(data), encoding="utf-8")
    out = tmp_path / "run"

    def call(path, **kw):
        args = dict(project_path=str(SRC), output_dir=str(path), config_path=str(cfg_file),
                    verify_cli=False, handoff=True, expected_pcb_uuid=cfg.pcb_uuid, **kw)
        return json.loads(call_tool("heal_pcb", args)["content"][0]["text"])

    original = call(out, checkpoint_search=True)
    monkeypatch.setattr(optimizer, "_dispatch_operator", lambda *a: pytest.fail("Repeated edit"))
    retry = call(tmp_path / "retry", resume_search=str(out),
                 expected_checkpoint_sha256=original["search_checkpoint"]["sha256"])
    assert retry["best_sha256"] == original["best_sha256"]
    assert retry["search_checkpoint"]["reused"]["edit"] >= 1 and not retry["can_release"]
