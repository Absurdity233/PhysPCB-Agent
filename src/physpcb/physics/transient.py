"""Step-refined electrothermal transient and periodic shooting on the physical board."""
from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
from scipy.sparse import diags
from scipy.sparse.linalg import factorized

from physpcb.physics.ir_drop import MIL_TO_MM, VIA_PLATING_M, OZ_TO_M


def _branches(runs, oz, rules):
    """Expand a reduced series run into original LINE IDs and individual barrel sections."""
    rows, indices = [], []
    for index, (run, parts) in enumerate(runs):
        if run["kind"] not in ("TRACK", "VIA"):
            continue
        for part, _ in parts:
            eid, kind = part["element_id"], part["kind"]
            width = part["width_mil"] * MIL_TO_MM
            wall = VIA_PLATING_M * 1000
            area = width * oz * OZ_TO_M * 1000 if kind == "TRACK" else math.pi * (width-wall)*wall
            if area <= 0:
                raise ValueError("Nonpositive transient branch section")
            limits = {**rules.get(kind, {}), **rules.get(eid, {})}
            rows.append(dict(element_id=eid, kind=kind, layer_id=part["layer_id"],
                             to_layer_id=part["to_layer_id"], start_xy=list(part["start_xy"]),
                             end_xy=list(part["end_xy"]), area_mm2=area, limits=limits))
            indices.append(index)
    return rows, np.asarray(indices, dtype=int)


class _CurrentHistory:
    """Time integrals over accepted implicit steps, not over irregular report samples."""

    def __init__(self, branches, indices):
        self.branches, self.indices = branches, indices
        self.peak = np.zeros(len(branches))
        self.peak_time = np.zeros_like(self.peak)
        self.i2t = np.zeros_like(self.peak)
        self.rise = np.zeros_like(self.peak)
        self.continuous = np.array([
            min(row["limits"].get("max_current_a", math.inf),
                row["limits"].get("max_current_density_a_mm2", math.inf) * row["area_mm2"])
            for row in branches])
        self.streak = np.zeros_like(self.peak)
        self.prefix = np.zeros_like(self.peak)
        self.initial = np.ones(len(branches), dtype=bool)
        self.longest = np.zeros_like(self.peak)

    def add(self, field, currents, temp, time, dt):
        i = np.abs(currents[self.indices])
        self.peak_time[i > self.peak] = time
        self.peak = np.maximum(self.peak, i)
        # Trace temperature is its length-weighted sampled temperature.
        if len(i):
            self.rise = np.maximum(self.rise, (field.mapping @ temp)[self.indices])
        if not dt:
            self.previous = i
            return
        self.i2t += dt * i**2
        over = np.maximum(i, self.previous) > self.continuous * (1 + 1e-10)
        self.streak = np.where(over, self.streak + dt, 0)
        self.longest = np.maximum(self.longest, self.streak)
        self.initial &= over
        self.prefix[self.initial] += dt
        self.previous = i

    def result(self, elapsed, periodic):
        if periodic:
            # Join a pulse split by the period boundary.
            self.longest = np.maximum(self.longest, np.minimum(elapsed, self.prefix + self.streak))
        rows = []
        for i, row in enumerate(self.branches):
            peak = float(self.peak[i])
            rms = math.sqrt(self.i2t[i] / elapsed)
            rows.append(dict(**row, peak_current_a=peak, peak_time_s=float(self.peak_time[i]),
                             rms_current_a=rms, i2t_a2s=float(self.i2t[i]),
                             peak_current_density_a_mm2=peak / row["area_mm2"],
                             rms_current_density_a_mm2=rms / row["area_mm2"],
                             longest_overload_s=float(self.longest[i]), peak_temp_rise_c=float(self.rise[i])))
        return rows


