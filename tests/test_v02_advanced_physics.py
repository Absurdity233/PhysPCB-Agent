"""Unit & integration tests for v0.2 advanced physics kernels:
1. 2D Irregular Copper Pour Finite-Difference (FDM) Electro-Thermal PDE solver
2. JLCPCB Real Stackup Hammerstad-Jensen Single-Ended & Differential Impedance solver + width retuning
3. 45-degree Grid A* Obstacle-Aware Micro-Router + Clearance Violation Self-Healing
4. Schematic (.esch2) V3 parser & Three-Source Load Inference
5. Full PhysPCB-Bench 4-case matrix runner (`physpcb eval`)
"""

from __future__ import annotations

from pathlib import Path

from physpcb.agent.evaluator import evaluate_provider_on_bench
from physpcb.agent.runtime import run_healing_loop
from physpcb.models import LAYER_BOTTOM, LAYER_TOP, ConstraintLock, LayerPhysModel, PcbProjectModel, PowerSpec
from physpcb.parser import parse_epcb2
from physpcb.physics.astar_router import astar_route_45deg
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    analyze_controlled_impedance,
    diff_microstrip_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
)
from physpcb.physics.pour_fdm import solve_pour_fdm_2d
from physpcb.physics.ir_drop import _ordered_active_copper_layers
from physpcb.schematic import infer_power_loads_from_project

ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = ROOT / "cases"


def test_active_copper_layers_follow_physical_stack_order() -> None:
    project = PcbProjectModel(
        project_dir="synthetic",
        epcb2_path="synthetic.epcb2",
        layers={
            15: LayerPhysModel(15, "Inner1", "SIGNAL", 0.035, 2),
            16: LayerPhysModel(16, "Inner2", "SIGNAL", 0.035, 3),
        },
    )

    assert _ordered_active_copper_layers(project, {1, 2, 15, 16}) == [
        LAYER_TOP, 15, 16, LAYER_BOTTOM
    ]


def test_2d_irregular_pour_fdm_detects_slotted_neck_crowding() -> None:
    proj = parse_epcb2(CASES_DIR / "case1_power_pour_neck" / "project")
    fdm = solve_pour_fdm_2d(
        proj,
        net_name="PWR_PLANE",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1040.0, 860.0), "current_a": 5.0, "heat_w": 0.8}],
        copper_oz=1.0,
    )
    assert fdm is not None
    assert fdm.active_cells >= 200
    # Narrow 28-mil neck carrying 5A at 1oz copper must exhibit severe current crowding (> 45 A/mm^2)
    assert fdm.peak_current_density_a_mm2 > 45.0
    assert fdm.max_drop_mv > 10.0
    assert fdm.peak_temp_rise_c > 15.0
    assert 520.0 <= fdm.hotspot_xy_mil[0] <= 680.0
    assert "<svg" in fdm.field_svg
    assert any(f.code == "POUR_CURRENT_CROWDING" for f in fdm.findings)

    # The voltage-drop limit must remain independent from the measured result.
    # Set the current-density and thermal limits above the measured values so
    # this finding can only be caused by the drop threshold.
    drop_only = solve_pour_fdm_2d(
        proj,
        net_name="PWR_PLANE",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1040.0, 860.0), "current_a": 5.0}],
        copper_oz=1.0,
        max_j_a_mm2=1e9,
        max_drop_mv=0.01,
        max_temp_rise_c=1e9,
    )
    assert drop_only is not None
    assert drop_only.max_drop_mv > 0.01
    assert {finding.code for finding in drop_only.findings} == {"POUR_FDM_VOLTAGE_DROP"}


def test_jlcpcb_stackup_impedance_accuracy_and_synthesis() -> None:
    s7628 = JLCPCB_STACKUPS["JLC04161H-7628"]
    s3313 = JLCPCB_STACKUPS["JLC04161H-3313"]

    # Sanity against published JLCPCB impedance values:
    # 50-ohm single-ended on JLC04161H-3313 (~3.9 mil H, Er=4.05) should synthesize ~6-8 mil
    w50_3313 = solve_target_width_mil(50.0, s3313, mode="SINGLE")
    assert 5.0 <= w50_3313 <= 9.0
    z50_check = microstrip_z0_ohm(w50_3313, s3313.h_mil, s3313.er, s3313.t_mil)
    assert abs(z50_check - 50.0) < 0.5

    # 90-ohm USB differential on JLC04161H-7628 (S=6mil) should synthesize ~9-12 mil
    w90_7628 = solve_target_width_mil(90.0, s7628, mode="DIFF", spacing_mil=6.0)
    assert 7.0 <= w90_7628 <= 14.0
    z90_check = diff_microstrip_zdiff_ohm(w90_7628, 6.0, s7628.h_mil, s7628.er, s7628.t_mil)
    assert abs(z90_check - 90.0) < 0.5


def test_case2_highspeed_impedance_and_45deg_astar_reroute(tmp_path: Path) -> None:
    src = CASES_DIR / "case2_highspeed_impedance_astar" / "project"
    proj = parse_epcb2(src)

    # Confirm initial USB impedance mismatch and A* obstacle avoidance work independently
    imp_before = analyze_controlled_impedance(proj, stackup_code="JLC04161H-7628")
    assert len(imp_before.findings) >= 1

    route = astar_route_45deg(
        proj,
        net_name="SPI_CLK",
        layer_id=LAYER_TOP,
        start_xy=(740.0, 825.0),
        end_xy=(1080.0, 825.0),
        trace_width_mil=8.0,
        min_clearance_mil=6.5,
        ignore_track_ids=["c201000000000005"],
    )
    assert route.ok is True
    assert len(route.segments) >= 2  # Must detour around GND via at (900, 825)

    spec = PowerSpec(
        net_name="VDD_3V3",
        source_xy=(150.0, 900.0),
        loads=[{"xy": (650.0, 900.0), "current_a": 1.2}],
        max_drop_mv=50.0,
        max_temp_rise_c=25.0,
        nominal_voltage_v=3.3,
    )
    res = run_healing_loop(
        src,
        tmp_path / "case2_healed",
        spec,
        lock=ConstraintLock(locked_designators=["L1", "L2"]),
        stackup_code="JLC04161H-7628",
        validate_v3_format=True,
    )
    assert res.before.dfm.clearance_violations >= 1
    assert res.after.dfm.clearance_violations == 0
    assert len(res.after.impedance.findings) == 0
    assert res.after.dfm.total_violations == 0
    assert res.lock_displacement_mm == 0.0


def test_esch2_schematic_parser_and_load_inference() -> None:
    proj = parse_epcb2(ROOT / "tests" / "fixtures" / "official_example")
    inf = infer_power_loads_from_project(proj, nominal_voltage_v=5.0)
    assert len(inf.esch2_files) >= 3
    assert len(inf.components) >= 6


def test_physpcb_bench_full_4_case_evaluator(tmp_path: Path) -> None:
    summary = evaluate_provider_on_bench(CASES_DIR, tmp_path / "runs", provider_key=None, verify_cli=False)
    assert summary["total_cases"] == 5
    assert summary["passed_cases"] == 5, f"Benchmark failures: {summary['outcomes']}"
    assert summary["status"] == "PASSED"
