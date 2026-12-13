"""Bounded assembly variants for explicitly selected two-terminal capacitor sites."""
from __future__ import annotations

from dataclasses import replace
from itertools import combinations, product
import math

from physpcb.operators import op_relocate_decoupling_cap
from physpcb.physics.loop_return import _is_gnd_net
from physpcb.physics.pdn_peec import parse_capacitance_farads


def validate_decoupling(raw):
    keys = {"sites", "values_f", "allow_dnp", "allow_relocate", "max_edits"}
    if not isinstance(raw, dict) or raw.keys() - keys:
        raise ValueError("Unknown decoupling settings")
    if not raw:
        return {}
    sites = raw.get("sites")
    if not isinstance(sites, list) or not 1 <= len(sites) <= 32 or not all(
            isinstance(s, str) and s.strip().upper().startswith("C") for s in sites):
        raise ValueError("Expected 1 to 32 explicit decoupling sites")
    sites = [s.strip().upper() for s in sites]
    values = raw.get("values_f", [])
    if len(set(sites)) != len(sites) or not isinstance(values, list) or len(values) > 16 or not all(
            type(x) in (float, int) and math.isfinite(x) and x > 0 for x in values):
        raise ValueError("Invalid or duplicate capacitor sites, or invalid capacitances in farads")
    dnp, move = raw.get("allow_dnp", False), raw.get("allow_relocate", False)
    edits = raw.get("max_edits", 2)
    if type(edits) is not int or not 1 <= edits <= 3 or type(dnp) is not bool or type(move) is not bool:
        raise ValueError("Invalid decoupling search options")
    if not (dnp or move or values):
        raise ValueError("No enabled decoupling variants")
    return dict(sites=sites, values_f=list(dict.fromkeys(values)), allow_dnp=dnp,
                allow_relocate=move, max_edits=edits)


def _capacitance(comp):
    value = comp.value if comp.value and not comp.value.startswith("={") else comp.attrs.get("Value", "")
    return parse_capacitance_farads(str(value))


def _display_value(farads):
    for scale, unit in ((1e-6, "uF"), (1e-9, "nF"), (1e-12, "pF")):
        if farads >= scale or unit == "pF":
            return f"{farads / scale:.14f}".rstrip("0").rstrip(".") + unit


def _check_site(comp, lock):
    if (comp.locked or comp.designator.upper() in {x.strip().upper() for x in lock.locked_designators}
            or any(p.net_name.upper() in {x.strip().upper() for x in lock.locked_nets} for p in comp.pads)):
        raise ValueError(f"Locked capacitor or net at {comp.designator}")


def plans(project, config, snap):
    cfg = validate_decoupling(config.optimization.decoupling)
    if not cfg:
        return []
    spec = config.power_spec
    variants = []
    for ref in cfg["sites"]:
        matches = [c for c in project.components.values() if c.designator.upper() == ref]
        if len(matches) != 1 or len(matches[0].pads) != 2:
            raise ValueError(f"Expected a unique two-pin capacitor at {ref}")
        cap = matches[0]
        _check_site(cap, config.lock)
        ground = next((p.net_name for p in cap.pads if _is_gnd_net(p.net_name)), None)
        if not ground or not any(p.net_name == spec.net_name for p in cap.pads):
            raise ValueError(f"{ref} is not connected between {spec.net_name} and ground")
        nominal = spec.pdn_model.get("capacitors", {}).get(ref, {}).get("capacitance_f", _capacitance(cap))
        if not nominal:
            raise ValueError(f"Unresolved value at {ref}")
        unpopulated = (ref in spec.pdn_model.get("dnp", []) or cap.attrs.get("Add into BOM") == "no"
                       or cap.attrs.get("PhysPCB DNP") == "yes")
        entry = dict(designator=ref, cap_id=cap.comp_id, previous_f=nominal,
                     original_xy=[cap.x, cap.y], power_net=spec.net_name, gnd_net=ground)
        choices = []
        for val in cfg["values_f"]:
            if not math.isclose(nominal, val) and (not unpopulated or cfg["allow_dnp"]):
                choices.append(dict(**entry, capacitance_f=val, dnp=False))
        if cfg["allow_dnp"]:
            choices.append(dict(**entry, capacitance_f=nominal, dnp=not unpopulated))
        if cfg["allow_relocate"] and (not unpopulated or cfg["allow_dnp"]):
            loop = next((m for m in snap.loop_return.decoupling_loops
                         if m.cap_id == cap.comp_id and m.power_net == spec.net_name), None)
            if loop:
                move = dict(target_ic_pwr_xy=list(loop.ic_power_pad_xy), target_ic_gnd_xy=list(loop.ic_gnd_pad_xy))
                choices.extend(dict(**entry, capacitance_f=val, dnp=False, move=move)
                               for val in dict.fromkeys([nominal, *cfg["values_f"]]))
        if choices:
            variants.append(choices)
    # Interleave single-site and simultaneous edits so short budgets explore both.
    def by_count(n):
        for subset in combinations(variants, n):
            for changes in product(*subset):
                yield dict(changes=[dict(c) for c in changes])
    generators = [by_count(k) for k in range(1, min(cfg["max_edits"], len(variants)) + 1)]
    results = []
    while generators and len(results) < 128:
        for generator in generators.copy():
            item = next(generator, None)
            if item is None:
                generators.remove(generator)
            else:
                results.append(item)
    return results[:128]


