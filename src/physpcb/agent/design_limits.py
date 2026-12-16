"""Evaluate optional engineering margins and board-change budgets."""
from __future__ import annotations

import math

from physpcb.agent.disturbance import measure


HEADROOM_FIELDS = ("drop_headroom_pct", "thermal_headroom_pct", "pdn_headroom_pct")
BUDGET_FIELDS = ("max_changed_copper_mm2", "max_via_changes")


def validate_design_limits(raw):
    if not isinstance(raw, dict) or raw.keys() - set(HEADROOM_FIELDS + BUDGET_FIELDS):
        raise ValueError("Unknown or invalid optimization.design_limits settings")
    for key, value in raw.items():
        if key == "max_via_changes":
            if type(value) is not int or value < 0:
                raise ValueError(f"{key} must be a nonnegative integer")
        elif (type(value) not in (int, float) or value < 0
              or (type(value) is float and not math.isfinite(value))
              or (key in HEADROOM_FIELDS and value >= 100)):
            raise ValueError(f"Invalid design limit {key}")


def measure_change_budgets(row, config, before, after):
    """Check geometry-only limits before spending a physical solve on a candidate."""
    requested = config.optimization.design_limits
    fields = set(requested) & set(BUDGET_FIELDS)
    if not fields:
        return None
    disturbance = measure(before, after)
    row["disturbance"] = disturbance
    metrics = (("max_changed_copper_mm2", "changed_copper_mm2", "mm²"),
               ("max_via_changes", "via_changes", "count"))
    checks = {
        key: _check(disturbance.get(metric), requested[key], unit)
        for key, metric, unit in metrics if key in fields
    }
    failed = [key for key, value in checks.items() if not value["passed"]]
    result = dict(passed=not failed, failed=failed, checks=checks)
    row["design_limits"] = result
    return result


def apply_design_limits(row, config, before, after):
    """Use worst verified corner values and an independent board comparison."""
    requested = config.optimization.design_limits
    if not requested:
        return None
    checks = {}
    corners = row.get("corners") or ()
    spec = config.power_spec
    for key, metric, verification, nominal_limit, unit in (
        ("drop_headroom_pct", "drop_mv", "verified", spec.max_drop_mv, "mV"),
        ("thermal_headroom_pct", "temp_c", "verified", spec.max_temp_rise_c, "°C"),
        ("pdn_headroom_pct", "pdn_ratio", "pdn_verified", 1., "ratio"),
    ):
        if key not in requested:
            continue
        valid = [(corner.get(metric), corner.get("name")) for corner in corners
                 if corner.get(verification) is True and _finite(corner.get(metric)) and corner[metric] >= 0]
        actual, worst = max(valid, key=lambda item: item[0]) if valid and len(valid) == len(corners) else (None, None)
        checks[key] = _check(actual, nominal_limit * (1.-requested[key]/100.), unit, worst_corner=worst,
                             nominal_limit=nominal_limit, headroom_pct=requested[key])
    budgets = measure_change_budgets(row, config, before, after)
    if budgets:
        checks.update(budgets["checks"])
    failed = [key for key, value in checks.items() if not value["passed"]]
    result = dict(passed=not failed, failed=failed, checks=checks)
    row["design_limits"] = result
    return result


def _finite(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _check(actual, limit, unit, **detail):
    verified = _finite(actual) and actual >= 0
    return dict(verified=verified, passed=bool(verified and actual <= limit),
                actual=actual if verified else None, limit=limit, unit=unit, **detail)
