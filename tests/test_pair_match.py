"""Matched connector escapes, equal transitions and independent saved-board limits."""

from dataclasses import replace
from itertools import pairwise

import pytest
from shapely.geometry import LineString, Point, box
from test_pair_link import LINK, ROUTING, _tree_board
from test_pair_sections import STACK, _board

from physpcb.agent.pair_corridor import _continuous
from physpcb.agent.pair_link import _connector
from physpcb.agent.pair_match import (
    _folds,
    _ground_tie,
    _launch,
    _transitions,
    match_launch,
)
from physpcb.agent.pair_review import _verify_matching
from physpcb.copper import CopperModel
from physpcb.models import PadModel, TrackModel, ViaModel
from physpcb.physics.corners import SearchOptions
from physpcb.physics.impedance import JLCPCB_STACKUPS
from physpcb.physics.pair_link import link_check, trace_link
from physpcb.physics.pair_sections import longest_supported_strip

MATCH = {
    "max_via_shift_mil": 40,
    "max_skew_mil": 0.001,
    "equal_via_count": True,
    "min_supported_in_band_mil": 8,
    "max_reference_gap_mil": 125,
}
POLICY = dict(ROUTING, link=dict(LINK, matching=MATCH))


@pytest.mark.parametrize(
    "change",
    [
        {"max_skew_mil": True},
        {"max_skew_mil": -1},
        {"max_via_shift_mil": float("nan")},
        {"max_reference_gap_mil": float("inf")},
        {"equal_via_count": 1},
        {"extra": True},
        {"ground_tie": ["J.1", "J.1"]},
        {"ground_tie": ["J.A6", "J.1"]},
        {"ground_tie": ["J.G", "J.1"], "equal_via_count": False},
    ],
)
def test_invalid_matching_options(change):
    with pytest.raises(ValueError):
        SearchOptions.parse({"pair_routing": dict(ROUTING, link=dict(LINK, matching={**MATCH, **change}))})


def test_matching_gates_apply_without_strict_sections():
    b = _tree_board()
    stack = JLCPCB_STACKUPS[STACK]
    result = link_check(b, POLICY, {2: {"GND": box(20, 100, 890, 450)}}, stack, 90, 10)
    assert result["constraints_required"] and not result["passed"]
    assert set(result["failed"]) == {"max_skew_mil", "min_supported_in_band_mil"}
    assert result["matching"]["max_skew_mil"] == 30
    assert result["matching"]["equal_via_count"]
    lands = {2: {"GND": box(30, 150, 590, 500)}}
    result = link_check(b, POLICY, lands, stack, 90, 10)
    assert "max_reference_gap_mil" in result["failed"]
    assert result["matching"]["max_reference_gap_mil"] > 200


def test_separate_slices_are_not_one_qualified_interval():
    a = TrackModel("a", 0, "N", 1, 0, 0, 100, 0, 8)
    b = TrackModel("b", 0, "P", 1, 100, 22, 0, 22, 8)
    ground = box(-5, -5, 105, 26).difference(box(30, 5, 40, 6).union(box(75, 18, 78, 20)))
    assert longest_supported_strip(a, b, ground) == pytest.approx(35)
    assert longest_supported_strip(b, a, ground) == pytest.approx(35)
    assert longest_supported_strip(a, b, None) == 0


def test_two_analytic_lengths_allow_obstacle_alternatives():
    folds = list(_folds(40, 40, 34, 105, 216, 8, 10))
    assert len(folds) > 1
    for a, b, c in folds:
        assert a[-1] == b[-1] == c[0]
        assert LineString(a).length + LineString(c).length == pytest.approx(216)
        assert LineString(b).length + LineString(c).length == pytest.approx(105)
        assert LineString(a).intersection(LineString(b)).equals(Point(c[0]))
        assert all(
            x == u or y == v or abs(x - u) == pytest.approx(abs(y - v))
            for pts in (a, b, c)
            for (x, y), (u, v) in pairwise(pts)
        )
    assert not list(_folds(40, 40, 34, 50, 60, 8, 10))


def _launch_fixture(tmp_path):
    _, cfg = _board(tmp_path / "fixture")
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))
    board = _tree_board()
    # The two ends share the last connector via. The series resistance
    # and ESD branch must not contribute to the launch length.
    for p in board.free_pads:
        if p.pad_id in ("J.A7", "J.B7"):
            p.x, p.y = (500 if p.num == "A7" else 460), 130
    for k in ("end00", "end10"):
        del board.tracks[k]
    m = LINK["nets"][0]
    board.vias = {
        "launch": ViaModel("launch", 0, m, 500, 170, 12, 20),
        "entry": ViaModel("entry", 0, m, 730, 300, 12, 20),
    }
    for idx, pts in enumerate(
        (
            [(500, 170), (500, 164), (500, 130)],
            [(500, 164), (494, 170), (466, 170), (460, 164), (460, 130)],
            [(730, 300), (730, 170), (500, 170)],
        )
    ):
        for n, (a, b) in enumerate(pairwise(pts)):
            k = f"{idx}.{n}"
            board.tracks[k] = TrackModel(k, 0, m, 2 if idx == 2 else 1, *a, *b, 8)
    trace = trace_link(board, POLICY)
    for path, length in zip(trace["paths"], (176, 20)):
        # Inject requested deficits into the local geometry solver only.
        path.update(skew_mil=length, planar_mil=[1000, 1000 + length])
    return board, cfg, trace


