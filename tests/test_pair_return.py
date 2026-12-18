"""Return copper, verified ground transfers and guarded pad bridge trials."""

from dataclasses import replace

import pytest
from shapely.geometry import Point, box

from physpcb.agent.optimization_report import _path_section
from physpcb.agent.pair_corridor import connect_pads
from physpcb.agent.pair_ground import verify_extensions
from physpcb.agent.pair_review import verify_pair
from physpcb.agent.pair_transfer import apply_transfers, verify_transfers
from physpcb.agent.paired_route import _section_corners
from physpcb.agent.plane_repair import _fill, _trim_pours
from physpcb.copper import CopperModel
from physpcb.models import FillRegionModel, PadModel, PcbProjectModel, TrackModel, ViaModel
from physpcb.physics.corners import SearchOptions
from physpcb.physics.pair_return import path_metrics, return_geometry, return_review
from physpcb.tx_engine import make_line_payload, sha256_file
from test_pair_sections import RULE, _board, _check


POLICY = dict(nets=RULE["nets"], max_via_shift_mil=0, full_chain=True, movable_nets=[],
              corridor=dict(width_mil=6, max_area_mm2=1.25),
              return_path=dict(pad_anchors=["FREE_PAD.49"], max_detours=2))


@pytest.mark.parametrize("invalid", [dict(full_chain=False), dict(return_path={}),
                                    dict(return_path=dict(POLICY["return_path"], max_transfer_vias=True)),
                                    dict(return_path=dict(POLICY["return_path"], max_transfer_vias=-1)),
                                    dict(return_path=dict(POLICY["return_path"], max_bevel_trials=True)),
                                    dict(return_path=dict(POLICY["return_path"], max_bevel_trials=0)),
                                    dict(return_path=dict(POLICY["return_path"], max_bevel_trials=9)),
                                    dict(return_path=dict(max_detours=1, pad_anchors="U1.49")),
                                    dict(return_path=dict(max_detours=True, pad_anchors=[])),
                                    dict(return_path=dict(max_detours=4, pad_anchors=[])),
                                    dict(return_path=dict(max_detours=0, pad_anchors=["U1.*"])),
                                    dict(return_path=dict(max_detours=1, pad_anchors=["U1.49", "U1.49"]))])
def test_return_config_rejects_ambiguous_permissions(invalid):
    with pytest.raises(ValueError, match="return_path"):
        SearchOptions.parse(dict(pair_routing={**POLICY, **invalid}))


def test_bevel_budget_round_trips_without_changing_permissions():
    routing = dict(POLICY, return_path=dict(POLICY["return_path"], max_bevel_trials=8))
    assert SearchOptions.parse(dict(pair_routing=routing)).pair_routing == routing


def _sample():
    # A distant ground pad connects through a narrow neck on L1 and
    # through a plated connection to the broad L2 reference.
    board = PcbProjectModel("", "")
    board.free_pads = [PadModel("main", None, "U1", "1", "GND", 1, 30, 100, 24, 24),
                       PadModel("remote", None, "U2", "1", "GND", 1, 210, 100, 40, 40)]
    board.fill_regions = {
        "top": FillRegionModel("top", "GND", 1, [list(box(0, 0, 100, 200).exterior.coords)]),
        "bottom": FillRegionModel("bottom", "GND", 2, [list(box(0, 0, 300, 200).exterior.coords)])}
    board.tracks = {"neck": TrackModel("neck", 1, "GND", 1, 90, 100, 205, 100, 4),
                    "test": TrackModel("test", 2, "USB_DP", 2, 198, 112, 222, 112, 8)}
    board.vias = {"g": ViaModel("g", 0, "GND", 210, 100, 10, 24)}
    return board


def _geometry(b):
    return return_geometry(b, CopperModel(b), "GND", 6)