def apply_plan(tx, params):
    """Append actual PCB records. Failed combinations restore the whole transaction."""
    cp = tx.begin("decoupling")
    count = 0
    try:
        for c in params["changes"]:
            cap_id = c["cap_id"]
            comp = tx.project.components[cap_id]
            _check_site(comp, tx.lock)
            if comp.designator.upper() != c["designator"]:
                raise ValueError("Decoupling site changed")
            if "move" in c:
                result = op_relocate_decoupling_cap(tx, cap_id=cap_id, power_net=c["power_net"],
                                                    gnd_net=c["gnd_net"], **c["move"])
                if not result.ok:
                    raise ValueError(result.summary)
                count += result.records_appended
            record = tx.record_payload("COMPONENT", cap_id)
            c["placement"] = [record["x"], record["y"], record.get("angle", 0)]
            attrs = dict(record.get("attrs") or {})
            attrs["Add into BOM"] = "no" if c["dnp"] else "yes"
            attrs["PhysPCB DNP"] = "yes" if c["dnp"] else "no"
            attrs["Value"] = _display_value(c["capacitance_f"])
            record["attrs"] = attrs
            tx.append_records([("COMPONENT", cap_id, record)])
            count += 1
        if tx.verify_lock_integrity(cp)[:2] != (True, 0.0):
            raise ValueError("Locked assembly modified")
        verify_plan(tx.project, params)
        return count
    except Exception:
        tx.rollback(cp)
        raise


def verify_plan(project, params):
    for c in params.get("changes", []):
        comp = project.components.get(c["cap_id"])
        if (not comp or comp.designator.upper() != c["designator"]
                or not math.isclose(_capacitance(comp) or 0, c["capacitance_f"], rel_tol=1e-9)
                or comp.attrs.get("Add into BOM") != ("no" if c["dnp"] else "yes")
                or comp.attrs.get("PhysPCB DNP") != ("yes" if c["dnp"] else "no")
                or {p.net_name for p in comp.pads} != {c["power_net"], c["gnd_net"]}
                or [comp.x, comp.y, comp.angle] != c.get("placement")
                or (([comp.x, comp.y] != c["original_xy"]) != ("move" in c))):
            raise ValueError(f"Saved capacitor state mismatch at {c['designator']}")


def spec_for_plan(spec, params):
    if not params.get("changes"):
        return spec
    model = dict(spec.pdn_model)
    caps = dict(model.get("capacitors", {}))
    dnp = set(model.get("dnp", []))
    for c in params["changes"]:
        ref = c["designator"]
        if not math.isclose(c["capacitance_f"], c["previous_f"]):
            # ESR, ESL and bias curves belong to the old part. Re-estimate from
            # package and value until a specific replacement part is qualified.
            caps[ref] = dict(capacitance_f=c["capacitance_f"])
        if c["dnp"]:
            dnp.add(ref)
        else:
            dnp.discard(ref)
    model.update(capacitors=caps, dnp=sorted(dnp))
    return replace(spec, pdn_model=model)