def test_launch_preserves_tap_and_retraces_both_branches(tmp_path):
    b, cfg, trace = _launch_fixture(tmp_path)
    before = trace_link(b, POLICY)
    rows, removed, v, move, _ = _launch(b, CopperModel(b), cfg, trace, 6, 0.5, box(15, 15, 885, 685), 90, 70)
    assert 0 < move["distance_mil"] <= 40
    assert (v.x, v.y) != (500, 170) and v.via_id == "launch"
    tracks = {k: t for k, t in b.tracks.items() if k not in removed}
    tracks.update({t.line_id: t for t in rows})
    changed = replace(b, tracks=tracks, vias={**b.vias, "launch": v})
    after = trace_link(changed, POLICY)
    assert after["branches"] == before["branches"]
    assert [
        q["planar_mil"][0] - p["planar_mil"][0] for p, q in zip(before["paths"], after["paths"])
    ] == pytest.approx([176, 20], abs=0.001)
    link = {"policy": POLICY, "tuning": {"matching": {**move, "added_vias_mil": []}}}
    _verify_matching(changed, link)
    with pytest.raises(ValueError, match="migration"):
        _verify_matching(b, link)


@pytest.mark.parametrize("kind", ["via", "group", "locked_net", "shift", "blocked"])
def test_reject_migration_without_legal_clearance_or_authority(tmp_path, kind):
    b, cfg, trace = _launch_fixture(tmp_path)
    if kind == "via":
        b.vias["launch"].locked = True
    elif kind == "group":
        b.tracks["1.1"].raw = {"groupId": 1}
    elif kind == "locked_net":
        cfg = replace(cfg, lock=replace(cfg.lock, locked_nets=["d_m"]))
    elif kind == "shift":
        policy = dict(ROUTING, link=dict(LINK, matching=dict(MATCH, max_via_shift_mil=20)))
        cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=policy))
    else:
        b.tracks["block"] = TrackModel("block", 0, "other", 2, 450, 194, 495, 194, 10)
    with pytest.raises(ValueError):
        _launch(b, CopperModel(b), cfg, trace, 6, 0.5, box(15, 15, 885, 685), 90, 70)


def test_budget_prevents_first_write(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    opt = replace(cfg.optimization, pair_routing=POLICY, design_limits={"max_via_changes": 1})
    cp = tx.begin()
    data = tx.epcb2_path.read_bytes()
    with pytest.raises(ValueError, match="budget"):
        match_launch(tx, tx.project, replace(cfg, optimization=opt), {}, 6, 90, 70)
    assert tx.epcb2_path.read_bytes() == data and tx.verify_lock_integrity(cp)[:2] == (True, 0.0)


def test_equidistant_ramps_and_annuli_clearance(tmp_path):
    _, cfg = _board(tmp_path / "pcb")
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))
    b = _tree_board()
    b.tracks = {k: replace(t, layer_id=2) for k, t in b.tracks.items() if k.startswith("main")}
    via = ViaModel("x", 0, LINK["nets"][0], 30, 30, 12, 20)
    trace = {"legs": [{"destinations": {"J": {"lines": [k]}}} for k in b.tracks]}
    rows, holes, _ = _transitions(b, CopperModel(b), cfg, trace, via, 6, 0.5, box(15, 15, 885, 685), 90, 70)
    assert len(holes) == 2 and Point(holes[0]).distance(Point(holes[1])) >= 28
    assert len([t for t in rows if t.layer_id == 1]) == 1
    lengths = [sum(t.length_mil for t in rows if t.net_name == n) for n in LINK["nets"]]
    assert lengths[0] == pytest.approx(lengths[1]) and lengths[0] > 420


def test_side_entry_finds_ground_when_run_has_no_direct_contact():
    ref = box(0, 0, 100, 20)
    free = box(-20, -20, 120, 100)
    lines = [LineString([(20, 45), (30, 45)])]
    assert not list(_continuous(lines, ref, free, 3))
    shapes = list(_continuous(lines, ref, free, 3, reach=80))
    assert shapes and shapes[0].buffer(-3).covers(lines[0])
    assert not list(_continuous(lines, ref, free.difference(box(-40, 25, 140, 32)), 3, reach=80))


def test_ground_tie_is_static_and_needs_two_real_lands():
    b = _tree_board()
    b.free_pads.extend(
        [
            PadModel("g1", None, "J", "1", "GND", 1, 500, 130, 12, 50),
            PadModel("g2", None, "J", "2", "GND", 1, 555, 130, 32, 32, hole_diameter=14),
        ]
    )
    pins = ["J.1", "J.2"]
    args = (b, CopperModel(b), pins, "GND", 7, 6, 0.5, box(15, 15, 885, 685))
    record, patch = _ground_tie(*args)
    assert record[0] == "FILL" and patch["added_mm2"] > 0
    assert patch["tie_pins"] == {"g1": "J.1", "g2": "J.2"}
    pins[1] = "J.B7"
    with pytest.raises(ValueError, match="land"):
        _ground_tie(*args)


def test_compact_tuning_merges_unchanged_sections(tmp_path):
    _, cfg = _board(tmp_path / "pcb")
    policy = dict(ROUTING, link=dict(LINK, matching=dict(MATCH, equal_via_count=False, spread_only=True)))
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=policy))
    b = _tree_board()
    rows, tuning = _connector(b, CopperModel(b), cfg, trace_link(b, policy), 6, 100, 90)
    assert tuning["spread"] and len(rows) == 8
    assert len([t for t in rows if t.width > 8]) == 2
    view = replace(b, tracks={**b.tracks, **{t.line_id: t for t in rows}})
    assert all(p["skew_mil"] < 30 for p in trace_link(view, policy)["paths"])
