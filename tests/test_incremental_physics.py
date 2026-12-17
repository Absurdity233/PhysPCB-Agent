"""Cached candidate evaluation must be equivalent to a new geometry and solve."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

from shapely.geometry import box

from physpcb.copper import CopperModel
from physpcb.models import (
    ConstraintLock, FillRegionModel, LayerPhysModel, PadModel, PcbProjectModel,
    PourModel, PowerSpec, TrackModel, ViaModel,
)
from physpcb.physics.incremental import RailCache
from physpcb.physics.ir_drop import solve_ir_drop


def _board():
    return PcbProjectModel("", "", tracks={
        "left": TrackModel("left", 1, "VCC", 1, 0, 0, 70, 0, 12),
        "right": TrackModel("right", 2, "VCC", 1, 70, 0, 135, 0, 12),
        "other": TrackModel("other", 3, "USB", 1, 0, 200, 135, 200, 8),
        "bottom": TrackModel("bottom", 4, "VCC", 2, 10, 0, 110, 0, 12),
    }, free_pads=[PadModel("pad", None, "J1", "1", "VCC", 1, 0, 0, 16, 16)],
        vias={"v": ViaModel("v", 1, "VCC", 110, 0, 8, 20)})


def _spec(y=0):
    return PowerSpec("USB" if y else "VCC", source_xy=(0, y),
                     loads=[{"xy": (135, y), "current_a": 1.25}])


def _check(board, snapshot):
    fresh = CopperModel(board)
    assert snapshot.matches(board)
    for field in ("items", "neighbors", "shorts", "components", "track_ends", "unverified", "layers"):
        assert getattr(snapshot, field) == getattr(fresh, field)
    for layer in fresh.layers:
        viewport = box(0, -50, 110, 400)
        assert list(snapshot.query(layer, viewport)) == list(fresh.query(layer, viewport))


def test_adding_and_deleting_foreign_short_preserves_unaffected_contacts():
    board = _board()
    initial = CopperModel(board)
    board.tracks["abc"] = TrackModel("abc", 5, "OTHER", 1, 0, 0, 25, 0, 12)
    edited = initial.updated(board)
    _check(board, edited)
    assert not initial.shorts and edited.shorts
    assert edited.cache_stats["items_rebuilt"] == 1
    assert edited.cache_stats["items_reused"] == len(initial.items)
    assert edited.cache_stats["contacts_reused"] > 0
    assert edited.cache_stats["layers_reused"] == 1
    assert edited.items[1] is initial.items[0]
    del board.tracks["abc"]
    reverted = edited.updated(board)
    _check(board, reverted)
    assert reverted.cache_stats["items_rebuilt"] == 0 and not reverted.shorts
    assert initial.matches(board)


def test_rebuild_mutated_rings_moved_pads_and_plated_layers():
    board = _board()
    rings = [list(box(-10, -10, 10, 10).exterior.coords), list(box(20, 0, 30, 20).exterior.coords)]
    board.pours["p"] = PourModel("p", "VCC", 1, "test", filled_polygons=rings)
    board.fill_regions["f"] = FillRegionModel("f", "USB", 1, [list(box(24, 14, 26, 16).exterior.coords)])
    snapshot = CopperModel(board)
    assert snapshot.shorts
    rings[1][:] = box(160, 0, 165, 5).exterior.coords
    assert not snapshot.matches(board)
    snapshot = snapshot.updated(board)
    _check(board, snapshot)
    assert not snapshot.shorts
    board.free_pads[0].angle = 45
    board.free_pads[0].layer_id = 12
    board.free_pads[0].hole_diameter = 5
    board.layers[15] = LayerPhysModel(15, "L2", "SIGNAL", 0.035, 2)
    snapshot = snapshot.updated(board)
    _check(board, snapshot)
    board.vias["v"].raw["unusedInnerLayers"] = [15]
    board.pours["p"].connectivity_polygons = []
    board.fill_regions["f"].connectivity_polygons = []
    board.free_pads[0].pad_type = "UNKNOWN"
    snapshot = snapshot.updated(board)
    _check(board, snapshot)
    assert len(snapshot.unverified) == 3


def test_only_changed_rail_is_resolved_and_cached_overlay_matches_full_render():
    board, cache = _board(), RailCache()
    main, usb = _spec(), _spec(200)
    original = CopperModel(board)
    vcc = cache.solve(board, main, copper=original)
    other = cache.solve(board, usb)
    vcc.diagnostics["verified"] = False
    vcc.endpoints.clear()
    board.tracks["other"].width = 14
    reused = cache.solve(board, main, copper=original)
    recomputed = cache.solve(board, usb, copper=original)
    assert cache.stats == {"hits": 1, "misses": 3}
    assert reused == solve_ir_drop(board, main)
    assert reused.heatmap_svg != vcc.heatmap_svg
    assert recomputed == solve_ir_drop(board, usb)
    assert other.max_drop_mv > recomputed.max_drop_mv


def test_rail_invalidation_includes_landing_identity_stack_loads_limits_and_solver():
    board, spec, cache = _board(), _spec(), RailCache()
    lock = ConstraintLock()

    def check(**kw):
        expected = solve_ir_drop(board, spec, lock=lock, **kw)
        assert cache.solve(board, spec, lock=lock, **kw) == expected
        assert not cache.stats["hits"]

    check()
    board.free_pads[0].num = "5"
    check()
    spec.loads[0]["current_a"] = 1.5
    check()
    spec.max_drop_mv = 0.001
    check()
    lock.forbid_trace_widening = lock.forbid_layer_change = True
    check()
    board.board_thickness_mm = 2.0
    check()
    board.copper_oz = 2.0
    check()
    board.board_outline = [(-100, -100), (300, -100), (300, 300), (-100, 300)]
    check()
    board.tracks["other"].layer_id = 15
    check()
    check(solver_options={"isothermal_c": 20})
    spec.source_xy = (-180, -180)
    check()
    check()  # An unverified solve is never cached.


def test_generation_cache_only_publishes_verified_reports_after_barrier():
    parent, board, spec = RailCache(max_entries=2), _board(), _spec()

    def evaluate(width):
        local, variant = parent.fork(), deepcopy(board)
        variant.tracks["left"].width = width
        result = local.solve(variant, spec)
        assert result.connectivity_verified
        result.endpoints.clear()
        parent.stage(f"c{width}", local)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(evaluate, [14, 12, 13]))
    before = parent.fork()
    before.solve(board, spec)
    assert before.stats["misses"] == 1
    bad, invalid = parent.fork(), deepcopy(spec)
    invalid.source_xy = (-999, -999)
    assert not bad.solve(board, invalid).connectivity_verified
    parent.stage("c15", bad)
    parent.publish()
    for width in (12, 13, 14):
        board.tracks["left"].width = width
        branch = parent.fork()
        assert branch.solve(board, spec) == solve_ir_drop(board, spec)
        assert branch.stats["hits"] == int(width > 12)


def test_candidate_forks_are_independent():
    board, spec = _board(), _spec()
    baseline = RailCache()
    baseline.solve(board, spec)

    def trial(width):
        candidate, local = deepcopy(board), baseline.fork()
        candidate.tracks["left"].width = width
        result = local.solve(candidate, spec)
        assert result == solve_ir_drop(candidate, spec)
        return local.stats["hits"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(trial, [14, 12, 16, 12])) == [0, 1, 0, 1]
    assert baseline.stats == {"misses": 1, "hits": 0}
    assert board.tracks["left"].width == 12


def test_edited_sheet_invalidates_the_mixed_network_and_preserves_cached_rollback():
    ring = list(box(0, -16, 135, 16).exterior.coords)
    board = PcbProjectModel("", "", pours={"p": PourModel("p", "VCC", 1, "sheet", filled_polygons=[ring])},
                            free_pads=[PadModel("s", None, "A", "1", "VCC", 1, 3, 0, 6, 32),
                                       PadModel("l", None, "B", "2", "VCC", 1, 132, 0, 6, 32)])
    spec = PowerSpec("VCC", source_pad_id="s", loads=[{"pad_id": "l", "current_a": 0.8}])
    cache = RailCache()
    before = cache.solve(board, spec)
    assert before.diagnostics["mesh_converged"]
    board.tracks["other"] = _board().tracks["other"]
    assert cache.solve(board, spec) == solve_ir_drop(board, spec)
    board.pours["p"].filled_polygons.append(list(box(49, -5, 83, 5).exterior.coords))
    narrowed = cache.solve(board, spec)
    assert narrowed == solve_ir_drop(board, spec)
    assert narrowed.diagnostics["drop_mv"] > before.diagnostics["drop_mv"]
    board.pours["p"].filled_polygons.pop()
    del board.tracks["other"]
    assert cache.solve(board, spec) == before
    assert cache.stats == {"misses": 2, "hits": 2}
