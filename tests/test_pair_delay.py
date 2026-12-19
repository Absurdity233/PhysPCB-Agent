"""Flight time, constrained tuning, return copper and independent review."""

import math
from dataclasses import replace

import pytest
from shapely.geometry import LineString, Point, box
from test_pair_link import LINK, ROUTING, _tree_board
from test_pair_match import MATCH, _launch_fixture
from test_pair_sections import STACK, _board

from physpcb.agent.optimization_report import _link_section, _pair_gates
from physpcb.agent.pair_corridor import corridor_metrics, cross_bridges
from physpcb.agent.pair_match import _launch, _timed_launch
from physpcb.agent.pair_relief import _split_bend, relieve_parallel
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.models import PadModel, ViaModel
from physpcb.physics.corners import Corner, SearchOptions
from physpcb.physics.impedance import JLCPCB_STACKUPS
from physpcb.physics.pair_delay import link_delay, ps_per_mil
from physpcb.physics.pair_link import link_check, trace_link
from physpcb.tx_engine import make_line_payload, make_via_payload, sha256_file

LAYER = JLCPCB_STACKUPS[STACK]
DELAY = {"max_skew_ps": 0.05, "max_trials": 4}


def _policy(**changes):
    opts = dict(MATCH, max_skew_mil=40, min_supported_in_band_mil=0, delay=DELAY)
    opts.update(changes)
    return dict(ROUTING, link=dict(LINK, matching=opts), joint=dict(ROUTING["joint"], parallel_relief=True))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"max_trials": 1},
        {"max_skew_ps": 1},
        dict(DELAY, max_trials=True),
        dict(DELAY, max_trials=33),
        dict(DELAY, max_trials=0),
        dict(DELAY, max_skew_ps=False),
        dict(DELAY, max_skew_ps=math.nan),
        dict(DELAY, via_excess_l_nh=math.inf),
        dict(DELAY, via_excess_c_pf=-0.01),
        dict(DELAY, limit=1),
    ],
)
def test_delay_requires_finite_explicit_limits(bad):
    with pytest.raises(ValueError, match="delay"):
        SearchOptions.parse({"pair_routing": _policy(delay=bad)})


def test_parallel_relief_requires_explicit_switch():
    policy = _policy()
    SearchOptions.parse({"pair_routing": policy})
    policy["joint"]["parallel_relief"] = 1
    with pytest.raises(ValueError, match="joint"):
        SearchOptions.parse({"pair_routing": policy})


def test_compact_equal_transitions_require_timing_search_and_pitch():
    policy = _policy(spread_only=True)
    SearchOptions.parse({"pair_routing": policy})
    with pytest.raises(ValueError, match="matching"):
        SearchOptions.parse({"pair_routing": dict(policy, link=dict(policy["link"], max_pitch_increase_mil=0))})
    del policy["link"]["matching"]["delay"]
    with pytest.raises(ValueError, match="matching"):
        SearchOptions.parse({"pair_routing": policy})


def test_air_flight_time_excludes_esd_taps_and_series_devices():
    b = _tree_board()
    stack = replace(LAYER, er=1.0)
    expected = 0.0254e9 / 299792458
    trace = trace_link(b, ROUTING)
    timing = link_delay(b, trace, stack, 90, DELAY)
    assert not timing["electrical_timing_verified"]
    assert timing["paths"][0]["planar_ps"] == pytest.approx([620 * expected, 650 * expected])
    assert timing["max_skew_ps"] == pytest.approx(30 * expected)
    b.tracks["tap1"].width = 30
    assert link_delay(b, trace_link(b, ROUTING), stack, 90, DELAY) == timing
    assert ps_per_mil(12, LAYER) > ps_per_mil(6, LAYER) > expected