def test_ground_return_needs_two_actual_landings_and_respects_drill_holes():
    b = _sample()
    g = _geometry(b)
    assert g.depth["remote"] == 1
    assert g.transfers == {"g": (210, 100)}
    assert all(not area.covers(Point(210, 100)) for area in g.copper.values())
    assert g.cores[1].covers(Point(210, 112))
    assert not g.cores[1].covers(Point(150, 100))
    # Remove the opposite landing but retain the through hole and the top contact.
    single = replace(b, fill_regions={"top": b.fill_regions["top"]})
    g = _geometry(single)
    assert g.transfers == {} and g.depth["remote"] is None
    assert g.copper[1].covers(Point(210, 112))
    assert not g.cores[1].covers(Point(210, 112))
    t = b.tracks["neck"]
    restored = replace(single, tracks={**b.tracks, "neck": replace(t, width=8)})
    assert _geometry(restored).depth["remote"] == 0


def test_floating_pad_and_other_ground_are_never_substituted():
    b = _sample()
    signal = b.tracks["test"]
    b = replace(b, tracks={"test": signal}, vias={})
    g = _geometry(b)
    assert "remote" not in g.pads and g.copper[1].distance(Point(210, 112)) > 100
    b.free_pads[1] = replace(b.free_pads[1], net_name="AGND")
    assert _geometry(b).copper[1].distance(Point(210, 112)) > 100
    assert return_geometry(b, CopperModel(b), "AGND", 6) is None
    assert not return_review(b, [signal], None, 6)["verified"]


def test_transfer_distances_and_diagnostic_only_report():
    b = _sample()
    b.vias["signal"] = ViaModel("signal", 0, "USB_DP", 270, 100, 10, 20)
    data = return_review(b, [b.tracks["test"]], _geometry(b), 6)
    assert data["transitions"][0]["distance_mil"] == 60.
    assert data["pads"][0]["min_transfers"] == 1
    assert data["reachable"]["min_reference_pct"] == 100.
    assert "足宽可达投影" in _path_section(data)
    data["pads"][0]["pin"] = "<script>"
    assert "<script>" not in _path_section(data)


def test_bevel_scoring_counts_asymmetric_outliers_at_every_corner(tmp_path):
    _, cfg = _board(tmp_path / "pcb")
    a = TrackModel("a", 0, "USB_DP", 1, 0, 0, 100, 0, 58.59)
    b = TrackModel("b", 0, "USB_DM", 1, 10, 69.8169, 110, 69.8169, 41.95)
    planes = {2: {"GND": box(-1, -1, 120, 90)}}
    cases = _section_corners(cfg, [a, b], planes, "GND", 90, 10)
    assert [r["outside"] for r in cases] == [1, 1, 0]
    assert cases[1]["excess_pct_mil"] > cases[0]["excess_pct_mil"] > 0
    revised = _section_corners(cfg, [a, replace(b, width=44.42)], planes, "GND", 90, 10)
    assert all(r["outside"] == r["unknown"] == 0 and r["supported_mil"] == 90 for r in revised)


def _slot(tmp_path, *, short=True):
    tx, cfg = _board(tmp_path / "pcb")
    cp = tx.begin("two grounded ends separated by a narrow feed")
    records = [
        ("PAD", "anchor", dict(netName="GND", num="49", layerId=2, centerX=530, centerY=465,
                               defaultPad=dict(padType="RECT", width=48, height=50))),
        ("LINE", "feed", make_line_payload(net_name="GND", layer_id=2, start_x=530,
                                           start_y=465, end_x=530, end_y=405, width=4))]
    if short:
        records.extend([("LINE", "USB_DM410", dict(tx.project.tracks["USB_DM410"].raw, startX=455.)),
                        ("LINE", "USB_DM530", dict(tx.project.tracks["USB_DM530"].raw, endX=605.))])
    cut = [("other", 2, box(460, 415, 600, 511))]
    tx.append_records(records + _trim_pours(tx.project, cut, 1, CopperModel(tx.project)))
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))
    tracks = [t for t in tx.project.tracks.values() if t.net_name in RULE["nets"]]
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    return tx, cfg, tracks


