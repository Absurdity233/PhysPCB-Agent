"""Operating-point iteration between PDN losses, independent DC rails and a shared board."""
from dataclasses import replace
import numpy as np

from physpcb.physics.pdn_materials import rail_specs
from physpcb.physics.element_limits import check_elements


def at_temperature(board, spec, state):
    field = state.get("thermal_3d", {})
    options = dict(spec.pdn_model)
    devices = field.get("device_temperatures_c", {})
    conductor = field.get("conductor_temperatures_c", {})
    if not devices and not conductor:
        return spec
    options["conductor_temperatures_c"] = {**options.get("conductor_temperatures_c", {}), **conductor}
    if conductor:
        options["temperature_c"] = sum(conductor.values()) / len(conductor)
    rails = {s.net_name for s in rail_specs(spec)}
    parts = {ref.upper(): dict(model) for ref, model in options.get("capacitors", {}).items()}
    for c in board.components.values():
        ref = c.designator.upper()
        if (ref.startswith("C") and len(c.pads) == 2 and c.designator in devices
                and any(p.net_name in rails for p in c.pads)):
            from physpcb.physics.loop_return import _is_gnd_net
            if any(_is_gnd_net(p.net_name) for p in c.pads):
                parts.setdefault(ref, {})["temperature_c"] = devices[c.designator]
    options["capacitors"] = parts
    return replace(spec, pdn_model=options)


class OperatingPoint:
    """One board and excitation. Keep all geometry caches local to this solve."""

    def __init__(self, project, spec, rails):
        from physpcb.copper import CopperModel
        from physpcb.physics.normalization import normalize_tracks
        self.project = normalize_tracks(project)
        self.model = CopperModel(self.project)
        self.memo = {}
        self.spec = spec
        self.rails = rails
        self.templates = {}
        self.history = []
        self.cold = None
        self.focus = []
        self.preparing = False
        self.index = 0

    def bind(self, field, locations, branches, meshes, extra):
        from physpcb.physics.thermal_3d import CoupledField
        self.local = (field, locations, branches, meshes, extra)
        if self.preparing:
            return
        field.operating = self
        self.others = {}
        for index, (other, *geometry) in self.templates.items():
            if index == self.index:
                continue
            mapped = CoupledField(field.board, *geometry[:-1], other.a, other.b, geometry[-1])
            mapped.r20, mapped.injected, mapped.keep = other.r20, other.injected, other.keep
            # Boundary and package loads belong to the shared board only once.
            field.extra += mapped.extra - field.board.heat
            self.others[index] = mapped

    def reset(self):
        self.history = []
        self.previous = None

    def network(self, field, temp, scale):
        from physpcb.physics.pdn_revision import _assemble
        state = dict(thermal_3d=field.board.temperatures(temp))
        updated = at_temperature(self.project, self.spec, state)
        pdn = dict(updated.pdn_model)
        # PDN startup is a separate electrical verification. Running it inside
        # each heat substep would count incompatible time axes as one waveform.
        pdn.pop("transient", None)
        if scale != 1:
            pdn["spectrum"] = [dict(t, rms_a=t["rms_a"] * scale) for t in pdn.get("spectrum", [])]
        return _assemble(self.project, replace(updated, pdn_model=pdn), model=self.model, memo=self.memo)

    def add(self, field, source, temp, current, spectrum, dc):
        self.latest = self.network(field, temp, spectrum)
        _, info = self.latest
        if self.cold is None:
            self.cold = info
            self.focus = [*info["ac_heat"], *info["ground_heat"]]
        dc_w = [0.0] * len(self.rails)
        dc_w[self.index] = float(dc.sum())
        spatial = [dc]
        for idx, other in self.others.items():
            _, _, _, power, _ = other._electrical(temp, current)
            spatial.append(power)
            dc_w[idx] = float(power.sum())
            source += other.mapping.T @ power
        for rows, scale in ((info["ac_heat"], 1.), (info["ground_heat"], current**2)):
            deposited = np.zeros_like(source)
            field.board.deposit(deposited, rows, scale)
            prescribed = sum(row["power_w"] for row in rows) * scale
            if abs(deposited.sum() - prescribed) > 1e-8 * max(prescribed, 1e-12):
                raise ValueError("AC or return power lost during thermal projection")
            source += deposited
            spatial.append(deposited)
        ac_w, ground_w = (float(s.sum()) for s in spatial[-2:])
        self.outside_w = sum(dc_w) - dc_w[self.index] + ac_w + ground_w
        expected = float(source.sum())
        if not np.isfinite(expected):
            raise ValueError("Non-finite operating losses")
        self.powers = dict(ac_w=ac_w, ground_w=ground_w, dc_w=dc_w)
        # Compare complex input impedances even during a zero-RMS cooling
        # segment. The unit-current transfer function contributes no heat.
        impedance = np.array([z*np.exp(1j*np.radians(angle)) for tone in info["spectrum"]
                              for z, angle in zip(tone["impedance_mohm"], tone["impedance_phase_deg"])])
        self.current = spatial, impedance

    def record(self, it, delta, update):
        power_change = impedance_change = None
        if self.previous is not None:
            past, z0 = self.previous
            now, z = self.current
            power_change = max(float(np.abs(a-b).sum()/max(a.sum(), b.sum(), 1e-10))
                               if a.shape == b.shape else 1.0 for a,b in zip(now, past))
            impedance_change = float(np.max(np.abs(z-z0)/np.maximum(np.abs(z), 1e-9), initial=0.))
        self.previous = self.current
        self.history.append(dict(iteration=it, max_delta_c=delta, power_change=power_change,
                                 impedance_change=impedance_change, peak_rise_c=float(update.max()), **self.powers))
        return power_change is not None and power_change <= 1e-3 and impedance_change <= 1e-4

    def accept(self, field, diagnostics):
        from physpcb.physics.pdn_revision import _adaptive
        self.templates[self.index] = self.local
        if self.preparing or self.index:
            return
        # Independent temperature update after the last heat step. Compare
        # complete adaptive sweeps on the same grid, not just the working tones.
        final = self.network(field, field.temp, 1.)
        hz, (old, new) = _adaptive([self.latest, final], 16, 15000)
        before, after = self.latest[1], final[1]
        change = float(np.max(np.abs(old-new)/np.maximum(new, 1e-9)))
        peaks = np.array(after["port_peak_frequencies_hz"])
        shift = float(np.max(abs(peaks - before["port_peak_frequencies_hz"])/peaks))
        if not np.isfinite([change, shift]).all() or change > 1e-3 or shift > 1e-3:
            raise ValueError("Temperature-dependent PDN sweep failed joint convergence")
        diagnostics["feedback"] = dict(
            converged=True, frequency_converged=True, iterations=self.history, spectrum=after["spectrum"],
            frequency_points=len(hz), sweep_change=change, peak_frequency_change=shift,
            capacitor_models=after["capacitor_models"], cold_capacitor_models=self.cold["capacitor_models"],
            cold_spectrum=self.cold["spectrum"], peak_mohm=after["peak_mohm"], peak_freq_hz=after["peak_freq_hz"],
            ground_drop_mv=after["ground_drop_mv"], port_labels=after["port_labels"],
            convergence=after["convergence"], excitation="operating_spectrum" if after["spectrum"] else "dc_only",
            tolerance=dict(max_delta_c=0.01, power_change=1e-3, impedance_change=1e-4,
                           sweep_change=1e-3, peak_frequency_change=1e-3))


