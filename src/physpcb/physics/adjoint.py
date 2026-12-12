"""Frozen-state DC sensitivity of the maximum loaded-terminal drop."""
from __future__ import annotations

import math
from typing import Any, Iterable

import numpy as np
from scipy.sparse.linalg import MatrixRankWarning, spsolve


def unavailable(reason: str) -> dict[str, Any]:
    return {"verified": False, "reason": reason, "tracks": [], "via_segments": []}


def drop_sensitivity(matrix, potential: np.ndarray, source: int, loads: dict[int, float],
                     runs: Iterable[tuple[dict, list[dict]]]) -> dict[str, Any]:
    """Differentiate the production network at its final operating point.

    For G v = i and J = -v[worst], solve G.T lambda = dJ/dv with the
    source eliminated. Each resistance derivative is the product of signed
    primal and adjoint branch currents. G includes all FVM and contact DOFs.
    Uniform runs may condense several original LINE records in series.
    """
    nodes = np.array(list(loads), dtype=int)
    drop = -potential[nodes]
    # An equal-weight subgradient avoids choosing a tied load by record order.
    active = np.flatnonzero(np.isclose(drop, drop.max(), rtol=1e-10, atol=1e-14))
    rhs = np.zeros_like(potential)
    rhs[nodes[active]] = -1.0 / len(active)
    keep = np.arange(len(rhs)) != source
    transpose = matrix[keep][:, keep].T.tocsc()
    adjoint = np.zeros_like(potential)
    try:
        adjoint[keep] = spsolve(transpose, rhs[keep])
    except (ValueError, RuntimeError, ArithmeticError, MatrixRankWarning) as exc:
        return unavailable(f"Adjoint solve failed: {exc}")
    if not np.isfinite(adjoint).all():
        return unavailable("Nonfinite adjoint field")
    residual = float(np.max(np.abs(transpose @ adjoint[keep] - rhs[keep])))
    objective = float(drop[active].mean())
    dual = -sum(float(adjoint[node]) * current for node, current in loads.items())
    reciprocity = abs(dual - objective) / max(abs(objective), 1e-15)
    if not (residual <= 1e-6 and reciprocity <= 1e-6):
        return unavailable("Adjoint residual or reciprocity check failed")

    tracks: dict[str, dict] = {}
    segments = []
    for run, parts in runs:
        if run["kind"] not in {"TRACK", "VIA"}:
            continue
        u, v = run["u"], run["v"]
        d_r = float(1000 * (potential[u] - potential[v]) * (adjoint[u] - adjoint[v]) / run["r_ohm"]**2)
        if not math.isfinite(d_r):
            return unavailable("Nonfinite resistance sensitivity")
        for part in parts:
            key = part["element_id"]
            if part["kind"] == "VIA":
                segments.append({
                    "element_id": key, "layer_id": part["layer_id"], "to_layer_id": part["to_layer_id"],
                    "r_ohm": part["r_ohm"], "d_drop_mv_per_ohm": d_r,
                })
                continue
            width = part["width_mil"]
            record = tracks.setdefault(key, {
                "element_id": key, "layer_id": part["layer_id"], "width_mil": width, "d_drop_mv_per_mil": 0.0,
            })
            record["d_drop_mv_per_mil"] -= d_r * part["r_ohm"] / width
    return {
        "verified": True,
        "objective": "maximum_load_drop_mv",
        "assumptions": "Fixed temperature, topology, contacts and mesh. Equal subgradient at tied loads.",
        "active_load_indices": active.tolist(),
        "adjoint_residual": residual,
        "reciprocity_relative": reciprocity,
        "tracks": sorted(tracks.values(), key=lambda row: (row["d_drop_mv_per_mil"], row["element_id"])),
        "via_segments": sorted(segments, key=lambda row: (row["element_id"], row["layer_id"])),
    }
