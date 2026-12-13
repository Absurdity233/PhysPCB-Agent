"""Shared project configuration for CLI, MCP, and the local workbench."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from physpcb.models import ConstraintLock, PowerSpec
from physpcb.physics.corners import SearchOptions

CONFIG_FILENAME = "physpcb.json"
DEFAULT_STACKUP = "JLC04161H-7628"
_THRESHOLDS = {"min_clearance_mil", "min_edge_clearance_mil", "impedance_tolerance_pct", "pour_max_j_a_mm2"}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate configuration field: {key}")
        obj[key] = value
    return obj


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value.copy()


def _number(value: Any, label: str, *, minimum: float = 0.0, strict: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    if not math.isfinite(value) or value < minimum or (strict and value == minimum):
        raise ValueError(f"{label} must be finite and {'greater than' if strict else 'at least'} {minimum:g}")
    return float(value)


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value.strip()


def _pair(value: Any, label: str) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{label} must contain two coordinates in mil")
    return tuple(_number(coord, label, minimum=-math.inf) for coord in value)


def _layer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive layer ID")
    return value


def _return_pad(value: Any, label: str) -> dict[str, Any]:
    pad = _object(value, label)
    if pad.keys() - {"layer_id"} not in ({"pad_id"}, {"designator", "pin"}):
        raise ValueError(f"{label} requires a pad_id or designator and pin, with optional layer_id")
    for k in pad:
        pad[k] = _layer(pad[k], f"{label}.{k}") if k == "layer_id" else _text(pad[k], f"{label}.{k}")
    return pad


def _load_terms(value: Any, label: str, *, pour: bool = False) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    loads = []
    for index, item in enumerate(value, 1):
        key = f"{label}[{index}]"
        load = _object(item, key)
        if "return_pad" in load and not pour:
            load["return_pad"] = _return_pad(load["return_pad"], f"{key}.return_pad")
        allowed = {"current_a", "heat_w", "xy", "layer_id", "designator", "pin", "pad_id"}
        if not pour:
            allowed.add("return_pad")
        if unknown := load.keys() - allowed:
            raise ValueError(f"Unknown {key} fields: {', '.join(sorted(unknown))}")
        load["current_a"] = _number(load.get("current_a", 0.0), f"{key}.current_a")
        if "heat_w" in load:
            load["heat_w"] = _number(load["heat_w"], f"{key}.heat_w")
        if "xy" in load:
            load["xy"] = _pair(load["xy"], f"{key}.xy")
        if "layer_id" in load:
            load["layer_id"] = _layer(load["layer_id"], f"{key}.layer_id")
        for name in ("designator", "pin", "pad_id"):
            if name in load:
                load[name] = _text(load[name], f"{key}.{name}")
        if pour and "xy" not in load:
            raise ValueError(f"{key}.xy must identify the pour load")
        loads.append(load)
    return loads


def _power_spec(value: Any) -> PowerSpec:
    obj = _object(value, "power_spec")
    obj["net_name"] = _text(obj.get("net_name"), "power_spec.net_name")
    obj["loads"] = _load_terms(obj.get("loads", []), "power_spec.loads")
    for name in ("max_drop_mv", "max_temp_rise_c", "nominal_voltage_v", "copper_oz"):
        if name in obj:
            obj[name] = _number(obj[name], f"power_spec.{name}", strict=True)
    for name in ("source_designator", "source_pin", "source_pad_id"):
        if name in obj:
            obj[name] = _text(obj[name], f"power_spec.{name}")
    if "source_layer_id" in obj:
        obj["source_layer_id"] = _layer(obj["source_layer_id"], "power_spec.source_layer_id")
    if "source_return" in obj:
        obj["source_return"] = _return_pad(obj["source_return"], "power_spec.source_return")
    limits = _object(obj.get("element_limits", {}), "element_limits")
    for key, rule in limits.items():
        _text(key, "element_limits selector")
        rule = _object(rule, key)
        if not rule or rule.keys() - {"max_current_a", "max_temp_rise_c", "max_current_density_a_mm2",
                                      "max_pulse_current_a", "max_pulse_current_density_a_mm2",
                                      "max_pulse_duration_s", "max_i2t_a2s"}:
            raise ValueError(f"Invalid element limits for {key}")
        limits[key] = {name: _number(value, name, strict=True) for name, value in rule.items()}
        pulses = [k for k in ("current_a", "current_density_a_mm2") if "max_pulse_" + k in rule]
        if bool(pulses) != ("max_pulse_duration_s" in rule) or any(
                "max_" + k not in rule or rule["max_pulse_" + k] < rule["max_" + k] for k in pulses):
            raise ValueError(f"Pair pulse ratings with duration and continuous ratings for {key}")
        if (pulses or "max_i2t_a2s" in rule) and not (isinstance(obj.get("thermal_model"), dict)
                                                   and obj["thermal_model"].get("waveform")):
            raise ValueError("Pulse ratings require a waveform")
    obj["element_limits"] = limits
    if "thermal_model" in obj:
        from physpcb.physics.thermal_3d import validate_thermal_model
        obj["thermal_model"] = validate_thermal_model(obj["thermal_model"])
    if "pdn_model" in obj:
        from physpcb.physics.pdn_materials import validate_pdn_model
        obj["pdn_model"] = validate_pdn_model(obj["pdn_model"])
    if "source_xy" in obj:
        obj["source_xy"] = _pair(obj["source_xy"], "power_spec.source_xy")
    if unknown := obj.keys() - {f.name for f in fields(PowerSpec)}:
        raise ValueError(f"Unknown power_spec fields: {', '.join(sorted(unknown))}")
    return PowerSpec(**obj)


def _constraint_lock(value: Any) -> ConstraintLock:
    obj = _object(value, "lock")
    for name in ("locked_designators", "locked_nets"):
        if name in obj:
            if not isinstance(obj[name], list):
                raise ValueError(f"lock.{name} must be an array")
            obj[name] = [_text(item, f"lock.{name}") for item in obj[name]]
    for name in ("lock_mounting_holes", "lock_board_outline", "forbid_layer_change", "forbid_trace_widening"):
        if name in obj and not isinstance(obj[name], bool):
            raise ValueError(f"lock.{name} must be true or false")
    if "max_allowed_displacement_mil" in obj:
        obj["max_allowed_displacement_mil"] = _number(
            obj["max_allowed_displacement_mil"], "lock.max_allowed_displacement_mil",
        )
    if unknown := obj.keys() - {f.name for f in fields(ConstraintLock)}:
        raise ValueError(f"Unknown lock fields: {', '.join(sorted(unknown))}")
    return ConstraintLock(**obj)


@dataclass
class ProjectConfig:
    path: Path
    pcb_uuid: str
    power_spec: PowerSpec
    lock: ConstraintLock
    stackup_code: str = DEFAULT_STACKUP
    thresholds: dict[str, float] = field(default_factory=dict)
    pour_net: str | None = None
    pour_source_xy: tuple[float, float] | None = None
    pour_loads: list[dict[str, Any]] | None = None
    optimization: SearchOptions = field(default_factory=SearchOptions)

    def with_search(self, method):
        if method is None:
            return self
        if method not in ("hybrid", "bayesian", "nsga2"):
            raise ValueError("Unknown optimization method")
        params = dict(self.optimization.exploration, method=method)
        return replace(self, optimization=replace(self.optimization, exploration=params))

    @property
    def runtime_options(self) -> dict[str, Any]:
        return {
            "stackup_code": self.stackup_code,
            "pour_net": self.pour_net,
            "pour_source_xy": self.pour_source_xy,
            "pour_loads": self.pour_loads,
            **self.thresholds,
        }


def load_project_config(
    project_path: str | Path, config_path: str | Path | None = None,
) -> ProjectConfig | None:
    """Load an explicitly supplied JSON file or the PCB project's physpcb.json."""
    if config_path is not None and (not isinstance(config_path, (str, Path)) or not str(config_path).strip()):
        raise ValueError("config_path must be a nonempty JSON file path")
    project = Path(project_path).resolve()
    home = project if project.is_dir() else project.parent
    if project.suffix.lower() == ".epcb2" and home.name.lower() == "pcb":
        home = home.parent
    path = Path(config_path).resolve() if config_path is not None else home / CONFIG_FILENAME
    if config_path is None and not path.exists():
        return None
    try:
        raw = _object(json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object), "project config")
        if unknown := raw.keys() - {"pcb_uuid", "power_spec", "lock", "stackup_code", "thresholds", "pour_net", "pour_source_xy", "pour_loads", "optimization"}:
            raise ValueError(f"Unknown project config fields: {', '.join(sorted(unknown))}")
        thresholds = _object(raw.get("thresholds", {}), "thresholds")
        if unknown := thresholds.keys() - _THRESHOLDS:
            raise ValueError(f"Unknown thresholds: {', '.join(sorted(unknown))}")
        from physpcb.physics.impedance import JLCPCB_STACKUPS

        stackup = _text(raw.get("stackup_code", DEFAULT_STACKUP), "stackup_code")
        if stackup not in JLCPCB_STACKUPS:
            raise ValueError(f"Unknown stackup_code: {stackup}")
        return ProjectConfig(
            path=path,
            optimization=SearchOptions.parse(raw.get("optimization", {})),
            pcb_uuid=_text(raw.get("pcb_uuid"), "pcb_uuid"),
            power_spec=_power_spec(raw.get("power_spec")),
            lock=_constraint_lock(raw.get("lock", {})),
            stackup_code=stackup,
            thresholds={k: _number(v, f"thresholds.{k}", strict=True) for k, v in thresholds.items()},
            pour_net=_text(raw["pour_net"], "pour_net") if "pour_net" in raw else None,
            pour_source_xy=_pair(raw["pour_source_xy"], "pour_source_xy") if "pour_source_xy" in raw else None,
            pour_loads=_load_terms(raw["pour_loads"], "pour_loads", pour=True) if "pour_loads" in raw else None,
        )
    except (OSError, ValueError, OverflowError) as exc:
        raise ValueError(f"Cannot load project config {path}: {exc}") from exc