def solve_rails(board, spec, solve, copper, lock, *, solver_options=None):
    """Joint quasi-steady AC, nonlinear DC and transient thermal solve."""
    options = dict(solver_options or {})
    if not spec.pdn_model.get("spectrum") and not spec.pdn_model.get("rails"):
        if not spec.pdn_model:
            return solve(board, spec, lock=lock, copper=copper, **({"solver_options": options} if options else {}))
        if not spec.thermal_model and board.board_outline:
            spec = replace(spec, thermal_model={"ambient_c": 25.})
        return solve(board, spec, lock=lock, copper=copper, solver_options=dict(options, operating=None))
    from physpcb.physics.ir_drop import solve_ir_drop, IrDropReport
    from physpcb.models import PhysicsFinding
    try:
        rails = rail_specs(spec)
        operating = OperatingPoint(board, spec, rails)
        results = [None] * len(rails)
        # Prepare secondary electrical meshes before mapping every rail's
        # power onto one board. Replay each as primary for its own limits.
        for idx in [*range(1, len(rails)), 0, *range(1, len(rails))]:
            rail = rails[idx]
            operating.preparing = idx > 0 and 0 not in operating.templates
            operating.index = idx
            if rail.thermal_model and rail.thermal_model != spec.thermal_model:
                raise ValueError("All rails must share one thermal model and waveform")
            demand = replace(rail, thermal_model=spec.thermal_model,
                             copper_oz=rail.copper_oz or spec.copper_oz)
            # Never reuse a cached standalone rail for a coupled board.
            result = solve_ir_drop(board, demand, lock=lock, copper=copper,
                                   solver_options=dict(options, operating=operating))
            if not result.connectivity_verified:
                result.diagnostics.update(failed_rail=rail.net_name, verified=False,
                                          feedback=dict(converged=False, iterations=operating.history))
                return result
            results[idx] = result
        feedback = results[0].diagnostics["feedback"]
        summaries = []
        for item, rail in zip(results, rails):
            data = item.diagnostics
            back = feedback["ground_drop_mv"][rail.net_name]
            summaries.append(dict(net_name=rail.net_name, drop_mv=data["drop_mv"],
                                  return_mv=back, loop_bound_mv=data["drop_mv"]+back,
                                  temperature_rise_c=data["temperature_rise_c"],
                                  within_limits=(data["drop_mv"]+back <= rail.max_drop_mv and
                                                 data["temperature_rise_c"] <= rail.max_temp_rise_c),
                                  violations=check_elements(item,rail)))
        feedback["rails"] = summaries
        return results[0]
    except (ValueError, KeyError, TypeError, ArithmeticError, RuntimeError) as exc:
        finding = PhysicsFinding(finding_id=f"IR_{spec.net_name}_AC_HEAT_UNVERIFIED", engine="IR_DROP",
                                 severity="CRITICAL", code="AC_HEAT_UNVERIFIED", title=str(exc),
                                 net_name=spec.net_name, evidence=str(exc))
        return IrDropReport(spec.net_name, spec.copper_oz or board.copper_oz, spec.nominal_voltage_v,
                            sum(load["current_a"] for load in spec.loads), 0., 0., 0.,
                            findings=[finding], connectivity_verified=False,
                            diagnostics=dict(verified=False, code=finding.code, reason=str(exc),
                                             feedback=dict(converged=False, iterations=[])))
