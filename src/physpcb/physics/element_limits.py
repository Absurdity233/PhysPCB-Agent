"""Per-element limits, independent of the net-wide extrema."""
from __future__ import annotations

import math


def _pulse_overloads(spec, transient):
    rules = spec.element_limits
    if not transient:
        for key, rule in rules.items():
            if any(k.startswith("max_pulse_") or k == "max_i2t_a2s" for k in rule):
                yield dict(element_id=key, kind="TRANSIENT", layer_id=None, field="missing_waveform",
                           value=None, limit=None)
        return
    for b in transient["branches"]:
        eid, kind = b["element_id"], b["kind"]
        limits = {**rules.get(kind, {}), **rules.get(eid, {})}
        checks = {"peak_temp_rise_c": min(limits.get("max_temp_rise_c", spec.max_temp_rise_c),
                                           spec.max_temp_rise_c)}
        for metric in ("current_a", "current_density_a_mm2"):
            if "max_" + metric in limits:
                continuous = limits["max_" + metric]
                checks["rms_" + metric] = continuous
                checks["peak_" + metric] = limits.get("max_pulse_" + metric, continuous)
        if "max_pulse_duration_s" in limits:
            checks["longest_overload_s"] = limits["max_pulse_duration_s"]
        if "max_i2t_a2s" in limits:
            checks["i2t_a2s"] = limits["max_i2t_a2s"]
        for field, limit in checks.items():
            if b[field] > limit * (1 + 1e-10):
                yield dict(element_id=eid, kind=kind, layer_id=b["layer_id"], field=field, value=b[field],
                           limit=limit)


def check_elements(report, spec):
    """Keep the worst excursion per original LINE or plated segment for each limit."""
    if not report.connectivity_verified:
        return []
    violations = {}
    seen = set()
    for element in report.diagnostics.get("elements", []):
        eid, kind, layer = (element[k] for k in ("element_id", "kind", "layer_id"))
        seen.add(eid)
        limits = {**spec.element_limits.get(kind, {}), **spec.element_limits.get(eid, {})}
        # IPC is an ampacity screen. Its inferred temperature is not the solved temperature.
        rise = min(limits.get("max_temp_rise_c", spec.max_temp_rise_c), spec.max_temp_rise_c)
        thresholds = {"temp_rise_c": rise, "ipc_temp_rise_c": rise}
        for field in ("current_a", "current_density_a_mm2"):
            if "max_" + field in limits:
                thresholds[field] = limits["max_" + field]
        for field, limit in thresholds.items():
            value = element.get(field)
            if value is None or not math.isfinite(value):
                raise ValueError(f"Invalid {field} on {eid}")
            if value <= limit:
                continue
            key = eid, kind, layer, field
            if key not in violations or violations[key]["value"] < value:
                violations[key] = dict(element_id=eid, kind=kind, layer_id=layer, field=field,
                                       value=value, limit=limit)
    result = list(violations.values())
    d = report.diagnostics
    dynamic = d.get("transient", {})
    states = [dynamic]
    if "periodic" in dynamic:
        states.append(dynamic["periodic"])
    pulses = {}
    for state in states:
        for item in _pulse_overloads(spec, state):
            key = item["element_id"], item["kind"], item["layer_id"], item["field"]
            if key not in pulses or item["value"] > pulses[key]["value"]:
                pulses[key] = item
    result.extend(pulses.values())
    waveform = spec.thermal_model.get("waveform", {})
    for field, metric in (("max_cycle_swing_c", "max_cycle_swing_c"), ("max_restart_rise_c", "peak_growth_c")):
        if dynamic and field in waveform and dynamic["restart_risk"][metric] > waveform[field]:
            result.append(dict(element_id=spec.net_name, kind="THERMAL_CYCLE", layer_id=None,
                               field=field, value=dynamic["restart_risk"][metric], limit=waveform[field]))
    for dev in d.get("thermal_3d", {}).get("devices", []):
        ref, limit = dev["designator"], dev.get("max_junction_c")
        peak = max([dev["junction_c"]] + [s.get("peak_junctions_c", {}).get(ref, dev["junction_c"]) for s in states])
        if limit is not None and peak > limit:
            result.append(dict(element_id=ref, kind="DEVICE", layer_id=None, field="junction_c",
                               value=peak, limit=limit))
    for field, limit in (("peak_rise_c", spec.max_temp_rise_c), ("max_drop_mv", spec.max_drop_mv)):
        if dynamic and max(s[field] for s in states) > limit:
            result.append(dict(element_id=spec.net_name, kind="TRANSIENT", layer_id=None,
                               field=field, value=max(s[field] for s in states), limit=limit))
    limit = spec.thermal_model.get("max_crowding_a_mm2")
    if limit is not None:
        crowd = d.get("crowding", {})
        peak = crowd.get("peak_a_mm2") if crowd.get("verified") else None
        if peak is None or peak > limit:
            result.append(dict(element_id=spec.net_name, kind="SHEET", layer_id=None,
                               field="local_density_a_mm2", value=peak, limit=limit))
    # A configured LINE that disappeared or became part of a sheet cannot be certified.
    for eid in sorted(set(spec.element_limits) - {"TRACK", "VIA"} - seen):
        result.append(dict(element_id=eid, kind="UNRESOLVED", layer_id=None,
                           field="missing", value=None, limit=None))
    return result


def element_regressions(before, after):
    def key(item):
        return tuple(item[k] for k in ("element_id", "kind", "layer_id", "field"))

    old = {key(item): item for item in before}
    return [item for item in after if key(item) not in old or item["value"] is None or old[key(item)]["value"] is None or
            item["value"] > old[key(item)]["value"] * (1 + 1e-6) + 1e-8]
