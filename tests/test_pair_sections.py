"""Section-based differential screening, geometry correction and saved-file gates."""

from dataclasses import replace
from pathlib import Path

import pytest
from shapely.geometry import box, LineString

from physpcb.agent.optimizer import optimize_project
from physpcb.agent.paired_route import tune_pair_sections
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.models import ConstraintLock, PowerSpec, TrackModel
from physpcb.physics.corners import SearchOptions
from physpcb.physics.impedance import analyze_controlled_impedance, JLCPCB_STACKUPS
from physpcb.physics.pair_sections import check_pairs, parallel_section, reference_metrics
from physpcb.project_config import ProjectConfig
from physpcb.tx_engine import HardwareTransactionManager as Tx, make_line_payload, sha256_file
from test_robust_delivery import Editor


RULE = dict(nets=["USB_DM", "USB_DP"], reference_net="GND", min_reference_pct=100.,
            max_reference_gap_mil=0., max_section_error_pct=10.)
STACK = "JLC02161H-2L"


def _board(dest):
    lock = ConstraintLock(locked_designators=["C1", "R1"])
    tx = Tx.create_sandbox(Path(__file__).parent / "fixtures/official_example", dest, lock)
    cp = tx.begin("mean hides two different cross sections")
    lines, cuts = [], []

    def trace(net, x, u, y, w):
        payload = make_line_payload(net_name=net, layer_id=1, start_x=x, end_x=u, start_y=y, end_y=y, width=w)
        lines.append(("LINE", net + str(x), payload))
        cuts.append((net, 1, LineString([(x, y), (u, y)]).buffer((w + .5) / 2)))

    trace("VBUS_PWR", 150, 1050, 860, 20)
    for net, y in zip(RULE["nets"], (465, 543)):
        trace(net, 410, 530, y, 50)
        trace(net, 530, 650, y, 66)
    tx.append_records(lines + _trim_pours(tx.project, cuts, 6.25, CopperModel(tx.project)))
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    cfg = ProjectConfig(
        path=dest.parent / "cfg.json", pcb_uuid=tx.project.pcb_doc_uuid, stackup_code=STACK, lock=lock,
        power_spec=PowerSpec(net_name="VBUS_PWR", source_xy=(150, 860), source_layer_id=1,
                             loads=[dict(xy=(1050, 860), layer_id=1, current_a=.1)]),
        optimization=SearchOptions(max_candidates=2, max_rounds=1, pair_constraints=[RULE]))
    return tx, cfg


def _check(b, cfg):
    impedance = analyze_controlled_impedance(b, stackup_code=cfg.stackup_code)
    return check_pairs(b, CopperModel(b), impedance, cfg)[0]


def test_worst_gap_combines_lines_at_bend_without_mixing_ground_nets():
    a = TrackModel("a", 0, "USB_DP", 1, 0, 0, 50, 0, 10)
    b = TrackModel("b", 0, "USB_DP", 1, 50, 50, 50, 0, 10)
    c = TrackModel("c", 0, "USB_DM", 1, 0, 80, 50, 80, 10)
    planes = {2: dict(GND=box(-1, -1, 40, 1).union(box(45, 15, 55, 55)), AGND=box(-1, 70, 55, 90))}
    check = reference_metrics([a, b, c], planes, "GND")
    assert check["reference_pct"] == {"USB_DP": 75, "USB_DM": 0}
    assert reference_metrics([a, b], planes)["max_reference_gap_mil"] == 25
    assert reference_metrics([a, b, c], planes)["min_reference_pct"] == 0


def test_reverse_overlap_and_slot_between_fully_covered_centerlines():
    a = TrackModel("a", 0, "USB_DP", 1, 0, 0, 100, 0, 58.62)
    b = TrackModel("b", 0, "USB_DM", 1, 130, 78, 10, 78, 58.62)
    plane = box(-10, -10, 140, 90).difference(box(20, 30, 20.05, 40))
    assert reference_metrics([a, b], {2: {"GND": plane}})["min_reference_pct"] == 100
    for x, y in ((a, b), (b, a)):
        part = parallel_section(x, y, JLCPCB_STACKUPS[STACK], plane)
        assert part["overlap_mil"] == 90 and part["gap_mil"] == 19.38
        assert part["supported_mil"] == 89.95
        assert part["max_strip_gap_mil"] == pytest.approx(.05)
    assert parallel_section(a, replace(b, width=55), JLCPCB_STACKUPS[STACK])["estimated_ohm"] is None
    assert parallel_section(a, replace(b, layer_id=2), JLCPCB_STACKUPS[STACK]) is None


@pytest.mark.parametrize("rule", [dict(RULE, max_reference_gap_mil=-1), dict(RULE, min_reference_pct=101),
                                  dict(RULE, max_section_error_pct=True), dict(RULE, reference_net="3V3"),
                                  dict(RULE, nets=["USB_DM"] * 2), dict(RULE, unknown=0),
                                  dict(RULE, max_reference_gap_mil=float("nan"))])
def test_invalid_pair_settings(rule):
    with pytest.raises(ValueError, match="pair_constraints"):
        SearchOptions.parse(dict(pair_constraints=[rule]))


