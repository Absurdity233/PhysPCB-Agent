"""Two-layer, fixed-via differential routing and refusal cases."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from physpcb.agent.optimization_report import _pair_section
from physpcb.agent.pair_review import pair_review, verify_pair
from physpcb.agent.paired_route import pair_plans, route_pair
from physpcb.copper import CopperModel
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.physics.corners import SearchOptions
from physpcb.physics.impedance import analyze_controlled_impedance
from physpcb.project_config import ProjectConfig
from physpcb.topology import compare_topology
from physpcb.tx_engine import HardwareTransactionManager as Tx
from physpcb.tx_engine import make_line_payload, make_via_payload, sha256_file


def _fixture(dest, mirror=False, blocked=False):
    lock = ConstraintLock(locked_designators=["C1", "R1"])
    tx = Tx.create_sandbox(Path(__file__).resolve().parent / "fixtures/official_example", dest, lock)
    cp = tx.begin("build differential routing fixture")
    recs = [("LINE", k, None) for k in tx.project.tracks]
    for key, pour in tx.project.pours.items():
        recs.append(("POURED", json.dumps(["POURED", key], separators=(",", ":")),
                     dict(pourFill=[dict(id="ground" + key, fill=True, path=[["R", 10, 20, 5, 5]])])))

    def via(key, net, x, y):
        recs.append(("VIA", key, make_via_payload(net_name=net, center_x=x, center_y=y,
                                                    hole_diameter=10, via_diameter=20)))

    for net, path in [("USB_DP", [(400, 810), (400, 680), (400, 600), (535, 465), (614, 465)]),
                      ("USB_DM", [(430, 810), (430, 680), (585, 525), (900, 525)])]:
        if mirror:
            path = [(1350 - x, y) for x, y in path]
        via(net + "_in", net, *path[-3])
        via(net + "_out", net, *path[-1])
        for i, ((x, y), (u, v)) in enumerate(zip(path, path[1:])):
            recs.append(("LINE", net + str(i), make_line_payload(
                net_name=net, layer_id=2 if i >= len(path) - 3 else 1,
                start_x=u, start_y=v, end_x=x, end_y=y, width=8)))
        x, y = path[-1]
        recs.append(("LINE", net + "_escape", make_line_payload(
            net_name=net, layer_id=1, start_x=x, start_y=y, end_x=x, end_y=y - 40, width=8)))
    if blocked:
        via("ground_blocker", "GND", 335, 600)
    tx.append_records(recs)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    cfg = ProjectConfig(
        path=dest.parent / "cfg.json", pcb_uuid=tx.project.pcb_doc_uuid, stackup_code="JLC02161H-2L",
        lock=lock, power_spec=PowerSpec(net_name="VCC", source_xy=(160., 905.), source_layer_id=1,
                                     loads=[dict(xy=(1000., 905.), layer_id=1, current_a=0.1)]),
        optimization=SearchOptions.parse(dict(corners=[dict(name="thin", width_delta_mil=-0.5),
                                                      dict(name="wide", width_delta_mil=0.5)])))
    return tx, cfg


def _plans(board, cfg):
    return pair_plans(board, analyze_controlled_impedance(board, stackup_code=cfg.stackup_code), cfg)


@pytest.mark.parametrize("mirror", [False, True])
def test_route_two_reversed_chains_and_read_back_balanced_geometry(tmp_path, mirror):
    tx, cfg = _fixture(tmp_path / "board", mirror)
    original = tx.project
    cp = tx.begin("before pair route")
    [(op, params)] = _plans(original, cfg)
    assert op == "pair_route"
    result = route_pair(tx, cfg, **params)
    board = tx.refresh()
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert compare_topology(CopperModel(original), CopperModel(board)).preserved
    assert original.vias == board.vias
    for name in ("USB_DM", "USB_DP"):
        assert result["after_mil"][name] > result["before_mil"][name]
        old = [t for t in original.tracks.values() if t.net_name == name and t.layer_id == 2]
        new = [t for t in board.tracks.values() if t.net_name == name and t.layer_id == 2]
        assert len(new) > len(old)
        for t in new:
            dx, dy = abs(t.end_x-t.start_x), abs(t.end_y-t.start_y)
            assert (dx or dy) and (not dx or not dy or abs(dx-dy) < 1e-6)
    assert result["tested"] > 1 and result["wide_gap_mil"] >= result["clearance_mil"]
    assert result["parallel_mil"] >= result["trunk_width_mil"] / 2
    assert all(81 <= s["estimated_ohm"] <= 99 for s in result["trunk_estimates"])
    for corner in cfg.optimization.corners:
        trial, _, _ = corner.apply(board, cfg.power_spec, cfg.runtime_options)
        assert not analyze_controlled_impedance(trial, stackup_code=cfg.stackup_code).findings
    review = pair_review(board, result, cfg)
    assert len(review["segments"]) == len(board.tracks)
    assert review["skew_mm"] < 0.0001
    assert review["trunk_reference_pct"] == [0, 0]
    assert not review["uniform_impedance_verified"]
    assert any(abs(s["estimated_ohm"] - 90) <= 0.1 for s in review["parallel_sections"])
    assert "差分对逐段复查" in _pair_section(dict(pair_review=review))
    assert not _plans(board, cfg)
    verify_pair(board, board, result)
    old = next(iter(board.tracks.values()))
    shifted = replace(old, start_y=old.start_y + 0.1, end_y=old.end_y + 0.1)
    with pytest.raises(ValueError, match="geometry"):
        verify_pair(board, replace(board, tracks={**board.tracks, old.line_id: shifted}), result)


def test_refuse_locked_missing_via_and_branched_pairs(tmp_path):
    tx, cfg = _fixture(tmp_path / "board")
    board = tx.project
    [(op, params)] = _plans(board, cfg)
    before = sha256_file(tx.epcb2_path)
    for lock in (replace(cfg.lock, locked_nets=["usb_dm"]), replace(cfg.lock, forbid_trace_widening=True)):
        restricted = replace(cfg, lock=lock)
        assert not _plans(board, restricted)
        with pytest.raises(ValueError, match="unlocked"):
            route_pair(tx, restricted, **params)
    assert not _plans(replace(board, vias={}), cfg)
    tr = board.tracks["USB_DP1"]
    assert not _plans(replace(board, tracks={**board.tracks, tr.line_id: replace(tr, locked=True)}), cfg)
    branch = replace(tr, line_id="branch", start_x=tr.start_x + 35)
    assert not _plans(replace(board, tracks={**board.tracks, "branch": branch}), cfg)
    assert sha256_file(tx.epcb2_path) == before


def test_fixed_obstacle_cannot_be_removed_to_make_room(tmp_path):
    tx, cfg = _fixture(tmp_path / "board", blocked=True)
    before = sha256_file(tx.epcb2_path)
    with pytest.raises(ValueError, match="No matched"):
        route_pair(tx, cfg, **_plans(tx.project, cfg)[0][1])
    assert sha256_file(tx.epcb2_path) == before


def test_pair_transaction_rolls_back_both_arms_on_bad_readback(tmp_path, monkeypatch):
    tx, cfg = _fixture(tmp_path / "board")
    before = sha256_file(tx.epcb2_path)
    monkeypatch.setattr(tx, "verify_lock_integrity", lambda *args: (False, 0.1, []))
    with pytest.raises(ValueError, match="readback"):
        route_pair(tx, cfg, **_plans(tx.project, cfg)[0][1])
    assert sha256_file(tx.epcb2_path) == before
    assert _plans(tx.refresh(), cfg)


def test_impossible_native_spacing_blocks_even_a_matching_pair(tmp_path):
    tx, cfg = _fixture(tmp_path / "board")
    cp = tx.begin("tighten differential spacing on the sandbox")
    key = next(k for tag, k in tx._log.records if tag == "RULE" and "DIFFER_ENTAIL" in k)
    rule = tx.record_payload("RULE", key)
    for row in rule["ruleContext"]["spacing"]["content"]:
        row["spacMin"] = 90
    tx.append_records([("RULE", key, rule)])
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    before = sha256_file(tx.epcb2_path)
    with pytest.raises(ValueError, match="No matched"):
        route_pair(tx, cfg, **_plans(tx.project, cfg)[0][1])
    assert sha256_file(tx.epcb2_path) == before
