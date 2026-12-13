"""Load-step and supply-ramp checks on the extracted multiport RL(C) circuit."""
from __future__ import annotations

import numpy as np
from scipy.linalg import lu_factor, lu_solve


def solve_steps(waveform, resistance, inductive, inverse_c, sources, rail_idx, n_ports, nominal, limits):
    """Trapezoidal companion model, initially open-circuit at initial_source_v."""
    loops = len(resistance) - n_ports
    initial = np.asarray(waveform.get("initial_source_v", nominal), dtype=float)
    limit = np.full(n_ports, waveform["max_drop_mv"]) if "max_drop_mv" in waveform else np.asarray(limits)[rail_idx]
    phases = []
    vin, amps = initial, np.zeros(n_ports)
    for segment in waveform["segments"]:
        final = np.asarray(segment["currents_a"])
        if final.shape != (n_ports,):
            raise ValueError("PDN load step must specify a current for each load port")
        new_vin = np.asarray(segment.get("source_v", vin))
        duration = segment["duration_s"]
        rise = segment.get("rise_s", duration)
        phases.append((rise, vin, new_vin, amps, final))
        if rise < duration:
            phases.append((duration-rise, new_vin, new_vin, final, final))
        amps, vin = final, new_vin
    previous = None
    history = []
    for count in (16, 32, 64, 128, 256, 512, 1024, 2048, 4096):
        if count * len(phases) > 32768:
            break
        now = 0.
        state = np.zeros(len(resistance))
        charged = np.zeros_like(state)
        magnetic = np.zeros_like(state)
        peak = np.zeros(n_ports)
        peak_t = np.zeros(n_ports)
        overshoot = np.zeros(n_ports)
        minimum = np.full(n_ports, np.inf)
        rows = []
        for duration, v0, v1, i0, i1 in phases:
            dt = duration/count
            for k in range(1, count+1):
                # Restart with one backward Euler step at each slope change.
                # The previous algebraic inductor voltage can jump there.
                if k in (1,2):
                    theta = 1.0 if k == 1 else 0.5
                    cap = inverse_c * (theta*dt)
                    ind = inductive / (theta*dt)
                    system = resistance + cap + ind
                    factor = lu_factor(system[:loops, :loops], check_finite=False) if loops else None
                carry = 0 if k == 1 else 1
                vin = v0 + (v1-v0)*(k/count)
                load = i0 + (i1-i0)*(k/count)
                constraint = sources.T @ (vin-initial)
                base = charged + (carry*cap-ind) @ state - carry*magnetic + constraint
                updated = np.empty_like(state)
                updated[loops:] = -load
                if loops:
                    rhs = system[:loops, loops:] @ load - base[:loops]
                    updated[:loops] = lu_solve(factor, rhs, check_finite=False)
                charged += cap @ (carry*state+updated)
                magnetic = ind @ (updated-state) - carry*magnetic
                state = updated
                response = resistance @ state + charged + magnetic + constraint
                if not np.isfinite(response).all() or np.max(abs(response[:loops]), initial=0) > 1e-7:
                    raise ValueError("Load-step loop balance failed")
                port_v = initial[rail_idx] + response[loops:]
                drop = (vin[rail_idx] - port_v) * 1000
                now += dt
                peak_t[drop > peak] = now
                peak = np.maximum(peak, drop)
                overshoot = np.maximum(overshoot, -drop)
                minimum = np.minimum(minimum, port_v)
            rows.append(dict(time_s=now, supply_v=vin.tolist(), port_v=port_v.tolist(), load_a=load.tolist()))
        history.append(dict(steps=count*len(phases), peak_drop_mv=peak.tolist(), final_port_v=port_v.tolist()))
        # End-point convergence alone can miss a fast transient between ramp breakpoints.
        values = np.r_[peak, overshoot, (port_v - vin[rail_idx])*1000]
        if previous is not None:
            error = float(np.max(np.abs(values-previous) / np.maximum(1.0, abs(values))))
            history[-1]["relative_change"] = error
            if error <= 0.005 and count >= 128:
                return dict(verified=True, converged=True, levels=history, segments=rows,
                            peak_drop_mv=float(peak.max()), peak_drop_by_port_mv=peak.tolist(),
                            peak_time_s=peak_t.tolist(), min_port_v=minimum.tolist(),
                            overshoot_mv=overshoot.tolist(), limits_mv=limit.tolist(),
                            meets_target=bool(np.all(peak <= limit)),
                            model="Trapezoidal RLC with mutuals, DC copper and low-frequency ESR, "
                                  "no skin, proximity or dielectric loss in the step response")
        previous = values
    raise ValueError("PDN load-step peak or final voltage did not converge")
