"""Differential pair, local parallel-neighbour push and return-strip readback."""

from dataclasses import replace
import math

import pytest
from shapely.geometry import LineString, box

from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_joint import joint_window
from physpcb.agent.paired_route import route_pair
from physpcb.agent.pair_relief import _errors, relieve
from physpcb.agent.pair_review import verify_detour, verify_pair
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.physics.corners import SearchOptions
from physpcb.physics.pair_return import path_metrics, return_geometry
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_line_payload, make_via_payload, sha256_file
from test_pair_sections import RULE, _board
from test_paired_route import _fixture, _plans


JOINT = dict(max_offset_mil=40, max_added_length_mil=34, max_plans=4)
POLICY = dict(nets=RULE["nets"], max_via_shift_mil=0, full_chain=True,
              movable_nets=["GPIO1", "I2C_SDA"], joint=JOINT,
              corridor=dict(width_mil=6, max_area_mm2=1.25),
              return_path=dict(pad_anchors=[], max_detours=2))


@pytest.mark.parametrize("bad", [dict(joint={}), dict(joint=None), dict(movable_nets=[]),
                                 dict(joint=dict(JOINT, max_plans=True)),
                                 dict(joint=dict(JOINT, max_plans=9)),
                                 dict(joint=dict(JOINT, max_offset_mil=math.nan)),
                                 dict(joint=dict(JOINT, max_added_length_mil=-1)),
                                 dict(return_path=dict(pad_anchors=[], max_detours=0))])
def test_invalid_joint_policy(bad):
    with pytest.raises(ValueError, match="joint"):
        SearchOptions.parse(dict(pair_routing=dict(POLICY, **bad)))


def _crossing(path, reverse=False):
    tx, config = _board(path / "pcb")
    cp = tx.begin()
    cuts = [("other", 2, box(435, 381, 570, 545))]
    records = _trim_pours(tx.project, cuts, 1, CopperModel(tx.project))
    for net, x, w in [("I2C_SDA", 449., 8), ("GPIO1", 502., 10)]:
        a, b = (530, 395) if reverse else (395, 530)
        records.append(("LINE", net, make_line_payload(net_name=net, layer_id=2, start_x=x, end_x=x,
                                                        start_y=a, end_y=b, width=w)))
    tx.append_records(records)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    cfg = replace(config, optimization=replace(config.optimization, pair_routing=POLICY))
    tracks = [t for t in tx.project.tracks.values() if t.net_name in RULE["nets"]]
    return tx, cfg, tracks


def _metrics(board, tracks):
    return path_metrics(tracks, return_geometry(board, CopperModel(board), "GND", 6))["reachable"]


@pytest.mark.parametrize("reverse", [True, False])
def test_joint_move_both_or_neither(tmp_path, reverse):
    tx, cfg, tracks = _crossing(tmp_path, reverse)
    before, cp = tx.project, tx.begin()
    digest = sha256_file(tx.epcb2_path)
    result = joint_window(tx, tracks, cfg, "GND", 6, .5, [])
    assert {m["net"] for m in result["moves"]} == set(POLICY["movable_nets"]), result["trials"]
    saved = tx.refresh()
    assert compare_topology(CopperModel(before), CopperModel(saved)).preserved
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert _metrics(saved, tracks)["max_reference_gap_mil"] <= _metrics(before, tracks)["max_reference_gap_mil"]
    assert max(result["gain_pct_points"].values()) > 0
    paths = []
    for move in result["moves"]:
        verify_detour(saved, saved, move)
        with pytest.raises(ValueError, match="detour"):
            verify_detour(saved, before, move)
        original = before.tracks[move["line"]]
        assert 0 < move["added_length_mil"] <= JOINT["max_added_length_mil"]
        assert 0 < move["offset_mil"] <= JOINT["max_offset_mil"]
        path = LineString(move["path_mil"])
        assert path.coords[0] == (original.start_x, original.start_y)
        assert path.coords[-1] == (original.end_x, original.end_y)
        assert path.length == pytest.approx(original.length_mil + move["added_length_mil"])
        paths.append(path)
    assert paths[0].distance(paths[1]) >= 6 + .5 + (10 + 8)/2
    verify_extensions(saved, result["moves"][0]["patches"])
    with pytest.raises(ValueError, match="Joint crossing"):
        verify_extensions(saved, [dict(result["moves"][0]["patches"][0], crossing_mil=[502, 465])])
    tx.rollback(cp)
    assert sha256_file(tx.epcb2_path) == digest


def _staircase(path):
    tx, cfg = _board(path / "pcb")
    cp = tx.begin()
    pts = [(520, 409), (480, 449), (464, 449), (448, 465), (440, 465)]
    tr = tx.project.tracks["USB_DM410"]
    records = [("LINE", tr.line_id, dict(tr.raw, startX=470., width=9.4))]
    for i, ((x, y), (u, v)) in enumerate(zip(pts, pts[1:])):
        records.append(("LINE", "step"+str(i), make_line_payload(
            net_name="I2C_SDA", layer_id=1, start_x=x, start_y=y, end_x=u, end_y=v, width=8)))
    records.append(("VIA", "land", make_via_payload(net_name="I2C_SDA", center_x=440, center_y=465,
                                                    hole_diameter=10, via_diameter=20)))
    cuts = [("I2C_SDA", 1, LineString(pts).buffer(4.25)), ("I2C_SDA", None, LineString(pts[-2:]).buffer(10))]
    tx.append_records(records + _trim_pours(tx.project, cuts, 6.25, CopperModel(tx.project)))
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))
    tracks = [t for t in tx.project.tracks.values() if t.net_name in RULE["nets"]]
    return tx, cfg, tracks


