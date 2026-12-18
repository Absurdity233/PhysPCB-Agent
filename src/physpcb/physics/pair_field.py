"""Quasi-TEM differential current port on two arbitrary-width outer traces.

The plane and distant boundaries are grounded. Two independent unit-voltage
excitations are needed since an asymmetric pair has no odd-mode symmetry.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import spsolve

from physpcb.physics.field_2d_em import C0_M_S, EPS0


@dataclass(frozen=True)
class PairField:
    zdiff_ohm: float
    mesh_delta_pct: float
    z_matrix_ohm: tuple
    capacitance_pf_m: tuple
    air_capacitance_pf_m: tuple


def _mesh(width, mate, gap, h, t, refinement):
    # Geometric steps away from edges, including *both* sides of the slot.
    # Use the exact corner coordinates for Dirichlet and dielectric masks.
    step = min(t / 2, gap / 6, width / 8, mate / 8, h / 12) / refinement
    ratio = 1 + .35 / refinement

    def ramp(length):
        n = math.ceil(math.log1p(length * (ratio - 1) / step) / math.log(ratio))
        a = np.expm1(np.arange(n + 1) * math.log(ratio))
        return length * (a / a[-1])

    def inside(start, end):
        half = ramp((end - start) / 2)
        return np.r_[start + half[1:], end - half[-2::-1]]

    border = ramp(16 * h)
    xs = np.r_[-width - border[::-1], inside(-width, 0), inside(0, gap),
               inside(gap, gap + mate), gap + mate + border[1:]]
    ys = np.r_[h - ramp(h)[::-1], inside(h, h + t), h + t + border[1:]]
    x, y = np.meshgrid(xs, ys)
    metal = (y >= h) & (y <= h + t)
    ports = np.stack([metal & (x >= -width) & (x <= 0),
                      metal & (x >= gap) & (x <= gap + mate)], axis=-1).reshape(-1, 2)
    free = ~(ports.any(axis=1).reshape(y.shape))
    free[[0, -1], :] = free[:, [0, -1]] = False
    return xs, ys, ports.astype(float), free.ravel()


def _maxwell(mesh, h, er):
    xs, ys, ports, free = mesh
    dx, dy = np.diff(xs), np.diff(ys)
    eps = np.where(ys[1:] <= h, er, 1.)
    # Edge conductances sum the two adjacent half-cell fluxes. Units of
    # length cancel because this is capacitance per unit line length.
    gx = np.convolve(dy * eps, [.5, .5])[:, None] / dx
    gy = (eps / dy)[:, None] * np.convolve(dx, [.5, .5])
    ids = np.arange(free.size).reshape(len(ys), len(xs))
    i = np.r_[ids[:, :-1].ravel(), ids[:-1, :].ravel()]
    j = np.r_[ids[:, 1:].ravel(), ids[1:, :].ravel()]
    g = np.r_[gx.ravel(), gy.ravel()]
    lap = coo_matrix((np.r_[g, g, -g, -g], (np.r_[i, j, i, j], np.r_[i, j, j, i]))).tocsr()
    v = ports.copy()
    v[free] = spsolve(lap[free][:, free], -(lap @ ports)[free])
    c = EPS0 * (ports.T @ (lap @ v))
    if not np.isfinite(c).all() or not np.allclose(c, c.T, atol=1e-20) or c[0, 1] > 0:
        raise ValueError("Invalid Maxwell matrix")
    return (c + c.T) / 2


def _sqrt(matrix):
    values, vectors = np.linalg.eigh(matrix)
    if not np.all(values > 0):
        raise ValueError("Non-positive pair field matrix")
    return (vectors * np.sqrt(values)) @ vectors.T


def _solve(width, mate, gap, h, er, t, refinement):
    mesh = _mesh(width, mate, gap, h, t, refinement)
    air = _maxwell(mesh, h, 1.)
    c = _maxwell(mesh, h, er) if er != 1 else air
    # Positive definite solution of Z C Z = L, L = C_air^-1 / c_light^2.
    root = _sqrt(c)
    inv = np.linalg.inv(root)
    z = inv @ _sqrt(root @ np.linalg.inv(air) @ root) @ inv / C0_M_S
    d = np.array([1., -1.])
    return float(d @ z @ d), z, c, air


@lru_cache(maxsize=512, typed=True)
def solve_pair_field(width_mil, mate_mil, gap_mil, h_mil, er, t_mil):
    """Return differential voltage for opposite 1 A currents on ideal microstrips."""
    args = (width_mil, mate_mil, gap_mil, h_mil, er, t_mil)
    lengths = args[:4] + (t_mil,)
    if (any(type(x) not in (int, float) or not .01 <= x <= 1e5 for x in args)
            or not 1 <= er <= 100 or max(lengths) / min(lengths) > 1e4):
        raise ValueError("Unsupported pair field geometry or dielectric")
    try:
        coarse = _solve(*args, 1)[0]
        fine, z, c, air = _solve(*args, 2)
    except np.linalg.LinAlgError as exc:
        raise ValueError("Invalid pair field solution") from exc
    if not fine > 0 or not math.isfinite(fine):
        raise ValueError("Invalid pair field impedance")
    delta = abs(coarse / fine - 1) * 100
    if not math.isfinite(delta) or delta > 2:
        raise ValueError("Pair field mesh did not converge")

    def freeze(matrix):
        return tuple(tuple(map(float, row)) for row in matrix)

    return PairField(fine, delta, freeze(z), freeze(c * 1e12), freeze(air * 1e12))
