"""Quasistatic partial-element projection for trace and plated-barrel networks.

SI throughout. Each row follows the branch's signed current reference.
Copper sheets are equipotential, and package inductors have no geometric coupling.
"""
from __future__ import annotations

import math

import numpy as np
from scipy.linalg import eigvalsh, qr, solve, solve_triangular

from physpcb.physics.ir_drop import ALPHA_CU, RHO_CU_20C
from physpcb.physics.pdn_peec import MU0


def _mutual(p, q, radii):
    """Neumann integral using closed-form parallel filaments and 12-point Gauss quadrature."""
    delta = q - p
    lengths = np.linalg.norm(delta, axis=1)
    u = delta / lengths[:, None]
    i, j = np.triu_indices(len(u), k=1)
    dot = np.einsum("ij,ij->i", u[i], u[j])
    active = np.abs(dot) > 1e-10
    i, j, dot = i[active], j[active], dot[active]
    d0 = np.sqrt(radii[i] * radii[j])
    parallel = np.abs(dot) > 1 - 1e-12
    value = np.zeros(len(i))
    if np.any(parallel):
        a, b = i[parallel], j[parallel]
        axis = u[a]
        r = p[b] - p[a]
        x = np.einsum("ij,ij->i", r, axis)
        y = x + lengths[b] * np.sign(dot[parallel])
        d = np.maximum(np.linalg.norm(r - x[:, None] * axis, axis=1), d0[parallel])

        def primitive(z):
            return z * np.arcsinh(z/d) - np.hypot(z, d)

        value[parallel] = primitive(lengths[a]-x) - primitive(lengths[a]-y) - primitive(x) + primitive(y)

    if np.any(~parallel):
        a, b = i[~parallel], j[~parallel]
        grid, weights = np.polynomial.legendre.leggauss(12)
        def integral(src, dst):
            acc = np.zeros(len(src))
            axis = u[dst]
            for point, weight in zip(grid, weights):
                r = p[src] - p[dst] + (point+1)/2 * delta[src]
                z = np.einsum("ij,ij->i", r, axis)
                d = np.maximum(np.linalg.norm(r - z[:, None] * axis, axis=1), d0[~parallel])
                acc += weight * (np.arcsinh(z/d) + np.arcsinh((lengths[dst]-z)/d))
            return acc * lengths[src] / 2

        value[~parallel] = dot[~parallel] * 0.5 * (integral(a, b) + integral(b, a))
    result = np.zeros((len(p), len(p)))
    result[i, j] = result[j, i] = value * (MU0 / (4*math.pi))
    return result


def _proximity(p, q, radii, widths, thickness):
    """Dissipation from the external field at each conductor's midspan.

    Biot-Savart transfer to an effective two-face area. H^T H keeps the
    proximity term positive semidefinite even for opposing branch currents.
    """
    length = np.linalg.norm(q-p, axis=1)
    u = (q-p)/length[:, None]
    offset = (p+q)[:, None, :] / 2 - p[None, :, :]
    z = np.einsum("ijk,jk->ij", offset, u)
    radial = np.cross(u[None, :, :], offset)
    d = np.maximum(np.linalg.norm(radial, axis=-1), radii[:, None] + radii[None, :])
    field = (z/np.hypot(d, z) + (length-z)/np.hypot(d, length-z)) / (4*math.pi*d**2)
    np.fill_diagonal(field, 0)
    h = radial * (field * np.sqrt(2*widths*length)[:, None])[:, :, None]
    groups = []
    for thick in np.unique(thickness):
        transfer = h[thickness == thick].transpose(0, 2, 1).reshape(-1, len(p))
        groups.append((float(thick), transfer.T @ transfer, transfer))
    return groups


def _branch_projection(incidence, injection):
    """Lift port injections to branch currents and span all remaining closed cycles."""
    if len(incidence) == 0 or incidence.shape[1] < len(incidence):
        raise ValueError("Disconnected PDN circuit")
    ortho, triangle = qr(incidence.T, check_finite=False)
    n = len(incidence)
    if np.min(np.abs(np.diag(triangle))) < 1e-10:
        raise ValueError("Rank-deficient PDN circuit")
    lift = ortho[:, :n] @ solve_triangular(triangle[:n].T, injection, lower=True)
    return np.column_stack((ortho[:, n:], lift))


