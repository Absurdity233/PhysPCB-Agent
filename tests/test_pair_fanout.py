"""Asymmetric impedance, bounded escape relocation and ground corridor repair."""

from dataclasses import replace

import numpy as np
import pytest
from shapely.geometry import LineString

from physpcb.agent.pair_fanout import fanouts
from physpcb.agent.pair_ground import _detours
from physpcb.agent.pair_review import pair_review, verify_detour, verify_pair
from physpcb.agent.paired_route import _pairs, route_pair, tune_pair_sections
from physpcb.agent.plane_repair import _trim_pours
from physpcb.copper import CopperModel
from physpcb.physics.corners import SearchOptions
from physpcb.physics.field_2d_em import C0_M_S, solve_2d_cross_section_impedance
from physpcb.physics.impedance import analyze_controlled_impedance
from physpcb.physics.pair_field import solve_pair_field
from physpcb.topology import compare_topology
from physpcb.tx_engine import make_line_payload, sha256_file
from test_pair_sections import RULE, _board, _check
from test_paired_route import _fixture, _plans


ROUTING = dict(nets=RULE["nets"], max_via_shift_mil=14, movable_nets=["LED_STATUS"])


def _enabled(cfg, **opts):
    return replace(cfg, optimization=replace(cfg.optimization, pair_routing=dict(ROUTING, **opts)))


def test_field_reciprocity_positive_energy_and_differential_current_port():
    field = solve_pair_field(28., 55., 15., 60., 4.5, 1.37)
    other = solve_pair_field(55., 28., 15., 60., 4.5, 1.37)
    assert field.zdiff_ohm == pytest.approx(other.zdiff_ohm, rel=1e-9)
    assert field.zdiff_ohm < solve_pair_field(28., 55., 28., 60., 4.5, 1.37).zdiff_ohm
    assert field.mesh_delta_pct <= 2
    z = np.array(field.z_matrix_ohm)
    c, air = (np.array(m) * 1e-12 for m in (field.capacitance_pf_m, field.air_capacitance_pf_m))
    assert np.allclose(z[::-1, ::-1], other.z_matrix_ohm)
    assert z[0, 0] > z[1, 1] and c[0, 1] < 0
    for m in (z, c, air):
        assert np.all(np.linalg.eigvalsh(m) > 0)
    assert np.allclose(z @ c @ z, np.linalg.inv(air) / C0_M_S**2, rtol=1e-8, atol=1e-17)
    assert field.zdiff_ohm == pytest.approx(z[0, 0] + z[1, 1] - 2*z[0, 1])


def test_equal_width_limit_matches_independent_odd_mode_field():
    r = solve_2d_cross_section_impedance(structure="MICROSTRIP_DIFF", w_mil=58.59, h_mil=60.,
                                        er=4.5, t_mil=1.37, spacing_or_gap_mil=19.36, render_svg=False)
    assert solve_pair_field(58.59, 58.59, 19.36, 60., 4.5, 1.37).zdiff_ohm == pytest.approx(
        r.z0_or_zdiff_ohm, rel=.025)
    for w in (True, float("nan"), -1, 0, 1e9):
        with pytest.raises(ValueError):
            solve_pair_field(w, 58.59, 19.36, 60., 4.5, 1.37)


def test_asymmetric_gate_rejects_outlier_and_failed_field(tmp_path, monkeypatch):
    tx, cfg = _board(tmp_path / "pcb")
    tune_pair_sections(tx, cfg)
    board = tx.project
    tracks = dict(board.tracks)
    key = "USB_DM410"
    tracks[key] = replace(tracks[key], width=10.)
    board = replace(board, tracks=tracks)
    check = _check(board, cfg)
    assert check["failed"] == ["max_section_error_pct"]
    [part] = [s for s in check["sections"] if s.get("method") == "matrix_fvm"]
    assert part["estimated_ohm"] > 99 and part["mesh_delta_pct"] <= 2

    def unavailable(*args):
        raise ValueError("mesh did not converge")

    monkeypatch.setattr("physpcb.physics.pair_sections.solve_pair_field", unavailable)
    assert _check(board, cfg)["failed"] == ["unmodelled_section"]


@pytest.mark.parametrize("bad", [dict(nets=["USB_DP"]*2), dict(max_via_shift_mil=float("inf")),
                                 dict(max_via_shift_mil=True), dict(max_via_shift_mil=-1),
                                 dict(movable_nets=["GND"]), dict(movable_nets=["USB_DM"]),
                                 dict(movable_nets="LED"), dict(unexpected=1)])
def test_invalid_routing_settings(bad):
    with pytest.raises(ValueError, match="pair_routing"):
        SearchOptions.parse(dict(pair_routing=dict(ROUTING, **bad)))