def test_via_barrel_and_user_excess_are_separate(tmp_path):
    board, _, _ = _launch_fixture(tmp_path)
    trace = trace_link(board, ROUTING)
    timing = link_delay(board, trace, LAYER, 90, dict(DELAY, via_excess_l_nh=0.09, via_excess_c_pf=0.2))
    assert timing["barrel_ps"] == pytest.approx(1.51e9 * math.sqrt(4.5) / 299792458)
    assert timing["via_excess_ps"] == pytest.approx(5.5)
    for row in timing["paths"]:
        assert row["via_ps"] == pytest.approx([2 * (timing["barrel_ps"] + 5.5), 0.0])
        assert row["signed_skew_ps"] == pytest.approx(row["total_ps"][0] - row["total_ps"][1])


def test_corner_width_applied_once_and_delay_gates_are_independent(tmp_path):
    board = _tree_board()
    _, cfg = _board(tmp_path / "txn")
    corner = Corner("thin", copper_scale=0.9, width_delta_mil=-0.5)
    view, _, _ = corner.apply(board, cfg.power_spec, {})
    stack = replace(LAYER, outer_copper_oz=0.9)
    planes = {2: {"GND": box(0, 0, 900, 700)}}
    policy = _policy()
    result = link_check(view, policy, planes, stack, 90, 10)
    expected = link_delay(board, trace_link(board, policy), stack, 90, DELAY, width_delta=-0.5)
    assert result["delay"] == expected
    assert result["failed"] == ["max_skew_ps"] and not result["passed"]
    assert not result["matching"]["checks"]["max_skew_ps"]
    permissive = _policy(delay=dict(DELAY, max_skew_ps=5))
    assert link_check(view, permissive, planes, stack, 90, 10)["passed"]
    legacy = link_check(view, ROUTING, planes, stack, 90, 10)
    assert "delay" not in legacy and not legacy["constraints_required"]
    result["corridor"] = corridor_metrics(
        [t for t in view.tracks.values() if t.net_name in LINK["nets"]], planes, "GND", 6
    )
    assert "标称传播时延估算" in _link_section(result)
    html = _pair_gates({"verified_corners": [{"name": corner.name, "pair_checks": [result]}]})
    assert "时延估算差超限" in html and f"{expected['max_skew_ps']:.4f}" in html


def test_invalid_width_or_layer_never_produces_timing_pass():
    board = _tree_board()
    with pytest.raises(ValueError, match="stack"):
        link_delay(board, trace_link(board, ROUTING), replace(LAYER, layers=4), 90, DELAY)
    with pytest.raises(ValueError, match="Trace"):
        link_delay(board, trace_link(board, ROUTING), LAYER, 90, DELAY, width_delta=-7.1)


def test_compensation_retraces_both_paths_and_honours_skew_budget(tmp_path):
    board, cfg, _ = _launch_fixture(tmp_path)
    # Give DP two actual layer transitions. Set the two DP arm lengths
    # independently to exercise different nominal DM deficits.
    dp = LINK["nets"][1]
    board.tracks["main1"].layer_id = 2
    for n, x in enumerate((310, 730)):
        key = "dp" + str(n)
        board.vias[key] = ViaModel(key, 0, dp, x, 321.65, 12, 20)
    board.tracks["main1"].width = 12
    for j, deficit in enumerate((176, 20)):
        track = board.tracks[f"end{j}1"]
        a, b = trace_link(board, ROUTING)["paths"][j]["planar_mil"]
        length = track.length_mil + a + deficit - b
        track.end_y = track.start_y + length
        track.end_x = track.start_x
        pad = next(p for p in board.all_pads() if p.pad_id == LINK["destinations"][j][1])
        pad.x, pad.y = track.end_x, track.end_y
    policy = _policy(max_skew_mil=6)
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=policy))
    trace = trace_link(board, policy)
    args = board, CopperModel(board), cfg, trace, 6, 0.5, box(15, 15, 885, 685), 90, 70
    launch = _launch(*args)
    (rows, removed, via, move, _), _ = _timed_launch(args, launch, [([], [], [])])
    best = move["delay_search"]["selected"]
    assert best["max_skew_ps"] < DELAY["max_skew_ps"] < best["geometric_match_ps"]
    kept = {k: t for k, t in board.tracks.items() if k not in removed}
    kept.update({t.line_id: t for t in rows})
    view = replace(board, tracks=kept, vias={**board.vias, via.via_id: via})
    after = trace_link(view, policy)
    assert after["branches"] == trace["branches"]
    assert all(0.001 < p["skew_mil"] <= 6 for p in after["paths"])
    assert link_delay(view, after, LAYER, 90, DELAY)["passed"]


