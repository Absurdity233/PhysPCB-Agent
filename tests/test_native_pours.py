"""Native V3 arc polarity, pour units, thermal spokes and real inner planes."""

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import Point, Polygon

from physpcb.copper import CopperModel, poured_copper, region_shape
from physpcb.native_paths import CHORD_ERROR_MIL, decode_poured, path_points
from physpcb.parser import _extract_closed_copper_rings, parse_epcb2
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("angle, side", [(180, -1), (-180, 1), (270, -1), (-270, 1)])
def test_arc_sweep_and_sagitta(angle, side):
    pts = path_points([0, 0, "ARC", angle, 100, 0], closed=False)
    assert pts[0] == (0, 0) and pts[-1] == (100, 0)
    assert side * pts[len(pts) // 2][1] > 49
    r = abs(50 / math.sin(math.radians(angle) / 2))
    longest = max(math.dist(a, b) for a, b in zip(pts, pts[1:]))
    assert r - math.sqrt(r*r - (longest / 2)**2) <= CHORD_ERROR_MIL


def test_static_arc_cutout_and_island_are_independent_of_ring_order():
    outer = ["R", 0, 100, 100, 100, 0, 10]
    void = [25, 50, "ARC", 180, 75, 50, "ARC", 180, 25, 50]
    island = [45, 50, "ARC", -180, 55, 50, "ARC", -180, 45, 50]
    for path in ([outer, void, island], [island, outer, void]):
        shape = poured_copper(_extract_closed_copper_rings(path))
        assert shape.contains(Point(50, 50))
        assert not shape.contains(Point(35, 50))
        assert not shape.contains(Point(1, 1))
        assert shape.contains(Point(12, 12))
        expected = 10000 - 100 * (4 - math.pi) - math.pi * (25**2 - 5**2)
        assert shape.area == pytest.approx(expected, abs=3.0)


def test_native_spokes_have_width_and_join_area_in_board_units():
    entries = [
        {"fill": True, "id": "s1", "path": [["R", 0, 10, 3, 10]]},
        {"fill": True, "id": "s2", "path": [["R", 7, 10, 3, 10]]},
        {"fill": False, "id": "spoke", "strokeWidth": 1, "path": [[2, 5, "L", 8, 5]]},
    ]
    shape = poured_copper(decode_poured(entries))
    assert shape.geom_type == "Polygon"
    assert shape.bounds == (0, 0, 100, 100)
    assert shape.area == pytest.approx(6400)
    assert shape.equals(poured_copper(decode_poured(list(reversed(entries)))))
    assert shape.contains(Point(50, 54.9))
    assert not shape.contains(Point(50, 55.1))


@pytest.mark.parametrize("bad", [
    [2, 3, "ARC", 0, 4, 5, 2, 3], [2, 3, "ARC", 360, 2, 3],
    [2, 3, "ARC", 90, 4], [2, 3, "ARC", math.nan, 4, 5, 2, 3],
    [2, 3, "ARC", -90, 4, 5], [2, 3, "UNKNOWN", 4, 5, 2, 3],
])
def test_invalid_contour_invalidates_entire_native_cache(bad):
    assert decode_poured([{"id": "cache", "fill": True, "path": [["R", 0, 10, 10, 10], bad]}]) == []


def test_native_cache_cannot_survive_later_intersecting_foreign_track(tmp_path):
    tx = HardwareTransactionManager.create_sandbox(ROOT / "tests" / "fixtures" / "official_example", tmp_path / "copy")
    before = CopperModel(tx.project)
    assert not before.unverified
    tx.append_records([("LINE", "new_line", make_line_payload(
        net_name="TEST", layer_id=1, start_x=150, start_y=860, end_x=1050, end_y=860, width=10,
    ))])
    assert CopperModel(tx.project).unverified
    assert tx.project == parse_epcb2(tx.epcb2_path)
    assert all(p.filled_polygons and p.connectivity_polygons == [] for p in tx.project.pours.values())
    # A later rebuild with explicit keepout above the new track restores
    # the cache as evidence, regardless of the order of the plane updates.
    updated = []
    for pid in sorted(tx.project.pours, reverse=True):
        rid = json.dumps(["POURED", pid], separators=(",", ":"))
        updated.append(("POURED", rid, {"pourFill": [
            {"id": "new", "fill": True, "path": [["R", 2, 80, 143, 78]]},
        ]}))
    tx.append_records(updated)
    assert not CopperModel(tx.project).unverified
    assert tx.project == parse_epcb2(tx.epcb2_path)


def test_actual_four_layer_5v_lands_and_clearances():
    project = parse_epcb2(ROOT / "cases" / "case5_official_4layer_ai_board" / "project")
    copper = CopperModel(project)
    assert copper.layers == (1, 15, 16, 2)
    assert not copper.unverified and not copper.shorts
    assert not Polygon(project.board_outline).contains(Point(1, -1))
    planes = {p.layer_id: region_shape(p) for p in project.pours.values()}
    assert len(planes[16].interiors) > 300
    for plane in planes.values():
        assert plane.bounds == pytest.approx((14.1, -1935.9, 3785.9, -14.1))
    p = next(v for v in project.vias.values() if v.net_name == "5V")
    assert planes[16].contains(Point(p.x, p.y))
    assert planes[15].distance(Point(p.x, p.y)) > p.via_diameter / 2
    pads = {(p.designator, p.num): p.pad_id for p in project.all_pads()}
    keys = {pads[terminal] for terminal in [("F1", "2"), ("U2", "28"), ("U3", "28"), ("U4", "1")]}
    labels = {item.element_id: label for item, label in zip(copper.items, copper.components)
              if item.element_id in keys or (item.kind == "POUR" and item.layer_id == 16)}
    assert len(labels) == 5 and len(set(labels.values())) == 1
