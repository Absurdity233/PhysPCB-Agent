"""Regression tests for robust optimization and delivery, including failed corners."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from physpcb import cli
from physpcb.agent.evaluator import _check_contract
from physpcb.agent.optimizer import optimize_project
from physpcb.physics.corners import SearchOptions
from physpcb.physics.element_limits import check_elements, element_regressions
from physpcb.project_config import load_project_config
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cases/case3_narrow_corridor_rollback/project"
CONFIG = ROOT / "docs/physpcb.case3.json"


def test_repair_etch_open_in_sandbox(tmp_path):
    tx = HardwareTransactionManager.create_sandbox(PROJECT, tmp_path / "input")
    checkpoint = tx.begin()
    # Offset the centerline so the nominal terminal has 0.1 mil of copper margin.
    line = make_line_payload(net_name="ETCH", layer_id=1, start_x=170, start_y=793.9,
                             end_x=350, end_y=793.9, width=8)
    tx.append_records([("LINE", "e120000000000001", line)])
    assert tx.verify_lock_integrity(checkpoint)[:2] == (True, 0.0)
    cfg = load_project_config(PROJECT, CONFIG)
    cfg.power_spec = replace(cfg.power_spec, net_name="ETCH", source_xy=(170, 790),
                             loads=[dict(xy=(350, 790), layer_id=1, current_a=0.5)])
    cfg.optimization = SearchOptions.parse(dict(max_candidates=2, corners=[dict(name="thin", width_delta_mil=-0.5)]))
    result = optimize_project(tx.project_dir, tmp_path / "search", cfg, verify_cli=False)
    original = result["candidates"][0]["corners"]
    assert original[0]["verified"] and not original[1]["verified"]
    assert result["status"] == "IMPROVED", result["candidates"]
    assert all(c["verified"] and c["within_limits"] for c in result["verified_corners"])


def test_strict_rejects_partial_and_deduplicates(tmp_path, capsys):
    for name, budget in [("short", 1), ("full", 8)]:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        cfg["optimization"] = {"max_candidates": budget}
        custom = tmp_path / f"{name}.json"
        custom.write_text(json.dumps(cfg), encoding="utf-8")
        code = cli.main(["optimize", str(PROJECT), "--no-verify-cli", "--out", str(tmp_path / name),
                         "--config", str(custom), "--strict"])
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "IMPROVED"
        assert result["delivery"]["offline_passed"] == (budget == 8)
        assert code == (1 if budget == 1 else 0)
    assert len(result["search_rounds"]) > 1
    assert sum(r["solved"] for r in result["search_rounds"]) == 8
    assert any(c.get("duplicate_of") for c in result["candidates"])
    assert len({c["geometry_sha256"] for c in result["candidates"] if c["id"] in result["pareto"]}) == len(result["pareto"])


def test_check_current_density_and_overload_identity():
    spec = load_project_config(PROJECT, CONFIG).power_spec
    spec.element_limits = {"VIA": {"max_current_a": 1.0}, "x": {"max_current_density_a_mm2": 45.0}}
    element = dict(kind="VIA", element_id="x", layer_id=1, ipc_temp_rise_c=24.1,
                   current_density_a_mm2=45.001, current_a=1.00001, temp_rise_c=30.001)
    rows = check_elements(NS(connectivity_verified=True, diagnostics=dict(elements=[element])), spec)
    assert {v["field"] for v in rows} == {"temp_rise_c", "current_a", "current_density_a_mm2"}
    assert not element_regressions(rows, rows)
    assert element_regressions(rows, [dict(rows[0], layer_id=15)])
    assert element_regressions(rows, [dict(rows[0], value=44.0)])


@pytest.mark.parametrize("total,status,ok", [(0,"HEALED",True),(0,"PARTIAL",False),
                                             (1,"PARTIAL",True),(1,"HEALED",False),(1000,"PARTIAL",False)])
def test_four_layer_benchmark_rewards_clean_boards(total, status, ok):
    contract = json.loads((ROOT / "cases/case5_official_4layer_ai_board/case_spec.json").read_text(
        encoding="utf-8"))["contract"]
    keys = ["kcl_relative","electrical_energy_relative","thermal_energy_relative"]
    diagnostics = dict(verified=True, mesh_converged=True, cells=30, limits=dict.fromkeys(keys, .01),
                       **dict.fromkeys(keys, 0))
    def snapshot(count):
        return NS(ir_drop=NS(max_drop_mv=10, max_temp_rise_c=1, diagnostics=diagnostics, connectivity_verified=True),
                  dfm=NS(total_violations=count, findings=[]),
                  summary_metrics=lambda: dict(dfm_violations=count, silk_violations=0,
                                               impedance_violations=0, clearance_violations=0))
    res = NS(before=snapshot(54),after=snapshot(total),status=status,lock_displacement_mm=0,
             effective_limits=dict(max_drop_mv=50,max_temp_rise_c=25))
    assert (not _check_contract(res, contract)) == ok