def test_only_disabled_pair_rules_preserve_legacy_fingerprints():
    from physpcb.agent.ablation import _digest
    legacy = dict(pcb_uuid="test", power_spec={}, optimization={})
    disabled = dict(legacy, optimization={"pair_constraints": []})
    enabled = dict(legacy, optimization={"pair_constraints": [RULE]})
    assert _digest(legacy) == _digest(disabled) != _digest(enabled)
    assert _digest(enabled) != _digest(dict(legacy, optimization={
        "pair_constraints": [dict(RULE, max_reference_gap_mil=1)]}))
    assert "pair_constraints" in disabled["optimization"]


def test_local_tuning_with_passing_mean_and_corner_rechecks(tmp_path):
    tx, cfg = _board(tmp_path / "board")
    assert not analyze_controlled_impedance(tx.project, stackup_code=STACK).findings
    check = _check(tx.project, cfg)
    assert check["failed"] == ["max_section_error_pct"], check
    assert [s["estimated_ohm"] for s in check["sections"]] == [103.51, 79.22]
    tune_pair_sections(tx, cfg)
    for corner in cfg.optimization.corners:
        b, _, _ = corner.apply(tx.refresh(), cfg.power_spec, {})
        check = _check(b, cfg)
        assert check["passed"], check
    assert _check(replace(b, tracks={}), cfg)["failed"] == ["missing_pair"]
    assert _check(b, replace(cfg, stackup_code="JLC04161H-7628"))["failed"] == ["unsupported_stackup"]
    stale = {k: replace(v, connectivity_polygons=[]) for k, v in b.pours.items()}
    assert "unverified_reference" in _check(replace(b, pours=stale), cfg)["failed"]


def test_saved_reference_slot_vetoes_otherwise_passing_editor(tmp_path):
    tx, cfg = _board(tmp_path / "board")
    original = sha256_file(tx.epcb2_path)

    class Slot(Editor):
        def verify_and_render_with_cli(self, path, expected_pcb_uuid, rebuild_pour, **opts):
            response = super().verify_and_render_with_cli(path, expected_pcb_uuid, rebuild_pour, **opts)
            if rebuild_pour:
                stage = Tx(path, lock=cfg.lock, pcb_uuid=expected_pcb_uuid)
                cp = stage.begin("simulate post-save slot between traces")
                cuts = [("other", 2, box(460, 490, 475, 510))]
                stage.append_records(_trim_pours(stage.project, cuts, 1, CopperModel(stage.project)))
                assert stage.verify_lock_integrity(cp)[:2] == (True, 0.)
            return response

    result = optimize_project(tx.project_dir, tmp_path / "out", cfg, bridge=Slot(None), autonomous=True)
    assert result["delivery"]["offline_passed"], [(r["strategy"], r["reasons"]) for r in result["candidates"]]
    proof = result["official"]
    assert proof["drc_passed"] and not result["delivery"]["signed_off"]
    assert proof["delivery"]["failed"] == ["pair_constraints"]
    assert all(c["pair_checks"][0]["failed"] == ["strip_gap"] for c in proof["verified_corners"])
    assert sha256_file(tx.epcb2_path) == original


def test_anchored_fill_repairs_gap_and_rejects_removed_extension(tmp_path):
    from physpcb.agent.pair_ground import verify_extensions
    tx, cfg = _board(tmp_path / "board")
    tune_pair_sections(tx, cfg)
    cp = tx.begin("reference gap")
    cuts = [("other", 2, box(460, 460, 478, 470))]
    tx.append_records(_trim_pours(tx.project, cuts, 1, CopperModel(tx.project)))
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    missing = tx.project
    assert _check(missing, cfg)["max_reference_gap_mil"] == pytest.approx(20.)
    before = sha256_file(tx.epcb2_path)
    for lock in (replace(cfg.lock, locked_nets=["GND"]), replace(cfg.lock, forbid_layer_change=True)):
        with pytest.raises(ValueError):
            tune_pair_sections(tx, replace(cfg, lock=lock))
        assert sha256_file(tx.epcb2_path) == before
    fix = tune_pair_sections(tx, cfg)
    assert len(fix["ground_extensions"]) == 1 and not fix["widths_mil"]
    assert _check(tx.refresh(), cfg)["passed"]
    with pytest.raises(ValueError, match="Ground extension"):
        verify_extensions(missing, fix["ground_extensions"])


def test_pair_constraint_refuses_unavailable_reference_without_editor(tmp_path):
    tx, cfg = _board(tmp_path / "board")
    opts = replace(cfg.optimization, pair_constraints=[dict(RULE, reference_net="AGND")])
    result = optimize_project(tx.project_dir, tmp_path / "out", replace(cfg, optimization=opts), bridge=object())
    assert not result["delivery"]["offline_passed"] and not result["delivery"]["signed_off"]
    assert result["selected"] == "original" and result["official"]["attempts"] == []
    assert "pair_constraints" in result["delivery"]["failed"]
    assert "unverified_reference" in result["verified_corners"][0]["pair_checks"][0]["failed"]
    assert "差分对逐工况交付检查" in Path(result["report_path"]).read_text("utf-8")
