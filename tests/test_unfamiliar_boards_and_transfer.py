"""Day 4 regression suite: unfamiliar board physics fixes, cross-board experience transfer,
same-version cloud model attribution, and archived evidence / secret hygiene checks."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from physpcb.agent import ablation
from physpcb.agent.optimizer import _required_return_stitch_sites
from physpcb.agent.search_experience import diagnose_transfer, validate
from physpcb.models import PcbProjectModel, TrackModel
from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.physics.loop_return import GND_NET_RE, GeodesicReturnMetric
from physpcb.project_config import load_project_config

ROOT = Path(__file__).resolve().parents[1]
CASE3_SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CASE3_CFG = ROOT / "docs/physpcb.case3.json"


def test_diagnose_transfer_covers_hit_and_all_miss_reasons():
    target = dict(
        layers=2, width_mil=12.0, tracks=18, vias=0, loads=2,
        current_a=0.6, voltage_v=3.3, copper_oz=1.0,
    )
    similar_hit = dict(
        schema=1,
        profile=dict(layers=2, width_mil=20.0, tracks=26, vias=1, loads=2,
                     current_a=1.0, voltage_v=3.3, copper_oz=1.0),
        wins=[dict(strategy="widen_trace_in_corridor", width_ratios={"target_width_mil": 1.5},
                   counts={}, signed_off=True)],
    )
    far_miss = dict(
        schema=1,
        profile=dict(layers=2, width_mil=20.0, tracks=6, vias=3, loads=2,
                     current_a=1.5, voltage_v=7.4, copper_oz=1.0),
        wins=[dict(strategy="add_parallel_layer_shunt", width_ratios={"shunt_width_mil": 1.1},
                   counts={"vias_per_end": 2}, signed_off=False)],
    )
    missing_op = dict(
        schema=1,
        profile=dict(target),
        wins=[dict(strategy="bridge_pour_neck", width_ratios={}, counts={}, signed_off=False)],
    )
    empty_wins = dict(schema=1, profile=dict(target), wins=[])
    local_plans = [("widen_trace_in_corridor", {"track_ids": ["t1"], "target_width_mil": 18.0})]

    diag = diagnose_transfer(
        target,
        [similar_hit, far_miss, missing_op, empty_wins],
        local_plans,
        source_labels=["hit.json", "far.json", "noop.json", "empty.json"],
    )
    assert diag["records_checked"] == 4
    assert diag["matched_records"] == 1
    assert diag["missed_records"] == 3
    assert diag["matched_strategies"] == ["widen_trace_in_corridor"]

    by_src = {e["source"]: e for e in diag["entries"]}
    assert by_src["hit.json"]["matched"] is True
    assert by_src["hit.json"]["similarity"] >= 0.50
    assert by_src["hit.json"]["miss_reason"] is None

    assert by_src["far.json"]["matched"] is False
    assert by_src["far.json"]["similarity"] < 0.50
    assert by_src["far.json"]["miss_reason"] == "similarity_below_threshold"
    assert by_src["far.json"]["top_divergence_features"]

    assert by_src["noop.json"]["matched"] is False
    assert by_src["noop.json"]["miss_reason"] == "no_matching_local_operator"

    assert by_src["empty.json"]["matched"] is False
    assert by_src["empty.json"]["miss_reason"] == "empty_wins"


def test_ablation_records_cross_board_hit_miss_and_markdown(tmp_path):
    cfg = load_project_config(CASE3_SRC, CASE3_CFG)
    fast_cfg = replace(cfg, optimization=replace(cfg.optimization, workers=1, max_candidates=2, max_rounds=1))

    # Build one matching experience (same rough profile as case3) and one far experience (Volti Audio profile)
    hit_exp = tmp_path / "exp_hit.json"
    hit_exp.write_text(json.dumps(dict(
        schema=1,
        profile=dict(layers=2, width_mil=12.0, tracks=3, vias=0, loads=1,
                     current_a=5.0, voltage_v=12.0, copper_oz=1.0),
        wins=[dict(strategy="widen_and_shunt", width_ratios={"target_width_mil": 1.5, "shunt_width_mil": 1.2},
                   counts={"vias_per_end": 2}, signed_off=False)],
    )), encoding="utf-8")
    miss_exp = tmp_path / "exp_miss.json"
    miss_exp.write_text(json.dumps(dict(
        schema=1,
        profile=dict(layers=6, width_mil=50.0, tracks=80, vias=40, loads=8,
                     current_a=0.1, voltage_v=1.8, copper_oz=2.0),
        wins=[dict(strategy="widen_trace_in_corridor", width_ratios={"target_width_mil": 1.5},
                   counts={}, signed_off=False)],
    )), encoding="utf-8")

    # 1) Pure miss -> NO_MEMORY_MATCH guarded
    res_miss = ablation.compare(CASE3_SRC, tmp_path / "run_miss", fast_cfg, experience=[str(miss_exp)])
    et_miss = res_miss["experience_transfer"]
    assert et_miss["matched_records"] == 0 and et_miss["missed_records"] == 1
    assert et_miss["impact_vs_autonomous"]["memory_arm_state"] == "NO_MEMORY_MATCH"
    assert et_miss["impact_vs_autonomous"]["effect"] == "no_match_guarded"
    md_miss = (tmp_path / "run_miss" / "ablation.md").read_text(encoding="utf-8")
    assert "跨工程经验迁移实测" in md_miss
    assert "similarity_below_threshold" in md_miss

    # 2) Combined hit + miss -> autonomous_memory retrieves the hit while blocking the miss
    res_both = ablation.compare(CASE3_SRC, tmp_path / "run_both", fast_cfg, experience=[str(miss_exp), str(hit_exp)])
    et_both = res_both["experience_transfer"]
    assert et_both["records_checked"] == 2
    assert et_both["matched_records"] == 1 and et_both["missed_records"] == 1
    assert et_both["impact_vs_autonomous"]["memory_arm_state"] == "COMPLETED"
    assert et_both["impact_vs_autonomous"]["retrieved_count"] >= 1
    md_both = (tmp_path / "run_both" / "ablation.md").read_text(encoding="utf-8")
    assert "exp_hit.json" in md_both and "exp_miss.json" in md_both


def test_ablation_model_comparison_distinguishes_live_decisions_and_rule_takeover(tmp_path, monkeypatch):
    cfg = load_project_config(CASE3_SRC, CASE3_CFG)
    fast_cfg = replace(cfg, optimization=replace(cfg.optimization, workers=1, max_candidates=2, max_rounds=1))

    class _FakeLLM:
        def __init__(self, key):
            self.key = key
            self.configured = True
            self.spec = SimpleNamespace(vendor=key, model=f"{key}-mock")

        def complete_json(self, system, prompt):
            if self.key == "glm":
                raise RuntimeError("simulated_timeout_no_leak")
            ctx = json.loads(prompt)
            if "operators" in ctx:
                return dict(tool=ctx["tools"][0], operators=ctx["operators"][:2])
            return dict(operator="DONE")

    monkeypatch.setattr(ablation, "UnifiedLLMClient", _FakeLLM)
    res = ablation.compare(CASE3_SRC, tmp_path / "llm_cmp", fast_cfg, providers=["deepseek", "glm"])
    assert "simulated_timeout_no_leak" not in json.dumps(res)

    mc = res["model_comparison"]
    assert mc["total_llm_arms"] == 4
    assert mc["completed_without_fallback"] == 2
    assert mc["fallback_arms"] == 2
    by_id = {e["arm_id"]: e for e in mc["entries"]}
    assert by_id["llm_deepseek"]["state"] == "COMPLETED" and not by_id["llm_deepseek"]["rule_takeover"]
    assert by_id["llm_hybrid_deepseek"]["state"] == "COMPLETED" and by_id["llm_hybrid_deepseek"]["llm_decisions"] >= 1
    assert by_id["llm_glm"]["state"] == "FALLBACK" and by_id["llm_glm"]["rule_takeover"] is True
    assert by_id["llm_hybrid_glm"]["state"] == "FALLBACK" and by_id["llm_hybrid_glm"]["rule_takeover"] is True
    # Distinct providers must not clobber each other in per_arm frozen comparison
    per_arm = res["frozen_selection_comparison"]["per_arm"]
    assert "llm_hybrid_deepseek" in per_arm and "llm_hybrid_glm" in per_arm

    md = (tmp_path / "llm_cmp" / "ablation.md").read_text(encoding="utf-8")
    assert "同版本云端模型决策与规则接管对照" in md
    assert "deepseek-mock" in md and "glm-mock" in md


def test_isolated_ground_domain_detection_and_ref_net_stitching():
    for net in ("GND", "AGND", "DGND", "PGND", "GND_ISO", "ISO_GND", "GND_SYS", "GNDA", "GNDD", "GND_PWR"):
        assert GND_NET_RE.match(net), f"Expected ground regex to match {net}"
    for sig in ("5V_SYS", "DMX_DP", "VCC", "SDA"):
        assert not GND_NET_RE.match(sig), f"Did not expect ground regex to match {sig}"

    cfg = load_project_config(CASE3_SRC, CASE3_CFG)
    finding = SimpleNamespace(
        code="SPLIT_PLANE_CROSSING",
        net_name="DMX_DP",
        title="DMX_DP split plane crossing",
        target_ids=["tr_dmx_1"],
        location_mil=(1400.0, -500.0),
    )
    geo = GeodesicReturnMetric(
        track_id="tr_dmx_1",
        net_name="DMX_DP",
        sig_layer=1,
        ref_layer=2,
        direct_len_mm=5.0,
        geodesic_len_mm=14.0,
        detour_ratio=2.8,
        extra_inductance_nh=10.5,
        disconnected_planes=True,
        ref_net="GND_ISO",
    )
    fake_snap = SimpleNamespace(
        loop_return=SimpleNamespace(
            findings=[finding],
            geodesic_detours=[geo],
            layer_transitions=[],
        ),
    )
    sites = _required_return_stitch_sites(fake_snap, cfg)
    assert len(sites) == 1
    assert sites[0]["gnd_net"] == "GND_ISO"
    assert sites[0]["location_mil"] == [1400.0, -500.0]


def test_dfm_acute_angle_ignores_metric_rounding_of_45_degree_chamfer(tmp_path):
    proj = PcbProjectModel(
        project_dir=tmp_path,
        epcb2_path=tmp_path / "test.epcb2",
        pcb_doc_uuid="test-45deg",
        board_outline=[(0.0, 0.0), (1000.0, 0.0), (1000.0, 1000.0), (0.0, 1000.0)],
    )
    # Two segments forming 44.996° (typical 4-decimal mil rounding of a 45° chamfer) -> must NOT flag
    proj.tracks["t1"] = TrackModel(
        line_id="t1", ticket=1, net_name="NET1", layer_id=1,
        start_x=100.0, start_y=100.0, end_x=200.0, end_y=100.0, width=10.0,
    )
    proj.tracks["t2"] = TrackModel(
        line_id="t2", ticket=2, net_name="NET1", layer_id=1,
        start_x=200.0, start_y=100.0, end_x=100.0, end_y=199.985, width=10.0,  # ~44.9957° interior angle
    )
    rep_ok = analyze_dfm_geometry(proj)
    assert not any(f.code == "ACUTE_ACID_TRAP" for f in rep_ok.findings)

    # Genuine 30° acute trap -> MUST flag
    proj.tracks["t3"] = TrackModel(
        line_id="t3", ticket=3, net_name="NET2", layer_id=1,
        start_x=400.0, start_y=400.0, end_x=500.0, end_y=400.0, width=10.0,
    )
    proj.tracks["t4"] = TrackModel(
        line_id="t4", ticket=4, net_name="NET2", layer_id=1,
        start_x=500.0, start_y=400.0, end_x=413.4, end_y=450.0, width=10.0,  # ~30° acute interior angle
    )
    rep_bad = analyze_dfm_geometry(proj)
    assert any(f.code == "ACUTE_ACID_TRAP" and f.net_name == "NET2" for f in rep_bad.findings)


def test_archived_day4_artifacts_integrity_and_zero_secret_leaks():
    # Validate portable experience schemas
    exp_maze = validate(json.loads((ROOT / "docs/experience-maze.json").read_text(encoding="utf-8")))
    exp_volti = validate(json.loads((ROOT / "docs/experience-volti_dmx_d3v3.json").read_text(encoding="utf-8")))
    assert exp_maze["wins"] and exp_volti["wins"]

    # Validate Volti Ext DMX (miss) & Volti Ext Audio (hit + miss) archived comparisons
    dmx = json.loads((ROOT / "docs/ablation-volti_dmx.json").read_text(encoding="utf-8"))
    assert dmx["pcb_uuid"] == "778455304c5fd696"
    assert dmx["experience_transfer"]["matched_records"] == 0
    assert dmx["experience_transfer"]["missed_records"] == 1
    assert dmx["experience_transfer"]["impact_vs_autonomous"]["memory_arm_state"] == "NO_MEMORY_MATCH"

    audio = json.loads((ROOT / "docs/ablation-volti_audio.json").read_text(encoding="utf-8"))
    assert audio["pcb_uuid"] == "f1937877bdb9a2d6"
    assert audio["experience_transfer"]["records_checked"] == 2
    assert audio["experience_transfer"]["matched_records"] == 1
    assert audio["experience_transfer"]["missed_records"] == 1
    assert audio["experience_transfer"]["impact_vs_autonomous"]["memory_arm_state"] == "COMPLETED"
    assert audio["experience_transfer"]["impact_vs_autonomous"]["delta_changed_copper_mm2"] < 0

    # Validate same-version live cloud model comparison archives
    for fname, expected_uuid in (
        ("ablation-maze-llm.json", "fda2ba1555e9ca0d"),
        ("ablation-volti_dmx-llm.json", "778455304c5fd696"),
    ):
        data = json.loads((ROOT / "docs" / fname).read_text(encoding="utf-8"))
        assert data["pcb_uuid"] == expected_uuid
        mc = data["model_comparison"]
        assert mc["total_llm_arms"] == 4
        assert mc["total_llm_calls"] == mc["total_llm_decisions"] > 0
        assert {e["provider"] for e in mc["entries"]} == {"deepseek", "glm"}

    # Strict zero-secret-leak scan across all docs JSON and Markdown files
    secret_patterns = [
        re.compile(r"sk-[A-Za-z0-9]{16,}"),
        re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{12,}\b"),
        re.compile(r"ark-[0-9a-f-]{20,}"),
        re.compile(r"bce-v3/"),
    ]
    for path in list((ROOT / "docs").glob("*.json")) + list((ROOT / "docs").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        for pat in secret_patterns:
            assert not pat.search(text), f"Potential secret leak matching {pat.pattern} in {path}"
