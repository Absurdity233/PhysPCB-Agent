from __future__ import annotations

import pytest

from physpcb.models import ComponentModel, FillRegionModel, PadModel, PcbProjectModel, PourModel, PowerSpec, TrackModel
from physpcb.parser import _extract_closed_copper_rings
from physpcb.physics.ir_drop import solve_ir_drop
from physpcb.schematic import infer_power_loads_from_project


def _track(track_id, start_x, end_x, *, layer=1):
    return TrackModel(track_id, 1, "VCC", layer, start_x, 0.0, end_x, 0.0, 10.0)


def _ring(left, bottom, right, top):
    return [(left, bottom), (right, bottom), (right, top), (left, top), (left, bottom)]


def _solve(tracks, *, pours=None, fills=None, net="VCC", load_xy=(300.0, 0.0)):
    project = PcbProjectModel(
        project_dir="", epcb2_path="", tracks={tr.line_id: tr for tr in tracks},
        pours=pours or {}, fill_regions=fills or {},
    )
    return solve_ir_drop(project, PowerSpec(
        net_name=net, source_xy=(0.0, 0.0), loads=[{"xy": load_xy, "current_a": 4.0}],
    ))


def test_missing_net_is_an_unverified_measurement() -> None:
    result = _solve([_track("line", 0, 300)], net="VCC-typo")
    assert not result.connectivity_verified
    assert [finding.code for finding in result.findings] == ["POWER_NET_COPPER_MISSING"]


@pytest.mark.parametrize("pours", [
    {},
    {"p": PourModel("p", "VCC", 1, "remote", filled_polygons=[_ring(0, 30, 300, 60)])},
    {"p": PourModel("p", "VCC", 2, "wrong-layer", filled_polygons=[_ring(90, -10, 210, 10)])},
    {"p": PourModel("p", "VCC", 1, "outline-only", outline_polygons=[_ring(90, -10, 210, 10)])},
    {"p": PourModel("p", "VCC", 1, "split-islands",
                    filled_polygons=[_ring(90, -10, 135, 10), _ring(165, -10, 210, 10)])},
    {"p": PourModel("p", "VCC", 1, "reaching-cutout",
                    filled_polygons=[_ring(90, -10, 210, 10), _ring(135, -10, 165, 10)])},
])
def test_open_power_net_stays_open_with_nonconductive_pours(pours) -> None:
    result = _solve([_track("source", 0, 100), _track("load", 200, 300)], pours=pours)
    assert not result.connectivity_verified
    assert result.findings[-1].code == "POWER_LOAD_DISCONNECTED"


@pytest.mark.parametrize("kind", ["POURED", "FILL"])
def test_physical_copper_bridge_connects_two_tracks(kind) -> None:
    ring = _ring(90, -10, 210, 10)
    pours = {"p": PourModel("p", "VCC", 1, "bridge", filled_polygons=[ring])}
    fills = {"f": FillRegionModel("f", "VCC", 1, polygons=[ring])}
    result = _solve(
        [_track("source", 0, 100), _track("load", 200, 300)],
        pours=pours if kind == "POURED" else None,
        fills=fills if kind == "FILL" else None,
    )
    assert result.connectivity_verified
    assert result.max_drop_mv > 0


def test_explicit_load_coord_cannot_snap_to_a_distant_track() -> None:
    result = _solve([_track("line", 0, 300)], load_xy=(300, 40))
    assert not result.connectivity_verified
    assert result.findings[-1].code == "POWER_LOAD_UNRESOLVED"


def test_filled_copper_without_routes_has_measurable_drop() -> None:
    result = _solve([], fills={"f": FillRegionModel("f", "VCC", 1, polygons=[_ring(0, -10, 300, 10)])})
    assert result.connectivity_verified
    assert result.max_drop_mv > 0


def test_trace_intersections_can_link_endpoints_at_different_coordinates() -> None:
    first = _track("horizontal", 0, 200)
    second = TrackModel("vertical", 2, "VCC", 1, 150.0, -100.0, 150.0, 100.0, 10.0)
    result = _solve([first, second], load_xy=(150.0, 100.0))
    assert result.connectivity_verified
    assert result.max_drop_mv > 0


def test_unsupported_curved_or_unclosed_paths_are_not_copper_evidence() -> None:
    arc_as_cutout = [125, 0, "ARC", 180, 175, 0, "ARC", 180, 125, 0]
    shell = [90, -20, "L", 210, -20, 210, 20, 90, 20, 90, -20]
    assert _extract_closed_copper_rings(shell) == [_ring(90, -20, 210, 20)]
    assert _extract_closed_copper_rings([shell, arc_as_cutout]) == []
    assert _extract_closed_copper_rings(shell[:-2]) == []
    assert _extract_closed_copper_rings(["R", 90, 20, 120, 40, 4, 4]) == []

    # Legacy projection can still describe an apparent bridge for other
    # analyses. When strict geometry is unavailable it cannot prove conduction.
    legacy_ring = _ring(90, -20, 210, 20)
    pour = PourModel("p", "VCC", 1, "curved", filled_polygons=[legacy_ring], connectivity_polygons=[])
    result = _solve([_track("source", 0, 100), _track("load", 200, 300)], pours={"p": pour})
    assert not result.connectivity_verified
    assert result.findings[-1].code == "POWER_LOAD_DISCONNECTED"