def test_via_search_preserves_chain_and_improves_sections(tmp_path):
    tx, cfg = _fixture(tmp_path / "pcb")
    cfg = _enabled(cfg)
    cp = tx.begin()
    before = tx.project
    route = route_pair(tx, cfg, **_plans(before, cfg)[0][1])
    move = route["via_move"]
    assert 0 < move["distance_mil"] <= 14
    board = tx.refresh()
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert compare_topology(CopperModel(before), CopperModel(board)).preserved
    assert [k for k, v in before.vias.items() if board.vias[k] != v] == [move["via"]]
    assert pair_review(board, route, cfg)["skew_mm"] < .0001
    assert route["section_refinements"]
    for change in route["section_refinements"]:
        assert change["after_worst_error_ohm"] < change["before_worst_error_ohm"]
    assert route["fanout_trials"][0]["move"] is None
    verify_pair(board, board, route)
    with pytest.raises(ValueError, match="geometry"):
        verify_pair(board, replace(board, vias=before.vias), route)


def test_locked_via_and_budget_exclude_relocation(tmp_path):
    tx, cfg = _fixture(tmp_path / "pcb")
    cfg = _enabled(cfg)
    board = tx.project
    pair = next(_pairs(board, analyze_controlled_impedance(board, stackup_code=cfg.stackup_code), cfg))
    copper = CopperModel(board)
    assert list(fanouts(board, copper, cfg, pair, 6))
    locked = replace(board, vias={k: replace(v, locked=True) for k, v in board.vias.items()})
    assert not list(fanouts(locked, copper, cfg, pair, 6))
    for opt in (replace(cfg, lock=replace(cfg.lock, forbid_layer_change=True)),
                replace(cfg, optimization=replace(cfg.optimization, design_limits=dict(max_via_changes=1))),
                _enabled(cfg, max_via_shift_mil=0)):
        assert not list(fanouts(board, copper, opt, pair, 6))


def test_routing_profile_changes_replay_fingerprint_only_when_enabled():
    from physpcb.agent.ablation import _digest
    legacy = dict(pcb_uuid="p", power_spec={}, optimization={})
    empty = dict(legacy, optimization=dict(pair_routing={}, pair_constraints=[]))
    enabled = dict(legacy, optimization=dict(pair_routing=ROUTING))
    assert _digest(legacy) == _digest(empty) != _digest(enabled)


def test_midspan_tap_forbids_detour(tmp_path):
    from shapely.geometry import Polygon
    tx, cfg = _board(tmp_path / "pcb")
    cp = tx.begin()
    tr = make_line_payload(net_name="LED_STATUS", layer_id=2, start_x=425, end_x=635,
                           start_y=465, end_y=465, width=8)
    tap = dict(tr, startX=530., endX=530., endY=525.)
    tx.append_records([("LINE", "main", tr), ("LINE", "tap", tap)])
    board = tx.project
    border = Polygon(board.board_outline)
    assert not list(_detours(CopperModel(board), board.tracks["main"], border, 6, .5))
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    tx.rollback(cp)


def test_reference_detour_requires_permission_and_net_gain(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    tune_pair_sections(tx, cfg)
    cp = tx.begin("place blocker")
    path = LineString([(425,465), (635,465)])
    raw = make_line_payload(net_name="LED_STATUS", layer_id=2, start_x=425, end_x=635,
                            start_y=465, end_y=465, width=8)
    tx.append_records([("LINE", "block", raw)] + _trim_pours(
        tx.project, [("LED_STATUS", 2, path.buffer(4.25))], 6.25, CopperModel(tx.project)))
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    before, digest = tx.project, sha256_file(tx.epcb2_path)
    for control in (cfg, _enabled(cfg, movable_nets=["LED_OTHER"]),
                    replace(_enabled(cfg), lock=replace(cfg.lock, locked_nets=["led_status"]))):
        with pytest.raises(ValueError):
            tune_pair_sections(tx, control)
        assert sha256_file(tx.epcb2_path) == digest
    detour = tune_pair_sections(tx, _enabled(cfg))["reference_detour"]
    assert detour["net"] == "LED_STATUS" and detour["added_length_mil"] > 0
    assert detour["gain_pct_points"]["USB_DM"] > 0
    after = tx.refresh()
    assert compare_topology(CopperModel(before), CopperModel(after)).preserved
    assert _check(after, cfg)["min_reference_pct"] > _check(before, cfg)["min_reference_pct"]
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    verify_detour(after, after, detour)
    with pytest.raises(ValueError, match="detour"):
        verify_detour(after, before, detour)
