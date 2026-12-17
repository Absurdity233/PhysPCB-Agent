"""Real copper, holes, damaged paths, and cache invalidation on custom pads."""
from dataclasses import replace

import pytest
from shapely.geometry import Point

from physpcb.copper import CopperModel, pad_shape
from physpcb.models import PadModel, PcbProjectModel, PowerSpec, TrackModel
from physpcb.operators import _pad_obstacle
from physpcb.parser import _pad_geometry
from physpcb.physics.incremental import RailCache
from physpcb.physics.ir_drop import solve_ir_drop


def make_pad(path, *, bottom=False, angle=0, free=False, **extra):
    data = dict(centerX=10, centerY=20, defaultPad=dict(padType="POLYGON", path=path), **extra)
    return PadModel("p", None, "J1", "A4B9", "5V", 2 if bottom else 1, 0, 0, angle=angle,
                    **_pad_geometry(data, bottom=bottom, free=free))


NOTCH = [0, 10, "L", 20, 10, 20, 30, 13, 30, 13, 15, 7, 15, 7, 30, 0, 30, 0, 10]


def test_notch_stays_open_across_rotation_mirror_and_incremental_rebuild():
    pad = make_pad(NOTCH)
    top = pad_shape(pad)
    assert top.area == 310 and not top.covers(Point(0, 0)) and top.contains(Point(0, -8))
    assert _pad_obstacle(pad).equals(top)
    mirrored = pad_shape(make_pad(NOTCH, bottom=True, angle=90))
    assert mirrored.contains(Point(-8, 0)) and not mirrored.contains(Point(8, 0))
    board = PcbProjectModel("", "", free_pads=[pad], tracks={
        "other": TrackModel("other", 1, "USB", 1, 0, 0, 0, 25, 2),
    })
    snapshot = CopperModel(board)
    assert not snapshot.shorts
    item = next(i for i in snapshot.items if i.kind == "PAD")
    assert item.shape.covers(Point(item.xy))
    board.free_pads[0] = make_pad(["R", 0, 30, 20, 20], free=True)
    assert not snapshot.matches(board)
    changed = snapshot.updated(board)
    assert changed.shorts and changed.shorts == CopperModel(board).shorts


def test_arc_and_nested_cutout_preserve_actual_copper_and_annular_ring():
    pad = make_pad([["R", 0, 30, 20, 20, 0, 2], ["R", 12, 24, 4, 8]])
    shape = pad_shape(pad)
    assert len(shape.interiors) == 1 and 360 < shape.area < 368
    assert not shape.covers(Point(4, 2))
    assert not pad_shape(replace(pad, hole_diameter=2)).covers(Point(0, 0))
    assert pad_shape(replace(pad, hole_diameter=10)).is_empty


@pytest.mark.parametrize("path", [
    [], [0, 0, 10, 0, 10, 10], [0, 0, 10, 10, 10, 0, 0, 10, 0, 0],
    [["R", 0, 5, 5, 5], ["R", 8, 5, 5, 5]], [0, 0, "ARC", 90],
    [0, 10, 20, 10, float("nan"), 20, 0, 10],
])
def test_unresolved_shape_never_falls_back_to_a_rectangle(path):
    pad = make_pad(path)
    assert pad_shape(pad).is_empty
    assert CopperModel(PcbProjectModel("", "", free_pads=[pad])).unverified
    with pytest.raises(ValueError, match="Unverified polygon"):
        _pad_obstacle(pad)


def test_source_pin_resolves_only_when_copper_touches_load_path():
    board = PcbProjectModel("", "", free_pads=[make_pad(["R", 0, 30, 20, 20])], tracks={
        "t": TrackModel("t", 1, "5V", 1, 0, 0, 0, 80, 2),
    })
    spec = PowerSpec("5V", source_designator="J1", source_pin="A4B9",
                     loads=[{"xy": (0, 80), "current_a": 0.03}])
    cache = RailCache()
    first = cache.solve(board, spec)
    assert first.connectivity_verified and 'fill-rule="evenodd"' in first.heatmap_svg
    board.free_pads[0] = make_pad(NOTCH)
    opened = cache.solve(board, spec)
    assert not opened.connectivity_verified and opened == solve_ir_drop(board, spec)
    assert cache.stats == {"hits": 0, "misses": 2}
    board.free_pads[0] = make_pad(NOTCH, specialPad={"unsupported": []})
    assert cache.solve(board, spec).diagnostics["code"] == "POWER_SOURCE_UNRESOLVED"
