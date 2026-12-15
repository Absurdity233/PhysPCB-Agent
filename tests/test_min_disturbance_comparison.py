"""Day 3 acceptance tests: frozen-pool margin-first vs disturbance-first selection comparison,
end-to-end screening/failure/cache/timing telemetry, and explicit search-method attribution."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from physpcb import cli
from physpcb.agent import ablation
from physpcb.agent.ablation import (
    _analyze_search_attribution,
    compare_selection_policies,
    render_ablation_markdown,
)
from physpcb.models import PowerSpec
from physpcb.project_config import load_project_config

ROOT = Path(__file__).resolve().parents[1]
CASE3_SRC = ROOT / "cases/case3_narrow_corridor_rollback/project"
CASE3_CFG = ROOT / "docs/physpcb.case3.json"


def _make_frozen_row(
    cid: str,
    *,
    strategy: str = "widen_and_shunt",
    drop_mv: float,
    temp_c: float,
    added_mm2: float,
    removed_mm2: float = 0.0,
    vias: int = 8,
    within_limits: bool = True,
    source_arm: str = "hybrid",
    geom_key: str | None = None,
) -> dict:
    cost = round(added_mm2 + 2.0 * removed_mm2 + vias, 6)
    gk = geom_key or f"geom_{cid}"
    return {
        "id": cid,
        "source_arm": source_arm,
        "strategy": strategy,
        "sha256": f"sha_{cid}".ljust(64, "0"),
        "geometry_sha256": gk,
        "eligible": True,
        "fidelity": "full",
        "file_verified": True,
        "edits": 10,
        "reasons": [],
        "objectives": {
            "drop_mv": drop_mv,
            "temp_c": temp_c,
            "dfm": 0,
            "edits": 10,
            "overloads": 0,
            "return_path": 0,
        },
        "corners": [
            {
                "name": "peak_thin",
                "verified": True,
                "within_limits": within_limits,
                "drop_mv": drop_mv,
                "temp_c": temp_c,
                "dfm": 0,
                "impedance": 0,
                "return_path_violations": 0,
                "element_violations": [],
            }
        ],
        "disturbance": {
            "cost": cost,
            "added_copper_mm2": added_mm2,
            "removed_copper_mm2": removed_mm2,
            "changed_copper_mm2": round(added_mm2 + removed_mm2, 6),
            "via_changes": vias,
            "changed_tracks": 8,
            "moved_components": 0,
            "retained_pct": 100.0 if removed_mm2 == 0 else 95.0,
        },
    }


def test_frozen_pool_selection_separates_margin_first_vs_disturbance_first():
    spec = PowerSpec(net_name="VBUS_PWR", max_drop_mv=60.0, max_temp_rise_c=30.0)
    pool = [
        # Non-compliant candidate with lowest disturbance MUST be excluded by both selectors
        _make_frozen_row("c_bad", drop_mv=64.0, temp_c=31.5, added_mm2=20.0, vias=0, within_limits=False),
        # Compliant low-disturbance candidate (single-layer widening, 0 vias)
        _make_frozen_row("c_min", strategy="widen_trace_in_corridor", drop_mv=54.0, temp_c=24.0, added_mm2=35.0, removed_mm2=0.0, vias=0),
        # Compliant high-margin candidate (parallel shunt, 16 vias, small removal)
        _make_frozen_row("c_max", strategy="add_parallel_layer_shunt", drop_mv=24.0, temp_c=12.0, added_mm2=75.0, removed_mm2=2.5, vias=16),
        # Duplicate geometry of c_min from another arm should deduplicate and merge source_arms
        _make_frozen_row("c_min_dup", strategy="widen_trace_in_corridor", drop_mv=54.0, temp_c=24.0, added_mm2=35.0, removed_mm2=0.0, vias=0, source_arm="nsga2", geom_key="geom_c_min"),
    ]
    res = compare_selection_policies(pool, spec, pool_label="unit_frozen_pool")

    assert res["total_full_verified"] == 3  # deduplicated
    assert res["compliant_count"] == 2
    assert res["same_candidate"] is False
    assert res["selection_effect"] == "observed"

    mf = res["margin_first"]
    df = res["disturbance_first"]
    assert mf["strategy"] == "add_parallel_layer_shunt"
    assert mf["drop_mv"] == pytest.approx(24.0)
    assert mf["drop_margin_mv"] == pytest.approx(36.0)
    assert mf["temp_margin_c"] == pytest.approx(18.0)
    assert mf["added_copper_mm2"] == pytest.approx(75.0)
    assert mf["removed_copper_mm2"] == pytest.approx(2.5)
    assert mf["via_changes"] == 16

    assert df["strategy"] == "widen_trace_in_corridor"
    assert df["drop_mv"] == pytest.approx(54.0)
    assert df["drop_margin_mv"] == pytest.approx(6.0)
    assert df["temp_margin_c"] == pytest.approx(6.0)
    assert df["added_copper_mm2"] == pytest.approx(35.0)
    assert df["removed_copper_mm2"] == pytest.approx(0.0)
    assert df["via_changes"] == 0
    assert sorted(df["source_arms"]) == ["hybrid", "nsga2"]

    dl = res["delta_disturbance_minus_margin"]
    assert dl["drop_mv"] == pytest.approx(30.0)
    assert dl["drop_margin_mv"] == pytest.approx(-30.0)
    assert dl["temp_margin_c"] == pytest.approx(-12.0)
    assert dl["added_copper_mm2"] == pytest.approx(-40.0)
    assert dl["removed_copper_mm2"] == pytest.approx(-2.5)
    assert dl["via_changes"] == -16
    assert dl["disturbance_cost"] == pytest.approx(35.0 - (75.0 + 5.0 + 16.0))


def test_frozen_pool_handles_same_winner_and_empty_compliant_honestly():
    spec = PowerSpec(net_name="VBUS_PWR", max_drop_mv=60.0, max_temp_rise_c=30.0)
    # Single compliant candidate
    one = compare_selection_policies([_make_frozen_row("c1", drop_mv=40.0, temp_c=18.0, added_mm2=30.0, vias=4)], spec)
    assert one["same_candidate"] is True
    assert one["selection_effect"] == "none_same_winner"

    # Zero compliant candidates
    none = compare_selection_policies(
        [_make_frozen_row("c_fail", drop_mv=70.0, temp_c=35.0, added_mm2=25.0, within_limits=False)],
        spec,
    )
    assert none["compliant_count"] == 0
    assert none["margin_first"] is None and none["disturbance_first"] is None
    assert none["selection_effect"] == "insufficient_compliant_candidates"


def test_search_method_attribution_explicitly_reports_indistinguishable_gain():
    spec = PowerSpec(net_name="VBUS_PWR", max_drop_mv=60.0, max_temp_rise_c=30.0)
    # Two methods trade off different ends of the front (no consistent winner); hybrid beats neither
    c_low = _make_frozen_row("c_low", drop_mv=48.0, temp_c=22.0, added_mm2=30.0, vias=0, source_arm="autonomous")
    c_mid = _make_frozen_row("c_mid", drop_mv=35.0, temp_c=17.0, added_mm2=50.0, vias=8, source_arm="hybrid")
    c_hi = _make_frozen_row("c_hi", drop_mv=25.0, temp_c=13.0, added_mm2=65.0, vias=8, source_arm="nsga2")

    per_arm = {
        "hybrid": compare_selection_policies([c_mid], spec),
        "nsga2": compare_selection_policies([c_hi, c_mid], spec),
        "autonomous": compare_selection_policies([c_low, c_mid], spec),
    }
    pooled = compare_selection_policies([c_low, c_mid, c_hi], spec)
    arms = [{"mode": m, "comparable": True} for m in ("hybrid", "nsga2", "autonomous")]

    attr = _analyze_search_attribution(per_arm, pooled, arms)
    assert attr["disturbance_selection_effect"] == "observed"
    assert attr["consistent_search_method_winner"] is None
    assert attr["hybrid_outperforms_single_methods"] is False
    assert attr["search_method_gain_distinguishable"] is False
    assert "无法分辨" in attr["summary"]


def test_end_to_end_ablation_with_search_methods_records_telemetry_and_frozen_pool(tmp_path: Path):
    cfg = load_project_config(CASE3_SRC, CASE3_CFG)
    cfg = replace(cfg, optimization=replace(cfg.optimization, workers=1, max_candidates=2, max_rounds=2))
    out = tmp_path / "case3_cmp"
    md_out = tmp_path / "custom_report.md"

    before_hashes = ablation._hashes(CASE3_SRC)
    result = ablation.compare(CASE3_SRC, out, cfg, include_search_methods=True)
    assert ablation._hashes(CASE3_SRC) == before_hashes
    assert result["complete"] is True
    assert [a["mode"] for a in result["arms"]] == ["rules", "hybrid", "bayesian", "nsga2", "autonomous"]

    for arm in result["arms"]:
        assert arm["margins"] is not None
        assert "drop_margin_mv" in arm["margins"] and "temp_margin_c" in arm["margins"]
        assert "added_copper_mm2" in arm["disturbance"]
        assert "removed_copper_mm2" in arm["disturbance"]
        assert "via_changes" in arm["disturbance"]
        if arm["mode"] != "rules":
            cnt = arm["counts"]
            for key in ("attempted", "edit_failed", "duplicates", "coarse", "adaptive", "full", "full_rejected"):
                assert key in cnt
            cs = arm["cache_stats"]
            assert "rail_cache" in cs and "geometry_cache" in cs
            assert cs["rail_cache"]["total"] >= 1
            assert cs["geometry_cache"]["items_rebuilt"] >= 1
            tm = arm["timings_s"]
            for key in ("baseline_s", "trial_edit_s", "coarse_s", "adaptive_s", "full_s", "total_s"):
                assert key in tm and tm[key] >= 0.0
            assert tm["total_s"] > 0.0

    pooled = result["frozen_selection_comparison"]["pooled"]
    assert pooled["total_full_verified"] >= 1
    assert pooled["compliant_count"] >= 1
    assert pooled["margin_first"] is not None and pooled["disturbance_first"] is not None
    assert "search_method_gain_distinguishable" in result["search_method_attribution"]

    md_text = (out / "ablation.md").read_text(encoding="utf-8")
    assert "冻结同一批全工况复验候选" in md_text
    assert "RailCache 命中/总计" in md_text
    assert "归因结论" in md_text

    md_out.write_text(render_ablation_markdown(result), encoding="utf-8")
    assert md_out.read_text(encoding="utf-8") == md_text

    # CLI flag smoke test with --report-md on a minimal config
    cli_out = tmp_path / "cli_out"
    cli_md = tmp_path / "cli_report.md"
    mini_cfg = tmp_path / "mini.json"
    body = json.loads(CASE3_CFG.read_text(encoding="utf-8"))
    body["optimization"] = {"workers": 1, "max_candidates": 2, "max_rounds": 1}
    mini_cfg.write_text(json.dumps(body), encoding="utf-8")
    rc = cli.main([
        "ablate", str(CASE3_SRC), "--config", str(mini_cfg), "--out", str(cli_out),
        "--report-md", str(cli_md),
    ])
    assert rc == 0
    assert cli_md.is_file() and "冻结同一批全工况复验候选" in cli_md.read_text(encoding="utf-8")


@pytest.mark.parametrize("doc_name", ["ablation-case3.json", "ablation-maze.json"])
def test_published_ablation_artifacts_are_complete_and_reproducible(doc_name: str):
    path = ROOT / "docs" / doc_name
    assert path.is_file(), f"Missing published comparison artifact: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["complete"] is True
    assert data["pcb_uuid"] and data["original_sha256"] and data["config_sha256"]
    pooled = data["frozen_selection_comparison"]["pooled"]
    assert pooled["compliant_count"] >= 2
    assert pooled["selection_effect"] == "observed"
    assert pooled["same_candidate"] is False
    for side in ("margin_first", "disturbance_first"):
        for field in (
            "drop_mv", "drop_margin_mv", "temp_c", "temp_margin_c",
            "added_copper_mm2", "removed_copper_mm2", "via_changes", "disturbance_cost",
        ):
            assert pooled[side][field] is not None
    for arm in data["arms"]:
        if arm["mode"] != "rules":
            assert arm["counts"]["attempted"] > 0
            assert arm["cache_stats"]["rail_cache"]["total"] > 0
            assert arm["timings_s"]["total_s"] > 0
    attr = data["search_method_attribution"]
    assert "search_method_gain_distinguishable" in attr
    assert "hybrid_outperforms_single_methods" in attr
    assert isinstance(attr["summary"], str) and len(attr["summary"]) > 20
