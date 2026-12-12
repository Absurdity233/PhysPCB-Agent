"""DFM and return-path checks must use physical, layer-resolved copper."""

from itertools import combinations, permutations

import pytest
from shapely.geometry import LineString, Polygon

from physpcb.copper import CopperModel
from physpcb.models import FillRegionModel, PcbProjectModel, PourModel, TrackModel, ViaModel
from physpcb.physics.dfm_geom import analyze_dfm_geometry, ipc2221_min_clearance_mil
from physpcb.physics.loop_return import _compute_geodesic_return_detour, analyze_loop_and_return


def _rect(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def test_voltage_clearances_match_exhaustive_pairs_and_ignore_record_order():
    tracks = [
        TrackModel("a", 1, "GND", 1, 0, 0, 120, 0, 6),
        TrackModel("b", 2, "MAINS", 1, 0, 21, 120, 21, 6),
        TrackModel("c", 3, "48V", 1, 0, 14, 120, 14, 6),
        TrackModel("d", 4, "SIG", 2, 0, 0, 120, 0, 6),
    ]
    for order in permutations(tracks):
        board = PcbProjectModel("", "", tracks={t.line_id: t for t in order})
        copper = CopperModel(board)
        expected = {
            tuple(sorted((a.element_id, b.element_id)))
            for a, b in combinations(copper.items, 2)
            if a.layer_id == b.layer_id and a.shape.distance(b.shape) < ipc2221_min_clearance_mil(a.net_name, b.net_name)[0]
        }
        report = analyze_dfm_geometry(board, copper=copper)
        assert expected == {("a", "b"), ("a", "c"), ("b", "c")}
        assert [tuple(f.target_ids) for f in report.findings] == sorted(expected)


@pytest.mark.parametrize("kind", ["FILL", "POUR"])
def test_actual_planes_include_cutouts_and_respect_layer_and_board_edge(kind):
    outer = _rect(6, 30, 400, 250)
    hole = _rect(100, 70, 300, 210)
    board = PcbProjectModel("", "", board_outline=_rect(0, 0, 500, 300))
    if kind == "POUR":
        board.pours["plane"] = PourModel("plane", "GND", 1, "", filled_polygons=[outer, hole])
    else:
        board.fill_regions["plane"] = FillRegionModel("plane", "GND", 1, [outer, hole])
    board.tracks["sig"] = TrackModel("sig", 1, "SIG", 1, 150, 140, 250, 140, 8)
    report = analyze_dfm_geometry(board)
    assert report.clearance_violations == 0 and report.edge_violations == 1
    assert report.findings[0].target_ids == ["plane"]
    board.tracks["sig"].start_x = 60
    report = analyze_dfm_geometry(board)
    assert report.clearance_violations == 1
    assert report.findings[0].target_ids == ["plane", "sig"]
    assert report.findings[0].measured_value == 0
    board.tracks["sig"].layer_id = 2
    assert analyze_dfm_geometry(board).clearance_violations == 0


def test_unpoured_outline_and_unknown_fill_do_not_imply_copper():
    ring = _rect(10, 10, 300, 260)
    board = PcbProjectModel(
        "", "", tracks={"clk": TrackModel("clk", 1, "CLK", 1, 20, 140, 260, 140, 8)},
        pours={"a": PourModel("a", "GND", 1, "", outline_polygons=[ring])},
        fill_regions={"b": FillRegionModel("b", "GND", 2, [ring], connectivity_polygons=[])},
    )
    copper = CopperModel(board)
    assert analyze_dfm_geometry(board, copper=copper).clearance_violations == 0
    report = analyze_loop_and_return(board, copper=copper)
    assert not report.floating_gnd_islands
    assert [f.code for f in report.findings] == ["GND_GEOMETRY_UNVERIFIED"] * 2


def test_return_via_needs_copper_on_both_layers_and_tracks_can_be_split():
    board = PcbProjectModel(
        "", "",
        pours={"main": PourModel("main", "GND", 1, "", filled_polygons=[_rect(0, 0, 220, 220)])},
        fill_regions={"island": FillRegionModel("island", "GND", 2, [_rect(254, 0, 410, 200)])},
        vias={"via": ViaModel("via", 1, "GND", 237, 100, 8, 16)},
    )
    report = analyze_loop_and_return(board)
    assert len(report.floating_gnd_islands) == 1
    assert report.floating_gnd_islands[0].connected_via_count == 0
    board.tracks["left"] = TrackModel("left", 1, "GND", 1, 190, 100, 237, 100, 8)
    assert len(analyze_loop_and_return(board).floating_gnd_islands) == 1
    board.tracks["mid"] = TrackModel("mid", 1, "GND", 2, 237, 100, 248, 100, 8)
    board.tracks["right"] = TrackModel("right", 1, "GND", 2, 248, 100, 285, 100, 8)
    assert not analyze_loop_and_return(board).floating_gnd_islands
    board.vias["via"].via_type = "BLIND"
    assert len(analyze_loop_and_return(board).floating_gnd_islands) == 1


def test_unused_inner_layer_blocks_via_contact():
    plane = _rect(0, 0, 220, 220)
    board = PcbProjectModel(
        "", "",
        pours={key: PourModel(key, "GND", lid, "", filled_polygons=[plane]) for key, lid in (("a", 1), ("b", 15))},
        vias={"via": ViaModel("via", 1, "GND", 100, 100, 8, 16, raw={"unusedInnerLayers": [15]})},
    )
    assert len(analyze_loop_and_return(board).floating_gnd_islands) == 1
    board.vias["via"].raw.clear()
    assert not analyze_loop_and_return(board).floating_gnd_islands


def test_via_in_cutout_cannot_suppress_split_crossing_or_reconnect_island():
    board = PcbProjectModel(
        "", "",
        pours={"ref": PourModel("ref", "GND", 2, "", filled_polygons=[
            _rect(0, 0, 650, 400), _rect(250, 10, 400, 360),
        ])},
        tracks={"clk": TrackModel("clk", 1, "USB_CLK", 1, 150, 100, 500, 100, 8)},
        vias={"via": ViaModel("via", 1, "GND", 325, 100, 8, 16)},
    )
    assert analyze_loop_and_return(board).split_crossing_count == 1


@pytest.mark.parametrize("cut_top", [257, 300])
def test_geodesic_cannot_jump_over_subgrid_slot(cut_top):
    plane = Polygon(_rect(0, 0, 600, 300)).difference(Polygon(_rect(299.5, 0, 300.5, cut_top)))
    detour = _compute_geodesic_return_detour(
        tr_id="clk", net_name="CLK", sig_layer=1, ref_layer=2,
        start_xy=(80, 70), end_xy=(520, 70), ref_copper=plane, grid_n=20,
    )
    assert detour is not None
    if cut_top == 300:
        assert detour.disconnected_planes and not detour.path_mil
        assert detour.geodesic_len_mm is detour.detour_ratio is detour.extra_inductance_nh is None
    else:
        assert not detour.disconnected_planes
        assert plane.covers(LineString(detour.path_mil))
        assert max(y for _, y in detour.path_mil) >= cut_top
