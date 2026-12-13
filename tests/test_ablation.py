"""Independent solver replay, model attribution and reproducibility of v1.6 comparisons."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from physpcb import cli
from physpcb.agent import ablation
from physpcb.project_config import load_project_config

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


@pytest.fixture
def config():
    cfg = load_project_config(SRC, CONFIG)
    return replace(cfg, optimization=replace(cfg.optimization, workers=1, max_candidates=2, max_rounds=1))


def test_file_bound_comparison_source_and_corners(tmp_path, config):
    out = tmp_path/"trial"
    before = ablation._hashes(SRC)
    result = ablation.compare(SRC, out, config)
    assert ablation._hashes(SRC) == before
    assert result["complete"] and not result["signed_off"]
    assert [r["mode"] for r in result["arms"]] == ["rules","hybrid","autonomous"]
    for row in result["arms"]:
        assert row["input_sha256"] == result["original_sha256"]
        assert [c["name"] for c in row["corners"]] == [c.name for c in config.optimization.corners]
        assert row["worst"]["drop_mv"] == max(c["drop_mv"] for c in row["corners"])
        assert row["passed"] == (not row["failed"])
        assert row["disturbance"]["changed_copper_mm2"] >= 0
    assert json.loads((out/"ablation.json").read_text(encoding="utf-8")) == result
    with pytest.raises(FileExistsError):
        ablation.compare(SRC, out, config)


class _Model:
    configured = True
    spec = SimpleNamespace(vendor="Example",model="test")

    def __init__(self, name):
        self.name = name
        self.configured = name != "anthropic"

    def complete_json(self, system, prompt):
        if self.name == "deepseek":
            raise ValueError("must_not_leak")
        context = json.loads(prompt)
        if "operators" in context:
            return dict(tool=context["tools"][0], operators=context["operators"][:1])
        return dict(operator="DONE")


def test_unavailable_fallback_and_live_attribution(tmp_path, config, monkeypatch):
    monkeypatch.setattr(ablation, "UnifiedLLMClient", _Model)
    arms = [("llm","anthropic",()), ("llm","deepseek",()), ("llm_hybrid","deepseek",()),
            ("llm","openai",()), ("llm_hybrid","openai",())]
    monkeypatch.setattr(ablation, "_arms", lambda *_: arms)
    result = ablation.compare(SRC, tmp_path/"mock", config)
    assert not result["complete"] and not result["all_offline_passed"]
    assert "must_not_leak" not in json.dumps(result)
    assert [r["state"] for r in result["arms"]] == [
        "UNAVAILABLE","FALLBACK","FALLBACK","COMPLETED","COMPLETED"]
    assert not any(r["comparable"] or r["passed"] for r in result["arms"][:3])
    assert all(r["llm_calls"] == r["llm_decisions"] > 0 for r in result["arms"][3:])


def test_audit_rejects_substituted_hash_and_missed_memory(tmp_path, config, monkeypatch):
    def fake(mode, src, output, config, client, paths):
        digest = ablation.sha256_file(next(src.glob("pcb/*.epcb2")))
        return src, digest if paths else "0"*64, {}, dict(retrieved=0)
    monkeypatch.setattr(ablation, "_execute", fake)
    monkeypatch.setattr(ablation, "_arms", lambda *_: [("rules",None,()), ("autonomous_memory",None,("history",))])
    result = ablation.compare(SRC, tmp_path/"failures", config)
    assert [r["state"] for r in result["arms"]] == ["ERROR","NO_MEMORY_MATCH"]
    assert not result["complete"]


def test_cli_rejects_missing_configuration_or_duplicate_vendors(tmp_path):
    path = tmp_path/"ablation"
    assert cli.main(["ablate", str(SRC), "--config", str(CONFIG), "--out", str(path),
                     "--providers", "openai,OpenAI"]) == 2
    assert cli.main(["ablate", str(SRC), "--config", str(tmp_path/"missing"), "--out", str(path)]) == 2
    assert not path.exists()


@pytest.mark.parametrize("complete,passed,strict,code", [
    (False, False, False, 1),
    (True, False, False, 0),
    (True, False, True, 1),
    (True, True, True, 0),
])
def test_strict_ablation_exit(complete, passed, strict, code, tmp_path, monkeypatch):
    monkeypatch.setattr(ablation, "compare", lambda *a, **kw: dict(complete=complete, all_offline_passed=passed))
    assert cli.main(["ablate", str(SRC), "--config", str(CONFIG), "--out", str(tmp_path/"test"),
                     *(["--strict"] if strict else [])]) == code