def test_unmodelled_drill_type_does_not_connect_layers() -> None:
    from physpcb.models import ViaModel

    top = _track("top", 0, 100)
    bottom = _track("bottom", 100, 300, layer=2)
    via = ViaModel("test-via", 1, "VCC", 100.0, 0.0, 8.0, 24.0, via_type="BLIND")
    project = PcbProjectModel(
        project_dir="", epcb2_path="", tracks={tr.line_id: tr for tr in (top, bottom)},
        vias={via.via_id: via},
    )
    spec = PowerSpec(net_name="VCC", source_xy=(0.0, 0.0), loads=[{"xy": (300.0, 0.0), "current_a": 1.0}])
    assert solve_ir_drop(project, spec).findings[-1].code == "POWER_LOAD_DISCONNECTED"
    via.via_type = "NORMAL"
    assert solve_ir_drop(project, spec).connectivity_verified


@pytest.mark.parametrize("connected", [False, True])
def test_terminal_resolution_and_solution_ignore_trace_record_order(connected: bool) -> None:
    tracks = [_track("upstream", 0, 100), _track("downstream", 200, 300)]
    if connected:
        tracks.append(_track("bridge", 100, 200))
    source = PadModel("source-pad", None, "J1", "1", "VCC", 1, 0, 0, 10, 10)
    load = PadModel("load-pad", None, "U1", "2", "VCC", 1, 300, 0, 10, 10)
    explicit = PowerSpec(net_name="VCC", source_pad_id=source.pad_id, loads=[{
        "pad_id": load.pad_id, "current_a": 1.0,
    }])
    unspecified_source = PowerSpec(net_name="VCC", loads=[{"current_a": 1.0}])
    unspecified_load = PowerSpec(net_name="VCC", source_pad_id=source.pad_id, loads=[{"current_a": 1.0}])
    results = []

    for sequence in (tracks, list(reversed(tracks))):
        project = PcbProjectModel(project_dir="", epcb2_path="",
                                  tracks={t.line_id: t for t in sequence}, free_pads=[source, load])
        for spec, code in (
            (unspecified_source, "POWER_SOURCE_CONFIRMATION_REQUIRED"),
            (unspecified_load, "POWER_LOAD_CONFIRMATION_REQUIRED"),
        ):
            result = solve_ir_drop(project, spec)
            assert not result.connectivity_verified
            assert result.findings[-1].code == code
        results.append(solve_ir_drop(project, explicit))

    assert [r.connectivity_verified for r in results] == [connected, connected]
    assert results[0].max_drop_mv == results[1].max_drop_mv
    assert results[0].branch_metrics == results[1].branch_metrics
    assert results[0].endpoints == results[1].endpoints
    assert [endpoint.pad_id for endpoint in results[0].endpoints] == [source.pad_id, load.pad_id]
    assert "供电" in results[0].heatmap_svg
    assert "负载" in results[0].heatmap_svg
    if not connected:
        assert all(r.findings[-1].code == "POWER_LOAD_DISCONNECTED" for r in results)
        assert "未验证" in results[0].heatmap_svg


def test_designator_requires_pin_confirmation_even_on_connected_copper() -> None:
    track = _track("bus", 0, 300)
    source = PadModel("j1-1", "j1", "J1", "1", "VCC", 1, 0, 0, 10, 10)
    alternate = PadModel("j1-2", "j1", "J1", "2", "VCC", 1, 60, 0, 10, 10)
    project = PcbProjectModel(project_dir="", epcb2_path="", tracks={track.line_id: track},
                              free_pads=[alternate, source])
    spec = PowerSpec(net_name="VCC", source_designator="J1", loads=[{"xy": (300, 0), "current_a": 1.0}])

    ambiguous = solve_ir_drop(project, spec)
    assert not ambiguous.connectivity_verified
    assert ambiguous.findings[-1].code == "POWER_SOURCE_CONFIRMATION_REQUIRED"
    assert "J1.1" in ambiguous.findings[-1].evidence and "J1.2" in ambiguous.findings[-1].evidence
    spec.source_pin = "1"
    confirmed = solve_ir_drop(project, spec)
    assert confirmed.connectivity_verified
    assert confirmed.endpoints[0].pad_id == source.pad_id


def test_coordinate_on_multiple_copper_layers_requires_layer_confirmation() -> None:
    tracks = [_track("top", 0, 300), _track("bottom", 0, 300, layer=2)]
    project = PcbProjectModel(project_dir="", epcb2_path="", tracks={t.line_id: t for t in tracks})
    spec = PowerSpec(net_name="VCC", source_xy=(0, 0), loads=[{"xy": (300, 0), "current_a": 1.0}])
    assert solve_ir_drop(project, spec).findings[-1].code == "POWER_SOURCE_CONFIRMATION_REQUIRED"
    spec.source_layer_id = 1
    assert solve_ir_drop(project, spec).findings[-1].code == "POWER_LOAD_CONFIRMATION_REQUIRED"
    spec.loads[0]["layer_id"] = 1
    assert solve_ir_drop(project, spec).connectivity_verified


def test_schematic_multiple_supply_pads_remain_unconfirmed(tmp_path) -> None:
    first = PadModel("u1-1", "u1", "U1", "1", "VCC", 1, 0, 0, 10, 10)
    second = PadModel("u1-2", "u1", "U1", "2", "VCC", 1, 60, 0, 10, 10)
    chip = ComponentModel(
        comp_id="u1", designator="U1", value="STM32", device_name="STM32",
        device_uuid="", footprint_uuid="", footprint_name="", lcsc_part="", jlc_part_class="",
        x=0, y=0, angle=0, layer_id=1, pads=[second, first],
    )
    project = PcbProjectModel(project_dir=str(tmp_path), epcb2_path="", components={"u1": chip})
    ambiguous = infer_power_loads_from_project(project)
    assert not ambiguous.inferred_loads
    assert "请确认 U1" in ambiguous.sch_pcb_mismatch_warnings[0]

    chip.pads.remove(second)
    unique = infer_power_loads_from_project(project)
    assert unique.recommended_specs[0].loads[0]["pad_id"] == first.pad_id
