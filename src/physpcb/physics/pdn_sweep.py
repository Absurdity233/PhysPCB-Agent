"""Adaptive shared frequency grid for multiport and lumped PDN sweeps."""
from __future__ import annotations

import numpy as np

_LIMITS = dict(peak_relative=1e-4, peak_frequency_relative=1e-4, peak_spacing_relative=1e-4,
               max_spacing_relative=0.006, midpoint_relative=0.001)


def adaptive_sweep(networks, seed_hz, max_levels=16, max_points=15000):
    """Share frequencies across ports and revisions. Only solve newly inserted nodes."""
    if type(max_levels) is not int or max_levels < 1 or type(max_points) is not int or max_points < len(seed_hz):
        raise ValueError("Invalid adaptive PDN grid budget")
    hz = seed_hz
    curves = [np.array([solve(f) for f in hz]) for solve, _ in networks]
    for _, details in networks:
        details["convergence"] = dict(limits=_LIMITS.copy(), levels=[], converged=False)
    split = np.ones(len(hz)-1, dtype=bool)
    for _ in range(max_levels):
        # Midpoints are uniform in log(f). Refine the entire band first so
        # the local peak search also samples between seed frequencies.
        ids = np.flatnonzero(split)
        if len(hz) + len(ids) > max_points:
            raise ValueError("PDN adaptive sweep exceeded frequency point budget")
        new_hz = np.sqrt(hz[ids] * hz[ids+1])
        order = np.argsort(np.r_[hz, new_hz])
        grid = np.r_[hz, new_hz][order]
        mid = np.searchsorted(grid, new_hz)
        gap = np.diff(grid) / grid[:-1]
        split = gap > _LIMITS["max_spacing_relative"]
        next_curves = []
        converged = True
        for (solve, details), previous in zip(networks, curves):
            values = np.array([solve(f) for f in new_hz])
            current = np.vstack((previous, values))[order]
            next_curves.append(current)
            error = np.abs(0.5 * (previous[ids] + previous[ids+1]) - values) / values
            refine = mid[np.max(error, axis=1) > _LIMITS["midpoint_relative"]]
            split[refine-1] = split[refine] = True
            # Bracket every local peak, including peaks on the band edges.
            slope = np.diff(current, axis=0)
            peaks = np.zeros(len(grid), dtype=bool)
            peaks[1:-1] = np.any((slope[:-1] >= 0) & (slope[1:] <= 0) &
                                  ((slope[:-1] > 0) | (slope[1:] < 0)), axis=1)
            peaks[np.argmax(current, axis=0)] = True
            peaks[0], peaks[-1] = np.any(slope[0] < 0), np.any(slope[-1] > 0)
            near = peaks[:-1] | peaks[1:]
            split |= near
            before, after = previous.max(axis=0), current.max(axis=0)
            freq0, freq1 = hz[np.argmax(previous, axis=0)], grid[np.argmax(current, axis=0)]
            metric = dict(
                peak_relative=float(np.max(np.abs(before-after) / after)),
                peak_frequency_relative=float(np.max(np.abs(freq0-freq1) / freq1)),
                peak_spacing_relative=float(np.max(gap[near], initial=0)),
                max_spacing_relative=float(gap.max()), midpoint_relative=float(error.max()),
            )
            ready = all(metric[k] <= tol for k, tol in _LIMITS.items())
            converged &= ready
            details["convergence"]["levels"].append(dict(
                points=len(grid), peak_mohm=float(after.max()), peak_freq_hz=float(freq1[after.argmax()]),
                **metric,
            ))
        curves, hz = next_curves, grid
        if converged:
            for (_, details), z in zip(networks, curves):
                f, idx = np.unravel_index(np.argmax(z), z.shape)
                details["convergence"]["converged"] = True
                details.update(peak_port_index=int(idx),
                               peak_freq_hz=float(hz[f]), peak_mohm=float(z[f, idx]),
                               port_peaks_mohm=z.max(axis=0).tolist(),
                               port_peak_frequencies_hz=hz[np.argmax(z, axis=0)].tolist())
            return hz, curves
    raise ValueError("PDN peak magnitude, frequency or mesh failed to converge within refinement budget")
