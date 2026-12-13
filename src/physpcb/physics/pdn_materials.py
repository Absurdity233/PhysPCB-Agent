"""Calibrated capacitor inputs and PDN material assumptions in SI units."""
from __future__ import annotations

import math

import numpy as np

from physpcb.models import PowerSpec
from physpcb.physics.pdn_peec import estimate_cap_esr_esl, parse_capacitance_farads


def _number(x, name, low=0, *, inclusive=False):
    if (type(x) not in (int, float) or not math.isfinite(x)
            or (x < low if inclusive else x <= low)):
        raise ValueError(f"Invalid PDN {name}")
    return float(x)


def _check_celsius(x):
    return _number(x, "temperature_c", -273.15)


def _curve(points, name):
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError(f"PDN {name} must contain at least two [x, y] points")
    result = []
    for pair in points:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"Invalid PDN {name} point")
        x = (_check_celsius(pair[0]) if name in ("temperature_curve", "esr_temperature_curve") else
             _number(pair[0], name, inclusive=name == "bias_curve"))
        y = _number(pair[1], name, inclusive=name == "esr_curve")
        if result and x <= result[-1][0]:
            raise ValueError(f"PDN {name} requires strictly increasing coordinates")
        result.append([x, y])
    return result


def _target_curve(points):
    curve = _curve(points, "target_curve")
    if curve[0][0] != 1e5 or curve[-1][0] != 1e8:
        raise ValueError("PDN target curve must span 100 kHz to 100 MHz")
    return curve


def _extra_rail(raw):
    from physpcb.project_config import _power_spec
    if not isinstance(raw, dict) or "pdn_model" in raw:
        raise ValueError("Declare PDN rails once, without nesting")
    fields = dict(raw)
    if "target_curve" in fields:
        _target_curve(fields.pop("target_curve"))
    return _power_spec(fields)


def rail_specs(spec):
    rails = [spec] + [_extra_rail(r) for r in spec.pdn_model.get("rails", [])]
    names = [r.net_name for r in rails]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate PDN rail")
    return rails


def _operating_inputs(config):
    if "target_curve" in config:
        config["target_curve"] = _target_curve(config["target_curve"])
    extras = config.get("rails", [])
    if not isinstance(extras, list):
        raise ValueError("PDN rails must be a list")
    for entry in extras:
        _extra_rail(entry)
    dnp = config.get("dnp", [])
    if not isinstance(dnp, list) or not all(isinstance(ref, str) and ref.strip() for ref in dnp):
        raise ValueError("dnp requires a list of capacitor designators")
    if dnp:
        config["dnp"] = [ref.upper() for ref in dnp]
        if len(set(config["dnp"])) != len(dnp):
            raise ValueError("Duplicate DNP designator")
    temperatures = config.get("conductor_temperatures_c", {})
    if not isinstance(temperatures, dict) or not all(isinstance(k, str) and k for k in temperatures):
        raise ValueError("Invalid conductor temperature map")
    for t in temperatures.values():
        _check_celsius(t)
    tones = config.get("spectrum", [])
    if not isinstance(tones, list):
        raise ValueError("Invalid PDN spectrum")
    for tone in tones:
        if not isinstance(tone, dict) or tone.keys() - {"frequency_hz", "port", "rms_a", "phase_deg"}:
            raise ValueError("Invalid PDN spectrum component")
        if not 1e5 <= _number(tone.get("frequency_hz"), "frequency_hz") <= 1e8:
            raise ValueError("PDN spectrum must lie in 0.1-100 MHz")
        if type(tone.get("port", 0)) is not int or tone.get("port", 0) < 0:
            raise ValueError("Invalid PDN spectrum port")
        _number(tone.get("rms_a"), "rms_a", inclusive=True)
        _number(tone.get("phase_deg", 0), "phase_deg", -math.inf)
    if "transient" in config:
        waveform = config["transient"]
        if not isinstance(waveform, dict) or waveform.keys() - {"segments", "max_drop_mv", "initial_source_v"}:
            raise ValueError("Invalid PDN load step")
        def check_voltages(values):
            if not isinstance(values, list) or len(values) != len(extras)+1:
                raise ValueError("A voltage for each PDN rail is required")
            for x in values:
                _number(x, "source voltage", inclusive=True)
        if "initial_source_v" in waveform:
            check_voltages(waveform["initial_source_v"])
        if "max_drop_mv" in waveform:
            _number(waveform["max_drop_mv"], "max_drop_mv")
        segments = waveform.get("segments")
        if not isinstance(segments, list) or not segments or len(segments) > 128:
            raise ValueError("Invalid PDN load step segments")
        for segment in segments:
            if not isinstance(segment, dict) or segment.keys() - {"duration_s", "rise_s", "currents_a", "source_v"}:
                raise ValueError("Invalid PDN load step segment")
            if "source_v" in segment:
                check_voltages(segment["source_v"])
            duration = _number(segment.get("duration_s"), "duration_s")
            if _number(segment.get("rise_s", duration), "rise_s") > duration:
                raise ValueError("Rise time exceeds segment duration")
            currents = segment.get("currents_a")
            if not isinstance(currents, list) or not currents:
                raise ValueError("Missing PDN load step currents")
            for x in currents:
                _number(x, "currents_a", inclusive=True)


