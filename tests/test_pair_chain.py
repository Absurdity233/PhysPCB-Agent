"""Pad-to-pad routing, anchored ribbons and saved-copper integrity."""

from dataclasses import replace

import pytest
from shapely.geometry import LineString, Polygon, box

from physpcb.agent.optimization_report import _pair_section
from physpcb.agent.pair_chain import trace_chain
from physpcb.agent.pair_corridor import _candidates, build_corridors, corridor_metrics
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_review import pair_review, verify_pair
from physpcb.agent.paired_route import route_pair, tune_pair_sections
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.models import TrackModel
from physpcb.physics.corners import SearchOptions
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_line_payload, sha256_file
from test_pair_sections import RULE, _board, _check
from test_paired_route import _fixture, _plans


ROUTE = dict(nets=RULE["nets"], max_via_shift_mil=0, movable_nets=[], full_chain=True)


def _enabled(cfg, **kwargs):
    limits = dict(width_mil=6, max_area_mm2=1)
    limits.update(kwargs)
    return replace(cfg, optimization=replace(cfg.optimization, pair_routing=dict(ROUTE, corridor=limits)))


@pytest.mark.parametrize("invalid", [dict(full_chain=1), dict(corridor={}), dict(corridor=None),
                                    dict(corridor=dict(width_mil=5, max_area_mm2=2)),
                                    dict(corridor=dict(width_mil=6, max_area_mm2=float("inf"))),
                                    dict(corridor=dict(width_mil=6, max_area_mm2=1, stitch="yes"))])
def test_invalid_chain_policy(invalid):
    with pytest.raises(ValueError, match="pair_routing"):
        SearchOptions.parse(dict(pair_routing={**ROUTE, **invalid}))


def test_pad_to_pad_trace_escape_and_saved_pad_change(tmp_path):
    tx, cfg = _fixture(tmp_path / "pcb")
    cfg = _enabled(cfg)
    before_hash = sha256_file(tx.project.epcb2_path)
    with pytest.raises(ValueError, match="two terminal pads"):
        route_pair(tx, cfg, **_plans(tx.project, cfg)[0][1])
    assert sha256_file(tx.project.epcb2_path) == before_hash
    cp = tx.begin()
    pads = [(400, 810, "USB_DP"), (430, 810, "USB_DM"), (614, 425, "USB_DP"), (900, 485, "USB_DM")]
    tx.append_records([("PAD", f"terminal{i}", dict(netName=net, centerX=x, centerY=y, layerId=1,
                                                   defaultPad=dict(padType="RECT", width=10, height=14)))
                       for i, (x, y, net) in enumerate(pads)])
    before = tx.project
    spur = replace(before.tracks["USB_DP0"], line_id="spur", end_x=413, end_y=680)
    with pytest.raises(ValueError, match="Branched"):
        trace_chain(replace(before, tracks=dict(before.tracks, spur=spur)), RULE["nets"], 2)
    route = route_pair(tx, cfg, **_plans(before, cfg)[0][1])
    board = tx.refresh()
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert compare_topology(CopperModel(before), CopperModel(board)).preserved
    assert route["rerouted_terminals"] and board.vias == before.vias
    assert len(route["fanout_trials"]) > 1
    for net, chain in route["chain"].items():
        assert [s["layer"] for s in chain["spans"]] == [1, 2, 1]
        assert chain["length_mil"] == pytest.approx(route["after_mil"][net])
    review = pair_review(board, route, cfg)
    assert review["skew_mm"] < .0001
    assert "足宽覆盖率" in _pair_section(dict(pair_review=review))
    verify_pair(board, board, route)
    moved = [replace(p, x=p.x+1.) if p.pad_id == "terminal0" else p for p in board.free_pads]
    with pytest.raises(ValueError, match="terminal"):
        verify_pair(board, replace(board, free_pads=moved), route)