class _CycleSolver:
    def __init__(self, field, budget, runs, oz, limits):
        self.field, self.budget = field, budget
        self.board = field.board
        self.wave = self.board.cfg["waveform"]
        self.segments = self.wave["segments"]
        self.period = sum(s["duration_s"] for s in self.segments)
        self.n = self.board.n * len(self.board.layers)
        self.branch_map = _branches(runs, oz, limits)
        self.devices = {d["designator"]: i for i, d, _ in self.board.devices}
        self.work = 0
        self.solve = lru_cache(maxsize=6)(self._factor)

    def _factor(self, dt):
        storage = self.board.capacity / dt
        return storage, factorized((self.board.K + diags(storage)).tocsc())

    def simulate(self, start, splits, periodic=False):
        import physpcb.field_capture as capture
        if not self.field.operating or not self.field.operating.index:
            capture.reset(self.field, periodic)
        cycles = 1 if periodic else self.wave.get("cycles", 1)
        steps = cycles * sum(s.get("steps", 1)*m for s, m in zip(self.segments, splits))
        self.work += steps
        if self.work > self.wave.get("max_steps", 20000):
            raise ValueError("Transient time-step budget exhausted before convergence")
        temp = start.copy()
        peak = temp.copy()
        t_peak = np.zeros_like(peak)
        elapsed = 0.0
        worst_drop = 0.0
        trace, cycle_stats = [], []
        history = _CurrentHistory(*self.branch_map)
        max_error = 0.0
        segment_peaks = []
        for cycle in range(cycles):
            trough, high = temp.copy(), temp.copy()
            for segment, subdivisions in zip(self.segments, splits):
                scale = segment["current_scale"]
                spectrum = segment.get("spectrum_scale", scale)
                heat = segment.get("power_scale", 1)
                slots = segment.get("steps", 1)
                interval = segment["duration_s"] / slots
                dt = interval / subdivisions
                storage, solve = self.solve(dt)
                # Include the electrical jump at a switch, before any heating.
                v, _, currents, _, _ = self.field._electrical(temp, scale)
                if elapsed == 0:
                    capture.step(self.field, elapsed, temp, currents)
                history.add(self.field, currents, temp, elapsed, 0)
                worst_drop = max(worst_drop, -float(v.min()) * 1000)
                local_peak = temp.copy()
                for _ in range(slots):
                    joule = loss = err = rise = drop = 0.0
                    ac = ground = outside = 0.0
                    iterations = 0
                    for _ in range(subdivisions):
                        v, temp, _, currents, p, _, it, _, residual, rejected = self.field._iterate(
                            temp, solve, storage, scale, heat, self.budget, spectrum)
                        if self.field.operating:
                            operating = self.field.operating
                            ac += operating.powers["ac_w"]
                            ground += operating.powers["ground_w"]
                            outside += operating.outside_w
                        elapsed += dt
                        history.add(self.field, currents, temp, elapsed, dt)
                        t_peak[temp > peak] = elapsed
                        peak = np.maximum(peak, temp)
                        local_peak = np.maximum(local_peak, temp)
                        trough = np.minimum(trough, temp)
                        high = np.maximum(high, temp)
                        rise = max(rise, float(temp[:self.n].max()))
                        drop = max(drop, -float(v.min())*1000)
                        err = max(err, residual)
                        joule += float(p.sum())
                        loss += rejected
                        iterations += it
                    worst_drop = max(worst_drop, drop)
                    max_error = max(max_error, err)
                    capture.step(self.field, elapsed, temp, currents)
                    # Keep configured reporting times. Interval-average powers
                    # integrate exactly to the energy of the accepted substeps.
                    trace.append(dict(time_s=elapsed, cycle=cycle+1, current_scale=scale, power_scale=heat,
                                      drop_mv=drop, peak_rise_c=rise, iterations=iterations,
                                      joule_w=joule/subdivisions,
                                      applied_w=float(heat*self.field.extra.sum())+outside/subdivisions,
                                      heat_rejected_w=loss/subdivisions, energy_relative=err,
                                      stored_j=float(self.board.capacity @ temp), substeps=subdivisions,
                                      junctions_c={k: self.board.ambient + float(temp[i])
                                                   for k, i in self.devices.items()}))
                    if self.field.operating:
                        state = operating.latest[1]
                        trace[-1].update(ac_w=ac/subdivisions, ground_w=ground/subdivisions,
                                         spectrum_scale=spectrum, impedance_change=operating.history[-1]["impedance_change"],
                                         power_change=operating.history[-1]["power_change"],
                                         impedance_mohm=[r["impedance_mohm"] for r in state["spectrum"]],
                                         effective_f=state["decaps_f"],
                                         esr_temperature_ratio={ref: cap["esr_temperature_ratio"]
                                                                for ref, cap in state["capacitor_models"].items()})
                segment_peaks.append([float(local_peak[:self.n].max()),
                                      *(float(local_peak[i]) for i in self.devices.values())])
            cycle_stats.append(dict(cycle=cycle+1, max_swing_c=float((high-trough).max()),
                                    max_peak_rise_c=float(high.max()),
                                    junction_swing_c={k: float(high[i]-trough[i]) for k,i in self.devices.items()},
                                    junction_peaks_c={k: float(high[i])+self.board.ambient
                                                      for k,i in self.devices.items()}))
        board_peak = int(np.argmax(peak[:self.n]))
        result = dict(duration_s=elapsed, steps=trace, peak_rise_c=float(peak[board_peak]),
                      peak_time_s=float(t_peak[board_peak]), max_drop_mv=worst_drop,
                      peak_junctions_c={k: float(peak[i])+self.board.ambient for k,i in self.devices.items()},
                      peak_junction_times_s={k: float(t_peak[i]) for k,i in self.devices.items()},
                      branches=history.result(elapsed, periodic), max_energy_relative=max_error,
                      max_swing_c=max(row["max_swing_c"] for row in cycle_stats),
                      cycles=cycle_stats, internal_steps=steps)
        return result, temp, np.asarray(segment_peaks)

    def periodic(self, splits, seed):
        """Find a fixed point of the complete cycle map, including the slow bulk mode."""
        tol = self.wave.get("cycle_tol_c", 0.01)
        for index in range(1, self.wave.get("max_cycles", 40)+1):
            result, end, peaks = self.simulate(seed, splits, periodic=True)
            drift = end - seed
            # Cycle-integrated storage divided by the period is the net heat
            # imbalance. Solve its steady temperature correction to accelerate
            # slow modes and avoid accepting nearly static, still-cold boards.
            correction = self.board.solve(self.board.capacity * drift / self.period)
            delta = float(np.max(np.abs(drift)))
            correction_c = float(np.max(np.abs(correction)))
            if max(delta, correction_c) <= tol:
                result.update(iterations=index, closure_c=delta, closure_correction_c=correction_c,
                              converged=True, initial_stored_j=float(self.board.capacity @ seed),
                              layer_end_rise_c=end[:self.n].reshape(-1, self.board.n).tolist())
                return result, end, peaks
            seed = np.maximum(0, end + correction)
        raise ValueError("Periodic temperature field did not converge")


