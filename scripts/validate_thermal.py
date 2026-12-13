"""Check the production layered thermal solve against a separate 3D tetrahedral FEM.

Compare rises above ambient under known surface power. The copper case
resolves each 35 um foil explicitly in FEM. The reduced solver uses its
normal four copper midplanes and FR4 spreading paths.
"""
from __future__ import annotations

import json
import sys
from importlib.metadata import version

import numpy as np
from scipy.sparse.linalg import spsolve
from skfem import Basis, ElementTetP1, FacetBasis, MeshTet, asm
from skfem.models.poisson import laplace, mass, unit_load

from physpcb.copper import CopperModel
from physpcb.models import FillRegionModel, LayerPhysModel, PcbProjectModel
from physpcb.physics.thermal_3d import LayeredBoard

_SIDE_M = 800 * 25.4e-6
_POWER_W = 0.1
_H_TOP, _H_BOTTOM = 14.0, 9.0
_OBSERVABLES = ("top_mean_c", "bottom_mean_c", "top_peak_c", "bottom_peak_c")
_REFINEMENT_LIMIT_PCT = 2.0
_ENERGY_LIMIT = 1e-7


def _fem(copper, subdivisions):
    # Mirror symmetry about the two midlines permits a quarter board.
    axis = np.linspace(0, _SIDE_M / 2, subdivisions + 1)
    # Nominal four-layer stack has 500 um between consecutive copper centers.
    # The bare dielectric coupon covers the 1.5 mm active span.
    segments = [(1.5e-3, 0.30, 6)]
    if copper:
        segments = [(35e-6, 385, 1), (465e-6, 0.30, 2)] * 3 + [(35e-6, 385, 1)]
    z = [0.0]
    for thickness, _, n in segments:
        z.extend(np.linspace(z[-1], z[-1] + thickness, n * (subdivisions // 8) + 1)[1:])
    mesh = MeshTet.init_tensor(axis, axis, np.array(z))
    element = ElementTetP1()
    basis = Basis(mesh, element)
    centroid = mesh.p[2, mesh.t].mean(axis=0)
    # Assemble the thermal operator material by material. No production
    # thermal coefficients, cell areas, or matrix entries are imported.
    stiffness = None
    lower = 0.0
    for thickness, k, _ in segments:
        upper = lower + thickness
        ids = np.flatnonzero((centroid > lower) & (centroid < upper))
        if not ids.size:
            raise ValueError("Empty material region in FEM mesh")
        block = k * asm(laplace, basis.with_elements(ids))
        stiffness = block if stiffness is None else stiffness + block
        lower = upper
    top = mesh.facets_satisfying(lambda x: np.isclose(x[2], 0), boundaries_only=True)
    bot = mesh.facets_satisfying(lambda x: np.isclose(x[2], z[-1]), boundaries_only=True)
    patch = mesh.facets_satisfying(
        lambda x: np.isclose(x[2], 0) & (x[0] < _SIDE_M / 4) & (x[1] < _SIDE_M / 4),
        boundaries_only=True,
    )
    faces = [FacetBasis(mesh, element, facets=facets) for facets in (top, bot, patch)]
    a, b, center = [asm(unit_load, f) for f in faces]
    operator = stiffness + _H_TOP * asm(mass, faces[0]) + _H_BOTTOM * asm(mass, faces[1])
    rhs = np.column_stack([a, center]) * (_POWER_W / 4) / np.array([a.sum(), center.sum()])
    rises = spsolve(operator.tocsc(), rhs)
    result = {}
    for index, kind in enumerate(("uniform", "patch")):
        t = rises[:, index]
        result[kind] = dict(
            top_mean_c=float((a @ t) / a.sum()), bottom_mean_c=float((b @ t) / b.sum()),
            top_peak_c=float(t[mesh.facets[:, top]].max()), bottom_peak_c=float(t[mesh.facets[:, bot]].max()),
            heat_rejected_w=float(4 * (_H_TOP * (a @ t) + _H_BOTTOM * (b @ t))),
            dofs=int(basis.N), tetrahedra=int(mesh.nelements),
        )
    return result


def _production(copper, subdivisions):
    outline = [(0, 0), (800, 0), (800, 800), (0, 800), (0, 0)]
    stack = [(1, "TOP", 0.035), (361, "SUBSTRATE", 0.465), (15, "SIGNAL", 0.035),
             (362, "SUBSTRATE", 0.465), (16, "SIGNAL", 0.035), (363, "SUBSTRATE", 0.465),
             (2, "BOTTOM", 0.035)]
    project = PcbProjectModel(
        "", "", board_outline=outline, board_thickness_mm=1.535,
        layers={lid: LayerPhysModel(lid, str(lid), kind, t, i) for i, (lid, kind, t) in enumerate(stack)},
    )
    if copper:
        project.fill_regions = {
            str(lid): FillRegionModel(str(lid), f"L{lid}", lid, [outline]) for lid in (1, 15, 16, 2)
        }
    config = dict(grid_mm=20.32/subdivisions, h_top=_H_TOP, h_bottom=_H_BOTTOM, k_fr4=0.30)
    board = LayeredBoard(project, CopperModel(project), 1.0, config)
    if board.layers != (1, 15, 16, 2) or board.estimated or board.n != subdivisions**2:
        raise ValueError("Unexpected stack or grid in thermal reference")
    if not np.allclose(np.array(board.fill), float(copper)):
        raise ValueError("Incorrect copper coverage on the reference board")
    result = {}
    patch = np.all(np.abs(board.centers - 400) < 200, axis=1)
    for kind, active in (("uniform", np.ones(board.n, dtype=bool)), ("patch", patch)):
        rhs = np.zeros_like(board.heat)
        weights = board.area * active
        rhs[:board.n] = _POWER_W * weights / weights.sum()
        t = board.solve(rhs)
        top, bottom = t[:board.n], t[-board.n:]
        result[kind] = dict(
            top_mean_c=float(np.average(top, weights=board.area)),
            bottom_mean_c=float(np.average(bottom, weights=board.area)),
            top_peak_c=float(top.max()), bottom_peak_c=float(bottom.max()),
            heat_rejected_w=float(board.cooling @ t), dofs=len(t),
        )
    return result


def _errors(coarse, fine):
    return {k: 100 * abs(coarse[k] / fine[k] - 1.0) for k in _OBSERVABLES}


def _compare(name, actual, reference, limit_pct):
    for solution in (*actual, *reference):
        if not all(np.isfinite(solution[k]) and solution[k] > 0 for k in (*_OBSERVABLES, "heat_rejected_w")):
            raise ValueError("Invalid temperature field or rejected power")
    fields = _errors(actual[1], reference[1])
    refinement = max(max(_errors(*levels).values()) for levels in (actual, reference))
    energy = max(abs(level["heat_rejected_w"] / _POWER_W - 1) for level in (*actual, *reference))
    return dict(
        name=name, points=reference[-1]["dofs"], actual=actual, reference=reference,
        actual_peak_rise_c=actual[-1]["top_peak_c"], reference_peak_rise_c=reference[-1]["top_peak_c"],
        relative_errors_pct=fields, max_relative_error_pct=max(fields.values()), tolerance_pct=limit_pct,
        max_refinement_delta_pct=refinement, max_energy_error_fraction=energy,
        ok=max(fields.values()) <= limit_pct and refinement <= _REFINEMENT_LIMIT_PCT and energy <= _ENERGY_LIMIT,
    )


def run_validation():
    data = dict(
        ok=False, available=True, solver="scikit-fem", solver_version=version("scikit-fem"),
        scope="3D P1 tetrahedra on a symmetric quarter board. Insulated edges, two convecting faces. "
              "Prescribed heat flux. The patch occupies the central quarter of the top surface.",
        power_w=_POWER_W, side_mm=20.32, h_top_w_m2k=_H_TOP, h_bottom_w_m2k=_H_BOTTOM,
        fr4_w_mk=0.30, copper_w_mk=385, bare_span_mm=1.50, copper_stack_mm=1.535,
        refinement_limit_pct=_REFINEMENT_LIMIT_PCT, energy_limit_fraction=_ENERGY_LIMIT, cases=[],
    )
    for copper in (False, True):
        actual = [_production(copper, n) for n in (32, 64)]
        reference = [_fem(copper, n) for n in (8, 16)]
        for kind in (("patch",) if copper else ("uniform", "patch")):
            name = kind + ("_copper" if copper else "_fr4")
            case = _compare(name, [level[kind] for level in actual], [level[kind] for level in reference],
                            1e-6 if kind == "uniform" else 5.0)
            data["cases"].append(case)
    data["ok"] = all(c["ok"] for c in data["cases"])
    return data


if __name__ == "__main__":
    validation = run_validation()
    print(json.dumps(validation, indent=2, allow_nan=False))
    sys.exit(0 if validation["ok"] else 1)
