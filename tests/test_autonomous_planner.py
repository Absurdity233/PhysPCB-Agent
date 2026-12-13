"""Planner tools may influence experiment order, never physical acceptance."""
import json
from pathlib import Path

import pytest

from physpcb.agent import optimizer
from physpcb.agent.evaluator import load_benchmark_cases
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.corners import SearchOptions
from physpcb.project_config import ProjectConfig
from physpcb.tx_engine import sha256_file

ROOT = Path(__file__).resolve().parents[1]


def case(number, budget=2, rounds=1):
    item = next(c for c in load_benchmark_cases(ROOT/"cases") if c["case_id"].startswith(f"case{number}_"))
    folder = Path(item["_case_dir"])/"project"
    board = parse_epcb2(folder)
    config = ProjectConfig(folder, board.pcb_doc_uuid, PowerSpec(**item["power_spec"]), ConstraintLock(**item["lock"]),
                          stackup_code=item["stackup_code"], pour_net=item.get("pour_net"),
                          pour_source_xy=item.get("pour_source_xy"), pour_loads=item.get("pour_loads"),
                          optimization=SearchOptions(max_candidates=budget, max_rounds=rounds))
    return folder, config


class Model:
    configured = True

    def __init__(self):
        self.contexts = []

    def complete_json(self, prompt, payload):
        ctx = json.loads(payload)
        self.contexts.append(ctx)
        assert "c3010000" not in payload
        if len(self.contexts) == 1:
            return dict(tool="measure_corridor", operators=["push_shove_corridor", "widen_trace_in_corridor"])
        return dict(tool="via_clearance", operators=["widen_and_shunt"])


def test_model_guides_replanning_and_cannot_bypass_file_replay(tmp_path):
    src, config = case(3, budget=4, rounds=2)
    events = []
    llm = Model()
    result = optimizer.optimize_project(src, tmp_path/"llm", config, llm_client=llm,
                                        on_event=events.append, verify_cli=False)
    trace = result["exploration"]["agent"]
    assert trace["llm_calls"] == trace["llm_decisions"] == 2
    assert trace["fallback_count"] == 0
    assert llm.contexts[1]["failures"]["locked"] >= 1
    assert llm.contexts[1]["previous_probe"] == trace["rounds"][0]["probe"]
    assert trace["rounds"][0]["probe"]["constrained"]
    assert trace["rounds"][1]["probe"]["available_sites"]
    assert events == trace["events"]
    assert [e["seq"] for e in events] == list(range(1, len(events)+1))
    assert [e["phase"] for e in events[-2:]] == ["selection", "delivery"]
    assert result["candidates"][1]["strategy"] == "push_shove_corridor"
    assert result["candidates"][1]["rolled_back"]
    best = next(r for r in result["candidates"] if r["id"] == result["selected"])
    assert best["strategy"] == "widen_and_shunt"
    assert best["file_verified"] and best["fidelity"] == "full"
    assert result["delivery"]["offline_passed"] and not result["delivery"]["signed_off"]
    clean = optimizer.optimize_project(result["best_project"], tmp_path/"clean", config,
                                       llm_client=llm, verify_cli=False)
    assert len(llm.contexts) == 2
    assert clean["selected"] == "original"
    assert clean["best_sha256"] == result["best_sha256"]
    assert clean["delivery"]["offline_passed"]


@pytest.mark.parametrize("bad", ["extra_fields", "bad_operator", "exception"])
def test_untrusted_model_is_redacted_and_falls_back(tmp_path, bad):
    class Untrusted(Model):
        def complete_json(self, prompt, payload):
            if bad == "exception":
                raise RuntimeError("do-not-echo")
            if bad == "extra_fields":
                return dict(tool="via_clearance", operators=["widen_and_shunt"], params="do-not-echo")
            return dict(tool="via_clearance", operators=["do-not-echo"])

    src, config = case(3, budget=1)
    out = tmp_path/"fallback"
    result = optimizer.optimize_project(src, out, config, llm_client=Untrusted(), verify_cli=False)
    trace = result["exploration"]["agent"]
    assert trace["llm_calls"] == trace["fallback_count"] == 1
    assert not trace["llm_decisions"]
    assert trace["rounds"][0]["source"] == "fallback"
    assert result["candidates"][1]["strategy"] == "widen_trace_in_corridor"
    for artifact in ("optimization.json", "optimization.html", "experience.json"):
        assert "do-not-echo" not in (out/artifact).read_text(encoding="utf-8")


def test_signal_and_power_repair_share_one_transaction(tmp_path):
    src, config = case(2)
    result = optimizer.optimize_project(src, tmp_path/"signal", config, autonomous=True, verify_cli=False)
    trace = result["exploration"]["agent"]
    assert trace["rounds"][0]["tool"] == "impedance"
    assert trace["rounds"][0]["probe"]["mismatches"] > 0
    best = next(r for r in result["candidates"] if r["id"] == result["selected"])
    assert best["strategy"] == "widen_reroute_tune"
    assert result["delivery"]["offline_passed"]
    assert all(c["impedance"] == c["dfm"] == 0 for c in best["corners"])


def test_failed_second_step_rolls_back_the_first(tmp_path, monkeypatch):
    src, config = case(1, budget=1)
    original = optimizer._dispatch_operator
    def fail(tx, op, params):
        if op == "bridge_pour_neck":
            raise ValueError("simulated second stage failure")
        return original(tx, op, params)
    monkeypatch.setattr(optimizer, "_dispatch_operator", fail)
    out = tmp_path/"failed"
    result = optimizer.optimize_project(src, out, config, autonomous=True, verify_cli=False)
    trace = result["exploration"]["agent"]
    assert trace["rounds"][0]["tool"] == "refine_pour"
    assert trace["rounds"][0]["probe"]["peak_j_a_mm2"] > 0
    row = next(r for r in result["candidates"] if r["strategy"] == "widen_and_bridge")
    assert row["rolled_back"] and not row["eligible"] and "sha256" not in row
    project = parse_epcb2(out/"candidates"/row["id"])
    assert sha256_file(project.epcb2_path) == result["original_sha256"]
    assert result["selected"] == "original" and not result["delivery"]["offline_passed"]


def test_no_model_call_or_candidate_for_unverifiable_locked_board(tmp_path):
    src, config = case(4)
    llm = Model()
    result = optimizer.optimize_project(src, tmp_path/"blocked", config, llm_client=llm, verify_cli=False)
    assert not llm.contexts
    assert len(result["candidates"]) == 1
    assert result["selected"] == "original"
    assert result["best_sha256"] == result["original_sha256"]
    assert not result["delivery"]["offline_passed"]
