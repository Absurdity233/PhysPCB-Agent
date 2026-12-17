"""Regression tests for shared return stitching, physical locks and signal tuning."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from shapely.geometry import Point, box

from physpcb.agent import return_stitch as rs
from physpcb.agent.dfm_repair import copper_clearance
from physpcb.agent.optimizer import optimize_project
from physpcb.agent.signal_repair import signal_review, tune_signals
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.operators import op_fix_silkscreen_and_dfm
from physpcb.physics.corners import SearchOptions
from physpcb.physics.loop_return import analyze_loop_and_return
from physpcb.project_config import ProjectConfig
from physpcb.tx_engine import HardwareTransactionManager as Tx
from physpcb.tx_engine import make_line_payload, make_via_payload, sha256_file


def test_native_clearance_only_uses_active_rules_and_respects_stricter_configuration():
    def rule(state, enabled, value):
        matrix = [[4.0157], [value, value]]
        sheet = dict(isOpen=enabled, content=matrix)
        return SimpleNamespace(inner=dict(ruleState=state, ruleContext=dict(safeSpacing=[sheet])))

    records = {
        ("RULE", '["RULE","SAFE","one"]'): rule("DEFAULT", True, 5.9843),
        ("RULE", '["RULE","SAFE","two"]'): rule("NORMAL", True, 8),
        ("RULE", '["RULE","SAFE","three"]'): rule("DEFAULT", False, 10),
        ("RULE", '["RULE","TRACK","four"]'): rule("DEFAULT", True, 20),
    }
    tx = SimpleNamespace(_log=SimpleNamespace(records=records))
    cfg = SimpleNamespace(runtime_options={})
    assert copper_clearance(tx, cfg) == 5.9843
    cfg.runtime_options["min_clearance_mil"] = 7
    assert copper_clearance(tx, cfg) == 7
    records["RULE", '["RULE","SAFE","one"]'] = rule("DEFAULT", True, float("nan"))
    with pytest.raises(ValueError, match="clearance"):
        copper_clearance(tx, cfg)


def _fixture(dest):
    """Two parallel 5 mil USB tracks cross the same 90 mil slot in L2.
    A distant ground via joins L1 and L2. Both tracks need a nearby return.
    """
    lock = ConstraintLock(locked_designators=["C1", "R1"])
    tx = Tx.create_sandbox(Path(__file__).resolve().parent / "fixtures/official_example", dest, lock)
    cp = tx.begin("paired signal fixture")
    recs = [("LINE", k, None) for k in tx.project.tracks]
    for net, y, width in [("VBUS_PWR", 905, 30), ("USB_DP", 780, 5.0), ("USB_DM", 838, 5.0)]:
        recs.append(
            (
                "LINE",
                net,
                make_line_payload(
                    net_name=net,
                    layer_id=1,
                    start_x=160,
                    start_y=y,
                    end_x=1050 if net == "VBUS_PWR" else 532,
                    end_y=y,
                    width=width,
                ),
            )
        )
    recs.append(
        (
            "VIA",
            "bond",
            make_via_payload(net_name="GND", center_x=550, center_y=726, hole_diameter=10, via_diameter=20),
        )
    )
    for key, pour in tx.project.pours.items():
        rects = (
            [[37, 74.4, 20, 4.4]]
            if pour.layer_id == 1
            else [[15, 87.8, 21, 13.4], [45, 87.8, 12, 13.4], [37, 74.5, 20, 4.5], [35, 74.6, 3, 1.0]]
        )
        recs.append(
            (
                "POURED",
                json.dumps(["POURED", key], separators=(",", ":")),
                dict(
                    pourFill=[
                        dict(id=f"cu{pour.layer_id}_{i}", fill=True, path=[["R", *r]])
                        for i, r in enumerate(rects)
                    ]
                ),
            )
        )
    tx.append_records(recs)
    op_fix_silkscreen_and_dfm(tx, min_edge_clearance_mil=12.0)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
    cfg = ProjectConfig(
        path=dest.parent / "cfg.json",
        pcb_uuid=tx.project.pcb_doc_uuid,
        stackup_code="JLC02161H-2L",
        lock=lock,
        power_spec=PowerSpec(
            net_name="VBUS_PWR",
            source_xy=(160.0, 905.0),
            source_layer_id=1,
            loads=[dict(xy=(1050.0, 905.0), layer_id=1, current_a=1.0)],
            nominal_voltage_v=12.0,
            max_drop_mv=60.0,
            max_temp_rise_c=25.0,
            thermal_model=dict(ambient_c=25.0),
        ),
        optimization=SearchOptions.parse(
            dict(
                workers=1,
                max_candidates=2,
                max_rounds=1,
                design_limits=dict(max_via_changes=1),
                corners=[dict(name="thin", width_delta_mil=-0.5), dict(name="wide", width_delta_mil=0.5)],
            )
        ),
    )
    return tx, cfg


@pytest.mark.parametrize("method", ["hybrid", "bayesian", "nsga2"])
def test_one_drill_serves_two_signals_and_tunes_impedance(tmp_path, method):
    tx, cfg = _fixture(tmp_path / "board")
    before = sha256_file(tx.epcb2_path)
    r = optimize_project(
        tx.project_dir, tmp_path / "solve", cfg.with_search(method), verify_cli=False, autonomous=True
    )
    assert before == sha256_file(tx.epcb2_path) == r["original_sha256"]
    assert r["delivery"]["offline_passed"] and not r["delivery"]["signed_off"]
    orig = r["candidates"][0]["corners"]
    assert [c["dfm"] for c in orig] == [0, 2, 0]
    assert all(c["impedance"] == 1 and c["return_path_violations"] == 2 for c in orig)
    winner = next(c for c in r["candidates"] if c["id"] == r["selected"])
    assert winner["strategy"] == "signal_repair" and winner["lock_displacement_mm"] == 0
    assert winner["disturbance"]["via_changes"] == 1
    info = winner["return_stitching"]
    assert info["uncovered"] == [] and info["targets"] == 2
    (site,) = info["placements"]
    assert set(site["covers"]) == {"USB_DP", "USB_DM"}
    assert set(site["layers"]) == {1, 2} and site["max_distance_mm"] <= 3.0
    assert all(
        c["dfm"] == c["return_path_violations"] == c["impedance"] == 0
        and 81 <= c["impedance_checks"][0]["measured_ohm"] <= 99
        for c in r["verified_corners"]
    )
    assert "阻抗、回流与 DFM 联合修复" in Path(r["report_path"]).read_text(encoding="utf-8")


def test_existing_drill_uses_remaining_budget_and_zero_budget_keeps_original(tmp_path):
    tx, cfg = _fixture(tmp_path / "board")
    initial = tx.project
    cp = tx.begin("spend budget")
    tx.append_records(
        [
            (
                "VIA",
                "prior",
                make_via_payload(net_name="GND", center_x=512, center_y=726, hole_diameter=10, via_diameter=20),
            )
        ]
    )
    before = sha256_file(tx.epcb2_path)
    info = rs.apply_shared_stitches(tx, cfg, initial)
    assert info["prior_changes"] == 1 and not info["placements"]
    assert before == sha256_file(tx.epcb2_path)
    tx.rollback(cp)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
    cfg.optimization = replace(cfg.optimization, design_limits={"max_via_changes": 0})
    r = optimize_project(tx.project_dir, tmp_path / "refusal", cfg, verify_cli=False, autonomous=True)
    assert r["selected"] == "original" and r["best_sha256"] == cp.sha256_before
    assert "return_path" in r["delivery"]["failed"]
    assert not r["delivery"]["signed_off"] and "signal_review" not in r["decision"]


def test_stitch_checks_the_annulus_not_the_removed_drill():
    # Copper fills the hole but covers too little of the remaining ring.
    regions = {1: box(-15, -15, 15, 15), 2: Point(0, 0).buffer(7.5)}
    assert rs._contact_layers(regions, (0, 0), 12, 20) == (1,)


def test_locked_nets_and_forbidden_edits_do_not_receive_new_copper(tmp_path):
    tx, cfg = _fixture(tmp_path / "board")
    before = sha256_file(tx.epcb2_path)
    cfg.lock.locked_nets = [" gnd ", "usb_dp", "USB_DM"]
    assert not rs.targets(analyze_loop_and_return(tx.project), cfg)
    assert not tune_signals(tx, cfg, trim=True)
    cfg.lock.locked_nets = []
    cfg.lock.forbid_layer_change = True
    cfg.lock.forbid_trace_widening = True
    assert not rs.apply_shared_stitches(tx, cfg, tx.project)["placements"]
    assert not tune_signals(tx, cfg)
    assert before == sha256_file(tx.epcb2_path)


def test_stitch_failure_restores_bytes_after_append(tmp_path, monkeypatch):
    tx, cfg = _fixture(tmp_path / "board")
    before = sha256_file(tx.epcb2_path)
    cp = tx.begin("guard")
    with monkeypatch.context() as m:
        m.setattr(tx, "verify_lock_integrity", lambda c: (False, 1.0, ["bad lock"]))
        with pytest.raises(ValueError, match="return improvement"):
            rs.apply_shared_stitches(tx, cfg, tx.project)
    assert before == sha256_file(tx.epcb2_path)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)


def test_target_respects_net_and_layers_without_geodesic_or_capacitor_fallback():
    split = SimpleNamespace(
        code="SPLIT_PLANE_CROSSING",
        target_ids=["line"],
        net_name="USB_DP",
        title="gap",
        location_mil=(1.0, 2.0),
    )
    via = SimpleNamespace(
        code="LAYER_TRANSITION_NO_RETURN_VIA",
        target_ids=["v"],
        net_name="USB_DP",
        title="via",
        location_mil=(1.0, 2.0),
    )
    t = SimpleNamespace(via_id="v", return_kind="decoupling_cap", ref_from_net="AGND", ref_to_net="3V3")
    report = SimpleNamespace(
        findings=[split, via], split_references={"line": ("AGND", 16, 2.0)}, layer_transitions=[t]
    )
    cfg = SimpleNamespace(lock=ConstraintLock(), optimization=SearchOptions())
    assert rs.targets(report, cfg) == [rs.Target("line", "AGND", (16,), (1.0, 2.0), 2.0)]


def test_site_selection_separates_ground_domains_and_enforces_spacing():
    a, b = [rs.Target("line", n, (2,), (1.0, 2.0), 3) for n in ("GND", "AGND")]
    sites = [((1.0, 2.0), (1, 2), (a,)), ((2.0, 2.0), (1, 2), (b,)), ((35.0, 2.0), (1, 2), (b,))]
    assert rs.choose(sites, 1, 28) == sites[:1]
    assert rs.choose(sites, 2, 28) == [sites[0], sites[2]]


def test_diagnostic_review_requires_independent_verification_and_other_gates():
    row = dict(
        id="c01",
        eligible=True,
        file_verified=True,
        signal_tuning={"edits": 2},
        disturbance={"cost": 4, "via_changes": 1},
        corners=[
            dict(
                name="thin",
                verified=True,
                within_limits=True,
                impedance=1,
                impedance_checks=[dict(net="USB", error_pct=20, measured_ohm=108, target_ohm=90)],
            )
        ],
    )
    cfg = SimpleNamespace(thresholds={})
    assert signal_review([row], cfg)["worst"]["measured_ohm"] == 108
    assert signal_review([dict(row, file_verified=False)], cfg) is None
    assert signal_review([dict(row, fidelity="adaptive")], cfg) is None
    assert signal_review([dict(row, design_limits={"passed": False})], cfg) is None