def coupled_response(incidence, injection, series, conductors, planes, esr_curves, options,
                     *, voltage_sources=(), port_rails=(), nominal=(), limits=()):
    """Factor once in cycle space and solve closed-loop AC currents at each frequency."""
    m = len(series)
    if m > 1200:
        raise ValueError("PDN exceeds dense mutual matrix budget (1200 branches)")
    r0, inductance, c = np.asarray(series).T
    if not np.isfinite(series).all() or min(r0.min(), inductance.min(), c.min()) < 0:
        raise ValueError("Invalid PDN material or circuit parameters")
    temperature = options.get("temperature_c", 25)
    rho = RHO_CU_20C * (1 + ALPHA_CU * (temperature - 20))
    if rho <= 0:
        raise ValueError("Temperature outside copper model domain")
    skin, proximity, mutual = (options.get(key, True) for key in ("skin", "proximity", "mutual"))
    tan_d = options.get("loss_tangent", 0.02)
    inv_c = np.divide(1.0, c, out=np.zeros_like(c), where=c > 0).astype(complex)
    inv_c[planes] /= (1 - 1j*tan_d)
    esrs = [(index, np.log(np.asarray(curve)[:, 0]), np.asarray(curve)[:, 1])
            for index, curve in esr_curves.items()]
    ids = np.array(list(conductors), dtype=int)
    f = _branch_projection(incidence, injection)
    dynamic = []
    projection = []
    inductive = f.T @ (inductance[:, None] * f)
    info = dict(skin=skin, proximity=proximity, mutual=mutual, temperature_c=temperature,
                loss_tangent=tan_d, branches=[], mutual_pairs=[], mutual_pair_count=0,
                peak_mutual_h=0.0, passive_scale=1.0, loop_count=m-len(incidence))
    if len(ids):
        geometry = list(conductors.values())
        p, q = (np.array([g[key] for g in geometry]) for key in ("start_m", "end_m"))
        if np.any(np.linalg.norm(q-p, axis=1) <= 0):
            raise ValueError("Degenerate PDN coupling branch")
        thickness, width, radius = (np.array([g[key] for g in geometry])
                                    for key in ("thickness_m", "width_m", "radius_m"))
        info["branches"] = [dict(g, r_dc_ohm=float(r0[k]), l_h=float(inductance[k]))
                            for g, k in zip(geometry, ids)]
        if mutual:
            matrix = _mutual(p, q, radius)
            # The diagonal uses separate self-inductance approximations. If the
            # combined matrix is not passive, contract only its mutual terms.
            root_l = np.sqrt(inductance[ids])
            minimum = float(eigvalsh(matrix / np.outer(root_l, root_l), subset_by_index=[0, 0])[0])
            if minimum < -1 + 1e-8:
                info["passive_scale"] = (1 - 1e-8) / -minimum
                matrix *= info["passive_scale"]
            inductive += f[ids].T @ matrix @ f[ids]
            u, v = np.nonzero(np.triu(matrix, k=1))
            info["mutual_pair_count"] = len(u)
            pairs = np.argsort(-np.abs(matrix[u, v]))[:16]
            info["mutual_pairs"] = [[int(u[k]), int(v[k]), float(matrix[u[k], v[k]])] for k in pairs]
            info["peak_mutual_h"] = float(np.abs(matrix).max())
        if proximity:
            for thick, gram, transfer in _proximity(p, q, radius, width, thickness):
                dynamic.append((thick, f[ids].T @ gram @ f[ids]))
                projection.append((ids[thickness == thick], transfer))
        if skin:
            # Equivalent slab, including the developed wall of a plated barrel.
            for t in np.unique(thickness):
                k = ids[thickness == t]
                dynamic.append((-float(t), f[k].T @ (r0[k, None] * f[k])))
                projection.append((k, None))
    resistance = f.T @ (r0[:, None]*f)
    capacitive = f.T @ (inv_c[:, None]*f)
    esrs = [(np.outer(f[k], f[k]), xp, yp) for k, xp, yp in esrs]
    n_ports = injection.shape[1]
    n_loop = m - len(incidence)

    if options.get("transient"):
        from physpcb.physics.pdn_transient import solve_steps
        # A real RL(C) companion network cannot use the complex AC loss tangent.
        # Use specified low-frequency ESR and explicitly report the omitted AC terms.
        resistive = resistance.copy()
        for term, _, yp in esrs:
            resistive += term * yp[0]
        static_c = np.divide(1.0, c, out=np.zeros_like(c), where=c > 0)
        info["transient"] = solve_steps(options["transient"], resistive, inductive,
                                        f.T @ (static_c[:, None]*f), f[list(voltage_sources)],
                                        np.asarray(port_rails, dtype=int), n_ports, nominal, limits)

    def response(hz, *, loss_port=None, excitation_a=None, port_matrix=False):
        omega = 2*math.pi*hz
        z = resistance + 1j*omega*inductive + capacitive/(1j*omega)
        delta = math.sqrt(2*rho/(MU0*omega))
        scales = []
        for t, term in dynamic:
            if t < 0:
                a = -(1+1j)*t/(2*delta)
                scale = max(0.0, float((a / np.tanh(a)).real - 1))
            else:
                # Suppress eddy losses for penetration much larger than wall thickness.
                scale = (rho/delta) / (1 + (2*delta/t)**3)
            z += scale * term
            scales.append(scale)
        for term, xp, yp in esrs:
            z += np.interp(math.log(hz), xp, yp)*term
        loops = solve(z[:n_loop, :n_loop], -z[:n_loop, n_loop:], assume_a="sym", check_finite=False)
        x = np.vstack((loops, np.eye(n_ports)))
        voltage = z @ x
        error = np.max(np.abs(voltage[:n_loop]), initial=0)
        ports = voltage[n_loop:]
        currents = f @ x
        if (not np.isfinite(voltage).all() or np.any(ports.diagonal().real <= 0)
                or error > 1e-7 * max(1.0, float(np.max(np.abs(ports))))
                or np.max(np.abs(incidence @ currents - injection)) > 1e-6):
            raise ValueError("AC balance or passivity check failed")
        if port_matrix:
            return ports
        if excitation_a is not None:
            port_current = np.asarray(excitation_a, dtype=complex)
            amplitudes = currents @ port_current
            i2 = np.abs(amplitudes)**2
            dielectric = i2 * (inv_c/(1j*omega)).real
            watts = i2*r0 + dielectric
            losses = dict(copper_dc_w=float(i2[ids] @ r0[ids]), skin_w=0.0, proximity_w=0.0,
                          dielectric_w=float(dielectric.sum()))
            for (k, transfer), scale in zip(projection, scales):
                if transfer is None:
                    added = scale * i2[k] * r0[k]
                    losses["skin_w"] += float(added.sum())
                else:
                    surface = (transfer @ amplitudes[ids]).reshape(-1, 3)
                    added = scale * np.sum(np.abs(surface)**2, axis=1)
                    losses["proximity_w"] += float(added.sum())
                watts[k] += added
            for k, curve in esr_curves.items():
                watts[k] += i2[k] * np.interp(math.log(hz), np.log(np.asarray(curve)[:, 0]),
                                               np.asarray(curve)[:, 1])
            drops = ports @ port_current
            delivered = float(np.vdot(port_current, drops).real)
            residual = abs(watts.sum()-delivered)/max(abs(delivered), 1e-15)
            if not residual < 1e-6 or not np.isfinite(watts).all() or np.any(watts < 0):
                raise ValueError("Operating AC spectrum power balance failed")
            return watts, dict(frequency_hz=float(hz), source_w=delivered,
                               port_rms_a=np.abs(port_current).tolist(), **losses,
                               impedance_mohm=(np.abs(ports.diagonal())*1000).tolist(),
                               impedance_phase_deg=np.angle(ports.diagonal(), deg=True).tolist(),
                               balance_relative=float(residual), port_rms_mv=(np.abs(drops)*1000).tolist())
        if loss_port is not None:
            # 1 A RMS test excitation on a single port. These are small-signal
            # equivalent losses, not the steady-state thermal power of the PCB.
            i2 = np.abs(currents[:, loss_port])**2
            excitation = x[:, loss_port]
            losses = dict(copper_dc_w=float(i2[ids] @ r0[ids]), skin_w=0.0, proximity_w=0.0,
                          dielectric_w=float(i2 @ (inv_c / (1j*omega)).real),
                          series_w=float(i2 @ r0 - i2[ids] @ r0[ids]))
            for (thick, term), scale in zip(dynamic, scales):
                name = "skin_w" if thick < 0 else "proximity_w"
                losses[name] += float(scale * np.vdot(excitation, term @ excitation).real)
            for k, curve in esr_curves.items():
                losses["series_w"] += float(i2[k] * np.interp(
                    math.log(hz), np.log(np.asarray(curve)[:, 0]), np.asarray(curve)[:, 1]))
            delivered = float(ports[loss_port, loss_port].real)
            residual = abs(sum(losses.values()) - delivered) / delivered
            if not residual < 1e-6 or min(losses.values()) < -1e-10:
                raise ValueError("PDN real-power balance failed")
            info["peak_power"] = dict(port_index=loss_port, frequency_hz=hz, rms_a=1.0,
                                      source_w=delivered, balance_relative=residual, **losses)
        return np.abs(ports.diagonal())*1e3
    return response, info
