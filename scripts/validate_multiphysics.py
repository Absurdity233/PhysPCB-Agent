"""Rebuild analytical and independent scikit-fem references for the production DC solver.

Run `python scripts/validate_multiphysics.py` after installing the dev extra.
The reference problem uses 20 C copper, ideal end electrodes and insulated
sidewalls. Its mesh, stiffness assembly and constants are independent of the
PhysPCB copper graph and finite-volume discretization.
"""

from __future__ import annotations

import json
import math
from importlib.metadata import version
from typing import Any

import numpy as np
from skfem import Basis, ElementTriP1, MeshTri, asm, condense, solve
from skfem.models.poisson import laplace

from physpcb.models import LayerPhysModel, PadModel, PcbProjectModel, PourModel, PowerSpec, ViaModel


RHO_20_OHM_M = 1.724e-8
THICKNESS_M = 35e-6
CURRENT_A = 3.0
REFERENCE_DELTA_LIMIT_PCT = 0.25


def _sheet_reference(neck_mil: int, step_mil: int) -> dict[str, Any]:
    """Solve a unit potential difference and infer R from FEM electrode reactions.

    The equipotential pads end at x=16 and x=368 mil. Omit the pad interiors
    from the field problem. Every change in cross section lies on a mesh line.
    """
    if any(n % step_mil for n in (16, neck_mil / 2)):
        raise ValueError("Reference grid must align with the pad edges and neck")
    mesh = MeshTri.init_tensor(np.arange(16, 369, step_mil), np.arange(-64, 65, step_mil))
    if neck_mil < 128:
        outside = mesh.elements_satisfying(
            lambda x: (x[0] > 128) & (x[0] < 256) & (np.abs(x[1]) > neck_mil / 2)
        )
        mesh = mesh.remove_elements(outside)
    basis = Basis(mesh, ElementTriP1())
    matrix = asm(laplace, basis)
    left = np.flatnonzero(mesh.p[0] == 16)
    right = np.flatnonzero(mesh.p[0] == 368)
    voltage = basis.zeros()
    voltage[left] = 1.0
    solution = solve(*condense(matrix, basis.zeros(), D=np.r_[left, right], x=voltage))
    reaction = matrix @ solution
    flux = float(reaction[left].sum())
    imbalance = abs(float(reaction[right].sum()) + flux)
    if not math.isfinite(flux) or flux <= 0 or not imbalance <= 1e-8 * flux:
        raise ArithmeticError("Independent FEM solve failed electrode current balance")
    return {
        "step_mil": step_mil,
        "triangles": int(mesh.nelements),
        "drop_mv": CURRENT_A * 1e3 * RHO_20_OHM_M / (THICKNESS_M * flux),
        "current_imbalance_fraction": imbalance / flux,
    }


def _sheet_coupon(neck_mil: int) -> tuple[PcbProjectModel, PowerSpec]:
    half = neck_mil / 2
    if neck_mil == 128:
        boundary = [(0, -64), (384, -64), (384, 64), (0, 64), (0, -64)]
    else:
        boundary = [
            (0, -64), (128, -64), (128, -half), (256, -half), (256, -64),
            (384, -64), (384, 64), (256, 64), (256, half), (128, half),
            (128, 64), (0, 64), (0, -64),
        ]
    board = PcbProjectModel(
        "", "", pours={"plane": PourModel("plane", "PWR", 1, "sheet", filled_polygons=[boundary])},
        free_pads=[
            PadModel("source", None, "J1", "1", "PWR", 1, 8, 0, 16, 128),
            PadModel("load", None, "J2", "1", "PWR", 1, 376, 0, 16, 128),
        ],
    )
    return board, PowerSpec(net_name="PWR", copper_oz=1.0, source_pad_id="source",
                            loads=[{"pad_id": "load", "current_a": CURRENT_A}])