def test_footprint_joins_bends_and_breaks_at_layer_transition():
    a = TrackModel("a", 0, "USB_DP", 1, 0, 0, 50, 0, 10)
    b = TrackModel("b", 0, "USB_DP", 1, 50, 50, 50, 0, 10)
    c = TrackModel("c", 0, "USB_DP", 2, 50, 50, 100, 50, 10)
    planes = {1: dict(GND=box(40, 40, 110, 60)), 2: dict(GND=box(-10, -10, 60, 40))}
    m = corridor_metrics([a, b, c], planes, "GND", 6)
    assert m["supported_mil"]["USB_DP"] == 137
    assert m["longest_run_mil"]["USB_DP"] == 87
    assert m["longest_gap_mil"]["USB_DP"] == 13


def test_full_width_bypass_obstacle_and_blocked_region():
    plane = box(0, 0, 50, 150)
    line = LineString([(120, 60), (140, 96)])
    space = box(0, 0, 180, 150)
    free = space.difference(box(70, 10, 105, 104))
    [poly] = _candidates([line], [], plane, free, 3, 120)
    assert free.covers(poly) and poly.buffer(-3).covers(line)
    assert not poly.intersection(plane).buffer(-2.4).is_empty
    wall = space.difference(box(70, 0, 105, 150))
    assert not list(_candidates([line], [], plane, wall, 3, 120))


def test_corridor_closes_slot_between_already_covered_axes(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    tune_pair_sections(tx, cfg)
    cp = tx.begin()
    slot = box(460, 490, 475, 510)
    tx.append_records(_trim_pours(tx.project, [("other", 2, slot)], 1, CopperModel(tx.project)))
    before = tx.project
    assert _check(before, cfg)["failed"] == ["strip_gap"]
    tracks = [t for t in before.tracks.values() if t.net_name in RULE["nets"]]
    for blocked in (_enabled(cfg, max_area_mm2=.001),
                    _enabled(replace(cfg, lock=replace(cfg.lock, locked_nets=["gnd"]))),
                    _enabled(replace(cfg, lock=replace(cfg.lock, forbid_layer_change=True)))):
        assert build_corridors(before, tracks, blocked, "GND", 6, .5) == ([], [])
    patches = tune_pair_sections(tx, _enabled(cfg))["ground_extensions"]
    assert len(patches) == 1 and Polygon(patches[0]["polygon_mil"]).covers(slot)
    assert 0 < patches[0]["added_mm2"] <= 1 and patches[0]["strip_gain_mil"] > 0
    verify_extensions(tx.refresh(), patches)
    assert _check(tx.project, cfg)["passed"]
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    with pytest.raises(ValueError, match="extension missing"):
        verify_extensions(before, patches)


def test_isolated_corridor_needs_permitted_via_and_opposite_ground(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    tune_pair_sections(tx, cfg)
    cp = tx.begin()
    walls = [(375, 390), (685, 390), (685, 518), (375, 518), (375, 390)]
    records = [("LINE", f"wall{k}", make_line_payload(net_name="guard", layer_id=2, start_x=x,
                                                      start_y=y, end_x=u, end_y=v, width=8))
               for k, ((x, y), (u, v)) in enumerate(zip(walls, walls[1:]))]
    cut = [("guard", 2, box(364, 379, 696, 529))]
    tx.append_records(records + _trim_pours(tx.project, cut, 1, CopperModel(tx.project)))
    before = tx.project
    tracks = [t for t in before.tracks.values() if t.net_name in RULE["nets"]]
    assert build_corridors(before, tracks, _enabled(cfg, max_area_mm2=3), "GND", 6, .5) == ([], [])
    cfg = _enabled(cfg, max_area_mm2=3, stitch=True)
    cfg = replace(cfg, optimization=replace(cfg.optimization, design_limits=dict(max_via_changes=1)))
    assert build_corridors(before, tracks, cfg, "GND", 6, .5, used_vias=1) == ([], [])
    batch, patches = build_corridors(before, tracks, cfg, "GND", 6, .5)
    assert len(patches) == 1 and patches[0]["stitch"]
    tx.append_records(batch)
    verify_extensions(tx.refresh(), patches)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    with pytest.raises(ValueError, match="stitch"):
        verify_extensions(replace(tx.project, vias=before.vias), patches)