def test_same_layer_slide_preserves_length_and_improves_every_corner(tmp_path):
    tx, cfg, tracks = _staircase(tmp_path)
    cp, before = tx.begin(), tx.project
    key = "USB_DM410"
    result = relieve(tx, cfg, {}, tracks, "GND", 6, .5, 100)
    assert result["same_layer"] and result["line"] == key
    saved = tx.refresh()
    assert saved.vias == before.vias and saved.tracks[key].width > before.tracks[key].width
    assert compare_topology(CopperModel(before), CopperModel(saved)).preserved
    assert not CopperModel(saved).shorts
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    old, new = [_errors(b.tracks[key], tracks, 90, cfg) for b in (before, saved)]
    assert len(new) == len(old) == 3 and all(abs(y) < x for x, y in zip(old, new))
    lengths = [sum(b.tracks[k].length_mil for k in result["lines"]) for b in (before, saved)]
    assert lengths[0] == pytest.approx(lengths[1], abs=1e-6)
    with pytest.raises(ValueError, match="detour"):
        verify_detour(saved, before, result)


@pytest.mark.parametrize("guard", ["lock", "tap", "offset", "width", "disallowed", "budget"])
def test_same_layer_rejection_leaves_no_records(tmp_path, guard):
    tx, cfg, tracks = _staircase(tmp_path)
    cp = tx.begin()
    if guard == "tap":
        tx.append_records([("LINE", "tap", make_line_payload(net_name="I2C_SDA", layer_id=1,
                            start_x=470, end_x=470, start_y=449, end_y=430, width=8))])
        assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    if guard == "lock":
        cfg = replace(cfg, lock=replace(cfg.lock, locked_nets=["i2c_sda"]))
    if guard == "width":
        cfg = replace(cfg, lock=replace(cfg.lock, forbid_trace_widening=True))
    if guard == "offset":
        policy = dict(POLICY, joint=dict(JOINT, max_offset_mil=.1))
        cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=policy))
    if guard == "disallowed":
        cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=dict(POLICY, movable_nets=["GPIO1"])))
    route = dict(reference_detour=dict(net="GPIO1"), additional_detours=[dict(net="GPIO2")]) if guard == "budget" else {}
    digest = sha256_file(tx.epcb2_path)
    assert relieve(tx, cfg, route, tracks, "GND", 6, .5, 100) is None
    assert sha256_file(tx.epcb2_path) == digest
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)


def test_locked_or_unlisted_neighbor_stays_fixed(tmp_path):
    tx, cfg, tracks = _crossing(tmp_path)
    initial = tx.project
    for opt in (replace(cfg, lock=replace(cfg.lock, locked_nets=["gpio1"])),
                replace(cfg, optimization=replace(cfg.optimization,
                                                 pair_routing=dict(POLICY, movable_nets=["I2C_SDA"]))),
                replace(cfg, optimization=replace(cfg.optimization,
                        pair_routing=dict(POLICY, return_path=dict(POLICY["return_path"], max_detours=1))))):
        cp = tx.begin()
        change = joint_window(tx, tracks, opt, "GND", 6, .5, [])
        assert [m["net"] for m in change["moves"]] == ["I2C_SDA"]
        assert change["moves"][0]["offset_mil"] <= 36
        assert tx.project.tracks["GPIO1"] == initial.tracks["GPIO1"]
        assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
        tx.rollback(cp)


def test_rollback_every_failed_ground_connection(tmp_path, monkeypatch):
    tx, cfg, tracks = _crossing(tmp_path)
    cp = tx.begin()
    digest = sha256_file(tx.epcb2_path)
    monkeypatch.setattr("physpcb.agent.pair_joint._new_findings", lambda *args: True)
    change = joint_window(tx, tracks, cfg, "GND", 6, .5, [])
    assert not change["moves"] and len(change["trials"]) == JOINT["max_plans"]
    assert all(t.get("rejected") == "return_check" for t in change["trials"])
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert sha256_file(tx.epcb2_path) == digest


def test_no_anchor_or_copper_budget_no_edits(tmp_path):
    tx, cfg, tracks = _crossing(tmp_path)
    cp = tx.begin()
    digest = sha256_file(tx.epcb2_path)
    assert joint_window(tx, tracks, cfg, "GND", 6, .5, [dict(added_mm2=1.25)]) is None
    for net in ("AGND", None):
        assert joint_window(tx, tracks, cfg, net, 6, .5, []) is None
    assert sha256_file(tx.epcb2_path) == digest
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)


def test_pair_search_with_absent_neighbors_keeps_associated_copper_fixed(tmp_path):
    tx, cfg = _fixture(tmp_path / "pcb")
    cp = tx.begin()
    # The minimal routing fixture has only isolated plane rectangles.
    tx.append_records([("PAD", "ground", dict(netName="GND", centerX=125, centerY=175, layerId=2,
                        defaultPad=dict(padType="RECT", width=12, height=12)))])
    pads = [(400, 810, "USB_DP"), (430, 810, "USB_DM"), (614, 425, "USB_DP"), (900, 485, "USB_DM")]
    tx.append_records([("PAD", f"terminal{i}", dict(netName=net, centerX=x, centerY=y, layerId=1,
                       defaultPad=dict(padType="RECT", width=10, height=14))) for i, (x, y, net) in enumerate(pads)])
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))
    before = tx.project
    route = route_pair(tx, cfg, **_plans(before, cfg)[0][1])
    assert any("joint" in trial for trial in route["fanout_trials"])
    assert "reference_detour" not in route
    saved = tx.refresh()
    verify_pair(saved, saved, route)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert compare_topology(CopperModel(before), CopperModel(saved)).preserved