def validate_pdn_model(raw):
    """Parse optional material inputs. Never extrapolate a supplied curve."""
    keys = {"mutual", "skin", "proximity", "loss_tangent", "temperature_c", "capacitors",
            "rails", "target_curve", "dnp", "conductor_temperatures_c", "spectrum", "transient"}
    if not isinstance(raw, dict) or raw.keys() - keys:
        raise ValueError("Unknown PDN model setting")
    for name in ("mutual", "skin", "proximity"):
        if name in raw and type(raw[name]) is not bool:
            raise ValueError(f"PDN {name} must be boolean")
    config = dict(raw)
    _operating_inputs(config)
    if "temperature_c" in raw:
        config["temperature_c"] = _check_celsius(raw["temperature_c"])
    if "loss_tangent" in raw:
        config["loss_tangent"] = _number(raw["loss_tangent"], "loss_tangent", inclusive=True)
    if "capacitors" not in raw:
        return config
    if not isinstance(raw["capacitors"], dict):
        raise ValueError("PDN capacitors must be keyed by designator")
    config["capacitors"] = {}
    for ref, part in raw["capacitors"].items():
        if (not isinstance(ref, str) or not ref.strip() or not isinstance(part, dict) or not part
                or ref.upper() in config["capacitors"]):
            raise ValueError("Invalid or duplicated PDN capacitor reference")
        if "esr_curve" in part and "esr_ohm" in part:
            raise ValueError(f"{ref} requires either esr_curve or esr_ohm")
        record = {}
        for key, val in part.items():
            if key == "part_number" and isinstance(val, str) and val.strip():
                record[key] = val.strip()
            elif key in ("capacitance_f", "esr_ohm", "esl_nh"):
                record[key] = _number(val, key, inclusive=key != "capacitance_f")
            elif key == "temperature_c":
                record[key] = _check_celsius(val)
            elif key in ("bias_curve", "temperature_curve", "esr_curve", "esr_temperature_curve"):
                record[key] = _curve(val, key)
            else:
                raise ValueError(f"Invalid PDN capacitor input {ref}.{key}")
        config["capacitors"][ref.upper()] = record
    return config


def _factor(part, name, x):
    if name not in part:
        return 1.0
    xp, yp = np.asarray(part[name]).T
    if not xp[0] <= x <= xp[-1]:
        raise ValueError(f"PDN operating point {x:g} outside {name}")
    return float(np.interp(x, xp, yp))


def resolve_capacitor(component, bias, config):
    """Bias and temperature curves contain dimensionless C/C_nominal factors."""
    ref = component.designator
    part = config.get("capacitors", {}).get(ref.upper(), {})
    value = (component.attrs.get("Value") if not component.value or component.value.startswith("={")
             else component.value)
    nominal = part.get("capacitance_f", parse_capacitance_farads(str(value or "")))
    if not nominal or not math.isfinite(nominal) or nominal <= 0:
        raise ValueError(f"Unknown capacitance for {ref}")
    t = part.get("temperature_c", config.get("temperature_c", 25.0))
    bias_ratio = _factor(part, "bias_curve", bias)
    temp_ratio = _factor(part, "temperature_curve", t)
    effective = _number(nominal * bias_ratio * temp_ratio, "effective capacitance")
    esr, esl = estimate_cap_esr_esl(nominal, component.footprint_name)
    curve = part.get("esr_curve")
    if curve and (curve[0][0] > 1e5 or curve[-1][0] < 1e8):
        raise ValueError(f"PDN ESR curve for {ref} must cover 0.1 to 100 MHz")
    esr_ratio = _factor(part, "esr_temperature_curve", t)
    if curve:
        curve = [[freq, value * esr_ratio] for freq, value in curve]
    esr = 0 if curve else part.get("esr_ohm", esr) * esr_ratio
    esl = part.get("esl_nh", esl)
    info = dict(part_number=part.get("part_number"), nominal_f=nominal, effective_f=effective,
                dc_bias_v=bias, temperature_c=t, bias_ratio=bias_ratio, temperature_ratio=temp_ratio,
                esr_ohm=None if curve else esr, esr_curve=curve, esl_nh=esl, supplied=sorted(part),
                esr_temperature_ratio=esr_ratio, esr_temperature_supplied="esr_temperature_curve" in part,
                estimated=[k for k in ("esr_ohm", "esl_nh") if k not in part and not (k == "esr_ohm" and curve)],
                uncharacterized=[k for k in ("bias_curve", "temperature_curve") if k not in part])
    return (esr, esl * 1e-9, effective), info