def test_joint_bridges_close_return_path_but_do_not_relax_plane_gate(tmp_path):
    tx, cfg, tracks = _slot(tmp_path)
    cp = tx.begin()
    prior = tx.project
    assert _geometry(prior).depth["anchor"] is None
    patches = connect_pads(tx, tracks, cfg, "GND", 6, .5, [])
    assert len(patches) == 2
    board = tx.refresh()
    verify_extensions(board, patches)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
    assert path_metrics(tracks, _geometry(board))["reachable"]["min_reference_pct"] == 100
    check = _check(board, cfg)
    assert not check["passed"] and "min_reference_pct" in check["failed"]
    assert check["max_reference_gap_mil"] > 0
    missing = replace(board, free_pads=[p for p in board.free_pads if p.pad_id != "anchor"])
    with pytest.raises(ValueError, match="Ground pad"):
        verify_extensions(missing, patches)
    with pytest.raises(ValueError, match="extension missing|Ground pad"):
        verify_extensions(prior, patches)


def test_pad_permission_budget_and_new_edge_finding_restore_input(tmp_path):
    tx, cfg, tracks = _slot(tmp_path, short=False)
    digest = sha256_file(tx.epcb2_path)
    cp = tx.begin()
    # Longer traces would trigger new PLANE_EDGE_PROXIMITY findings after filling.
    assert not connect_pads(tx, tracks, cfg, "GND", 6, .5, [])
    disabled = dict(POLICY, return_path=dict(pad_anchors=[], max_detours=0))
    for control in [replace(cfg, optimization=replace(cfg.optimization, pair_routing=disabled)),
                    replace(cfg, lock=replace(cfg.lock, locked_nets=["gnd"])),
                    replace(cfg, lock=replace(cfg.lock, forbid_layer_change=True))]:
        assert not connect_pads(tx, tracks, control, "GND", 6, .5, [])
    assert not connect_pads(tx, tracks, cfg, "GND", 6, .5, [dict(added_mm2=1.25)])
    assert sha256_file(tx.epcb2_path) == digest
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)


def test_additional_neighbor_changes_are_verified():
    b = _sample()
    route = dict(after_mil={"USB_DP": 24., "USB_DM": 0.}, additional_detours=[dict(net="LED_STATUS")])
    extra = TrackModel("neighbor", 0, "LED_STATUS", 1, 10, 400, 240, 400, 6)
    before = replace(b, tracks={**b.tracks, extra.line_id: extra})
    with pytest.raises(ValueError, match="detour"):
        verify_pair(before, b, route)


def test_residual_via_budget_restores_a_narrow_neck_and_requires_saved_landing(tmp_path):
    tx, cfg = _board(tmp_path / "pcb")
    cp = tx.begin()
    cut = [("other", 2, box(380, 350, 690, 520))]
    feed = make_line_payload(net_name="GND", layer_id=2, start_x=530, start_y=330, end_x=530, end_y=430, width=4)
    tx.append_records(_trim_pours(tx.project, cut, 1, CopperModel(tx.project))
                      + [_fill(2, "GND", box(395, 394, 675, 504)), ("LINE", "feed", feed)])
    before = tx.project
    route = dict(after_mil=dict.fromkeys(RULE["nets"]), reference_preview=dict(reference_net="GND"))
    policy = dict(POLICY, return_path=dict(POLICY["return_path"], max_transfer_vias=1))
    cfg = replace(cfg, optimization=replace(cfg.optimization, pair_routing=policy))
    digest = sha256_file(tx.epcb2_path)
    for blocked in (replace(cfg, lock=replace(cfg.lock, locked_nets=["gnd"])),
                    replace(cfg, lock=replace(cfg.lock, forbid_layer_change=True)),
                    replace(cfg, optimization=replace(cfg.optimization, design_limits=dict(max_via_changes=0))),
                    replace(cfg, optimization=replace(cfg.optimization, pair_routing=POLICY))):
        assert not apply_transfers(tx, before, blocked, route)
        assert sha256_file(tx.epcb2_path) == digest
    [site] = apply_transfers(tx, before, cfg, route)
    assert site["layer"] == 2 and site["gain_pct_points"] == {"USB_DP": 0., "USB_DM": 100.}
    route["return_transfers"] = [site]
    verify_transfers(tx.refresh(), route)
    with pytest.raises(ValueError, match="return transfer"):
        verify_transfers(before, route)
    assert not apply_transfers(tx, before, cfg, route)
    assert tx.verify_lock_integrity(cp)[:2] == (True, 0.)
