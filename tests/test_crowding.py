"""Face-current reconstruction, fixed-scale peaks and local inlet diagnostics."""
from pathlib import Path
import runpy

import pytest
from shapely.geometry import Point, box

from physpcb.models import PadModel, PcbProjectModel, PourModel, PowerSpec, TrackModel, ViaModel
from physpcb.physics.crowding import PROBE_MIL, finalize_crowding
from physpcb.physics.fvm_mesh import build_mesh
from physpcb.physics.multiphysics import solve_multiphysics


_sheet = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/validate_multiphysics.py"))["_sheet_coupon"]


def test_uniform_sheet_cross_section_and_total_contact_flux():
    result = solve_multiphysics(*_sheet(128), isothermal_c=20, step_mil=4)
    c = result.diagnostics["crowding"]
    assert result.verified and c["verified"]
    analytical = 3 / (128 * 0.0254 * 0.035)
    assert c["peak_a_mm2"] == pytest.approx(analytical, rel=1e-6)
    assert c["probe_radius_mil"] == PROBE_MIL
    entries = {r["element_id"]: r for r in c["hotspots"] if r["kind"] == "pad_entry"}
    assert entries["source"]["contact_current_a"] == pytest.approx(3, rel=1e-6)
    assert entries["load"]["contact_current_a"] == pytest.approx(-3, rel=1e-6)
    expected = 3 / (16 * 128 * 0.0254**2)
    assert entries["source"]["contact_normal_avg_a_mm2"] == pytest.approx(expected, rel=1e-6)
    assert entries["source"]["contact_normal_peak_a_mm2"] >= expected


def test_neck_hotspot_and_finer_recheck():
    result = solve_multiphysics(*_sheet(32), isothermal_c=20, step_mil=8)
    c = result.diagnostics["crowding"]
    assert result.verified and c["verified"]
    hot = c["hotspots"][0]
    assert hot["kind"] == "neck"
    assert hot["chord_mil"] == pytest.approx(32)
    assert 128 <= hot["xy_mil"][0] <= 256
    assert hot["peak_a_mm2"] > 3 / (32 * 0.0254 * 0.035)
    assert c["mesh_relative"] <= c["mesh_relative_limit"]
    assert c["peak_a_mm2"] == pytest.approx(solve_multiphysics(
        *_sheet(32), isothermal_c=20, step_mil=4).diagnostics["crowding"]["peak_a_mm2"], rel=0.05)


def test_unresolved_local_peak_does_not_reuse_voltage_convergence():
    project, spec = _sheet(32)
    result = solve_multiphysics(project, spec, isothermal_c=20, step_mil=8)
    levels = result.diagnostics["levels"]
    levels[0]["crowding"]["estimated_peak_a_mm2"] *= 2
    crowding = finalize_crowding(project, [], 1, levels)
    assert result.verified and not crowding["verified"]
    assert crowding["peak_a_mm2"] is None and crowding["estimated_peak_a_mm2"] > 0


def test_annular_contact_current_and_refinement_are_local():
    sheet = box(0, -48, 240, 48)
    annulus = Point(16, 0).buffer(12).difference(Point(16, 0).buffer(6))
    coarse = build_mesh(sheet, [annulus], step_mil=8, focus_points=())
    focused = build_mesh(sheet, [annulus], step_mil=8, focus_points=[[120, 0]])
    assert len(focused.cells) > len(coarse.cells)
    assert max(focused.areas[i] for i in focused.contact_weights(Point(120, 0).buffer(4))) <= 4
    assert max(focused.areas[i] for i in focused.contact_weights(box(180, 0, 186, 5))) == 64
    board = PcbProjectModel("", "",
        pours={"p": PourModel("p", "V", 1, "sheet", filled_polygons=[list(sheet.exterior.coords)])},
        free_pads=[PadModel("load", None, "J1", "1", "V", 1, 232, 0, 16, 96)],
        vias={"via": ViaModel("via", 1, "V", 16, 0, 12, 24)})
    spec = PowerSpec("V", source_xy=(16, 0), source_layer_id=2,
                     loads=[dict(pad_id="load", current_a=1.5)])
    result = solve_multiphysics(board, spec, step_mil=4, isothermal_c=20)
    assert result.verified, result.diagnostics
    via = next(r for r in result.diagnostics["crowding"]["hotspots"] if r["kind"] == "via_ring")
    assert via["element_id"] == "via"
    assert via["contact_area_mm2"] == pytest.approx(annulus.area * 0.0254**2)
    assert via["contact_current_a"] == pytest.approx(1.5)


def test_trace_only_entry_probes_and_barrel_current_scale():
    board = PcbProjectModel("", "",
        tracks={"top": TrackModel("top", 1, "V", 1, 0, 0, 100, 0, 10),
                "bt": TrackModel("bt", 1, "V", 2, 100, 0, 200, 0, 10)},
        free_pads=[PadModel("src", None, "J1", "1", "V", 1, 0, 0, 32, 32),
                   PadModel("load", None, "J2", "1", "V", 2, 200, 0, 32, 32)],
        vias={"v": ViaModel("v", 1, "V", 100, 0, 12, 24)})
    spec = PowerSpec("V", source_pad_id="src", loads=[dict(pad_id="load", current_a=1)])
    previous = {}
    for current in (1, 2):
        spec.loads[0]["current_a"] = current
        result = solve_multiphysics(board, spec, isothermal_c=20)
        c = result.diagnostics["crowding"]
        assert result.verified and not c["verified"] and c["peak_a_mm2"] is None
        assert c["section_lower_bound_a_mm2"] == pytest.approx(current / (10 * .0254 * .035))
        assert {r["kind"] for r in c["inlet_estimates"]} == {"pad_entry", "via_entry"}
        for entry in c["inlet_estimates"]:
            assert entry["verified"] and entry["cells"][0] < entry["cells"][1]
            if current == 2:
                assert entry["peak_a_mm2"] == pytest.approx(previous[entry["kind"]] * 2)
            previous[entry["kind"]] = entry["peak_a_mm2"]