def _barrel_coupon() -> tuple[PcbProjectModel, PowerSpec]:
    # Top-to-bottom copper midplanes span 0.10 + 1.30 + 0.15 mm.
    stack = [
        (1, "TOP", 0.035), (361, "SUBSTRATE", 0.065), (15, "SIGNAL", 0.035),
        (362, "SUBSTRATE", 1.265), (16, "SIGNAL", 0.035), (363, "SUBSTRATE", 0.115),
        (2, "BOTTOM", 0.035),
    ]
    board = PcbProjectModel(
        "", "", board_thickness_mm=1.585,
        layers={lid: LayerPhysModel(lid, str(lid), kind, t, i) for i, (lid, kind, t) in enumerate(stack)},
        vias={"barrel": ViaModel("barrel", 1, "PWR", 0, 0, 12, 24)},
    )
    return board, PowerSpec(net_name="PWR", copper_oz=1.0, source_xy=(0, 0), source_layer_id=1,
                            loads=[{"xy": (0, 0), "layer_id": 2, "current_a": CURRENT_A}])


def _compare(name: str, result: Any, reference_mv: float, tolerance_pct: float) -> dict[str, Any]:
    actual = result.max_drop_mv
    if actual is not None and not math.isfinite(actual):
        actual = None
    error = None if actual is None else 100 * abs(actual / reference_mv - 1)
    return {
        "name": name,
        "reference_mv": reference_mv,
        "actual_mv": actual,
        "relative_error_pct": error,
        "tolerance_pct": tolerance_pct,
        "verified": bool(result.verified),
        "ok": bool(result.verified and error is not None and error <= tolerance_pct),
        "diagnostics": result.diagnostics,
    }


def run_validation() -> dict[str, Any]:
    from physpcb.physics.multiphysics import solve_multiphysics

    cases = []
    for name, width, tolerance in (("rectangular_sheet", 128, 2.0), ("necked_sheet", 32, 5.0)):
        coarse = _sheet_reference(width, 2)
        fine = _sheet_reference(width, 1)
        delta_pct = 100 * abs(coarse["drop_mv"] / fine["drop_mv"] - 1)
        board, spec = _sheet_coupon(width)
        result = solve_multiphysics(board, spec, isothermal_c=20.0, step_mil=8.0, max_levels=3)
        case = _compare(name, result, fine["drop_mv"], tolerance)
        case.update(fem=[coarse, fine], fem_refinement_delta_pct=delta_pct, neck_width_mil=width)
        case["ok"] &= delta_pct <= REFERENCE_DELTA_LIMIT_PCT
        if width == 128:
            analytical = CURRENT_A * 1e3 * RHO_20_OHM_M * (352 / 128) / THICKNESS_M
            case["analytical_mv"] = analytical
            case["ok"] &= math.isclose(fine["drop_mv"], analytical, rel_tol=1e-8)
        cases.append(case)

    board, spec = _barrel_coupon()
    result = solve_multiphysics(board, spec, isothermal_c=20.0)
    # Use the difference of two disk areas to independently check the barrel
    # formula. This coupon defines 12 mil as the drill diameter before plating.
    radius_m = 6 * 25.4e-6
    area_m2 = math.pi * (radius_m**2 - (radius_m - 20e-6)**2)
    analytical = CURRENT_A * 1e3 * RHO_20_OHM_M * 1.55e-3 / area_m2
    case = _compare("four_layer_barrel", result, analytical, 0.1)
    case.update(analytical_mv=analytical, plating_um=20, drill_mil=12, conductor_length_mm=1.55)
    cases.append(case)
    return {
        "ok": all(case["ok"] for case in cases),
        "solver": "scikit-fem",
        "solver_version": version("scikit-fem"),
        "current_a": CURRENT_A,
        "isothermal_c": 20.0,
        "resistivity_ohm_m": RHO_20_OHM_M,
        "sheet_thickness_m": THICKNESS_M,
        "fem_refinement_limit_pct": REFERENCE_DELTA_LIMIT_PCT,
        "cases": cases,
    }


if __name__ == "__main__":
    report = run_validation()
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(0 if report["ok"] else 1)