def _delta(previous, current):
    peak = abs(current["peak_rise_c"] - previous["peak_rise_c"])
    timing = abs(current["peak_time_s"] - previous["peak_time_s"])
    for name, temp in current["peak_junctions_c"].items():
        peak = max(peak, abs(temp-previous["peak_junctions_c"][name]))
        timing = max(timing, abs(current["peak_junction_times_s"][name] -
                                 previous["peak_junction_times_s"][name]))
    return peak, timing


def adaptive_transient(field, budget, runs, oz, limits):
    solver = _CycleSolver(field, budget, runs, oz, limits)
    wave = solver.wave
    zero = np.zeros_like(field.extra)
    splits = [1] * len(solver.segments)
    tolerance = wave.get("temperature_tol_c", 0.1)
    time_tol = wave.get("peak_time_tol_s", solver.period * 0.005)
    records = []
    previous = None
    seed = field.temp
    for level in range(wave.get("max_refinements", 9)+1):
        trace, end, peaks = solver.simulate(zero, splits)
        row = dict(subdivisions=splits, peak_rise_c=trace["peak_rise_c"], peak_time_s=trace["peak_time_s"],
                   peak_junctions_c=trace["peak_junctions_c"], peak_junction_times_s=trace["peak_junction_times_s"])
        records.append(row)
        if wave.get("periodic"):
            periodic, seed, extra = solver.periodic(splits, seed)
            trace["periodic"] = periodic
            end = np.r_[end, seed]
            peaks = np.vstack((peaks, extra))
        if previous is not None:
            peak_c, timing = _delta(previous, trace)
            if "periodic" in trace:
                periodic_peak, periodic_time = _delta(previous["periodic"], trace["periodic"])
                peak_c = max(peak_c, periodic_peak)
                timing = max(timing, periodic_time)
            per_segment = abs(peaks - previous_peaks).reshape(-1, len(splits), peaks.shape[1]).max(axis=(0, 2))
            field_delta = float(np.max(abs(previous_end-end)))
            row.update(peak_delta_c=peak_c, peak_time_delta_s=timing, end_field_delta_c=field_delta,
                       segment_delta_c=per_segment.tolist())
            if max(peak_c, field_delta, per_segment.max()) <= tolerance and timing <= time_tol:
                break
        previous, previous_end, previous_peaks = trace, end, peaks
        # Refine all intervals first. Give steep pulses an extra local bisection
        # after comparing adjacent levels. Switch boundaries stay fixed.
        splits = [m * (4 if level and per_segment[i] > 3*tolerance else 2)
                  for i,m in enumerate(splits)]
    else:
        raise ValueError("Transient peak temperature or peak time did not converge")
    first = trace["cycles"][0]
    all_cycles = trace["cycles"] + trace.get("periodic", {}).get("cycles", [])
    rise = max(row["max_peak_rise_c"] for row in all_cycles) - first["max_peak_rise_c"]
    by_device = {name: max(row["junction_peaks_c"][name] for row in all_cycles) - first["junction_peaks_c"][name]
                 for name in solver.devices}
    trace.update(verified=True, method="adaptive_backward_euler", start_c=solver.board.ambient,
                 time_convergence=dict(converged=True, levels=records, evaluated_steps=solver.work,
                                       temperature_tol_c=tolerance, peak_time_tol_s=time_tol),
                 restart_risk=dict(peak_growth_c=max([rise, *by_device.values()]), junction_growth_c=by_device,
                                   max_cycle_swing_c=max(c["max_swing_c"] for c in all_cycles),
                                   scope="periodic" if "periodic" in trace else "simulated_cycles"))
    return trace