@pytest.mark.parametrize("sign", [-1, 1])
def test_split_bend_preserves_anchor_and_length(sign):
    pts = [(0, 0), (100, 0), (110, sign * 10)]
    path = _split_bend(pts, 40, 6, 9.5)
    assert path.length == pytest.approx(LineString(pts).length)
    assert path.distance(Point(100, 0)) < 9.5 / 2
    assert path.coords[0] == pts[0] and path.coords[-1] == pts[-1]
    assert _split_bend(pts, 40, 0.8, 9.5) is None
    assert _split_bend(pts, 97, 6, 9.5) is None
    assert _split_bend([*pts[:2], (90, 10)], 40, 6, 9.5) is None


def test_named_pad_can_extend_strip_without_covering_pad_centre(tmp_path):
    tx, _ = _board(tmp_path / "pcb")
    cp = tx.begin()
    tx.append_records(
        _trim_pours(tx.project, [("cut", 2, box(425, 490, 515, 500))], 1, CopperModel(tx.project))
    )
    board = replace(
        tx.project,
        free_pads=[*tx.project.free_pads, PadModel("land", None, "X", "1", "GND", 2, 507, 487, 30, 30)],
    )
    tracks = [t for t in board.tracks.values() if t.net_name in ROUTING["nets"]]
    spread = {"net": "USB_DM", "width_mil": 50, "mate_width_mil": 50, "overlap_mil": 120}
    args = board, tracks, "GND", spread, 6, 6, 0.5, 1
    _, before = cross_bridges(*args)
    _, after = cross_bridges(*args, pad_anchors=["X.1"])
    assert after[0]["pad_anchors"] == {"land": "X.1"}
    assert after[0]["length_mil"] > before[0]["length_mil"] + 10
    assert max(x for x, y in after[0]["polygon_mil"]) < 498
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)


def test_parallel_move_is_atomic_under_tight_budget(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    cp = tx.begin()
    net = "GPIO1"
    changes = _trim_pours(
        tx.project,
        [(net, 2, box(367, 451, 522, 510)), (net, 1, box(487, 474, 522, 510))],
        2,
        CopperModel(tx.project),
    )
    for key in ("USB_DM410", "USB_DM530"):
        changes.append(("LINE", key, dict(tx.project.tracks[key].raw, width=10)))
    for i, (x, y, u, v) in enumerate([(380, 477, 490, 477), (490, 477, 504, 491)]):
        changes.append(
            (
                "LINE",
                f"leg{i}",
                make_line_payload(net_name=net, layer_id=2, start_x=x, start_y=y, end_x=u, end_y=v, width=10),
            )
        )
    changes.append(
        (
            "VIA",
            "lead",
            make_via_payload(net_name=net, center_x=504, center_y=491, hole_diameter=10, via_diameter=18),
        )
    )
    tx.append_records(changes)
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=_policy()))
    route = {"ground_extensions": []}
    digest = sha256_file(tx.epcb2_path)
    assert not relieve_parallel(tx, cfg, route, "GND", 6, 0.5, 1e-6)
    assert sha256_file(tx.epcb2_path) == digest
    locked = replace(cfg, lock=replace(cfg.lock, locked_nets=[net]))
    assert not relieve_parallel(tx, locked, route, "GND", 6, 0.5, 1)
    assert sha256_file(tx.epcb2_path) == digest
    result = relieve_parallel(tx, cfg, route, "GND", 6, 0.5, 1)
    assert result["net"] == net and result["before_gap_mil"] > result["after_gap_mil"]
    assert result["added_length_mil"] == 0 and not CopperModel(tx.refresh()).shorts
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.0)
