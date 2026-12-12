"""Per-element limits, independent of the net-wide extrema."""
from __future__ import annotations

import math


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
    # A configured LINE that disappeared or became part of a sheet cannot be certified.
    for eid in sorted(set(spec.element_limits) - {"TRACK", "VIA"} - seen):
        result.append(dict(element_id=eid, kind="UNRESOLVED", layer_id=None,
                           field="missing", value=None, limit=None))
    return result


def element_regressions(before, after):
    def key(item):
        return tuple(item[k] for k in ("element_id", "kind", "layer_id", "field"))

    old = {key(item): item for item in before}
    return [item for item in after if key(item) not in old or item["value"] is None or
            item["value"] > old[key(item)]["value"] * (1 + 1e-6) + 1e-8]
