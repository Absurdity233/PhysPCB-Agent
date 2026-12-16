"""Replay identical corner definitions and bind derived evaluations to the saved PCB."""
from dataclasses import replace
from pathlib import Path
from physpcb.physics.feedback import at_temperature
from physpcb.physics.pdn_revision import compare_pdn, _read
from physpcb.physics.uncertainty import draws, statistics
from physpcb.tx_engine import sha256_file


def corner_pdn(before, after, config, baseline, candidate, *, file_bound=False, after_config=None, require=False):
    opts = config.optimization
    after_config = after_config or config
    if file_bound:
        before, old_hash = _read(before, True)
        after, new_hash = _read(after, True)
    records = []
    enabled = (require or opts.require_pdn or bool(config.power_spec.pdn_model) or bool(opts.decoupling)
               or "pdn_headroom_pct" in opts.design_limits)
    for index, scenario in enumerate(opts.corners + draws(opts)):
        a, spec_a, _ = scenario.apply(before, config.power_spec, {})
        b, spec_b, _ = scenario.apply(after, after_config.power_spec, {})
        sa = at_temperature(a, spec_a, baseline.snapshots[index].ir_drop.diagnostics)
        sb = at_temperature(b, spec_b, candidate.snapshots[index].ir_drop.diagnostics)
        if candidate is baseline:
            b = a
        def run(refine):
            return compare_pdn(a, b, sa, reparse=False, after_spec=sb, refine=refine,
                               include_curves=file_bound and index == 0)
        result = run(bool(opts.exploration))
        if index == 0:
            nominal = result
            # Missing decoupling/ports with no requested PDN does not create a required check.
            enabled |= bool(result["verified"])
            if not enabled:
                break
        target = 1 - opts.design_limits.get("pdn_headroom_pct", 0) / 100
        if not opts.exploration and result["verified"] and any(
                abs(result[key] / limit - 1) <= opts.near_limit_fraction
                for key in ("worst_ratio", "before_worst_ratio") for limit in (1., target)):
            result = run(True)
            if not index:
                nominal = result
        row = candidate.data["corners"][index]
        row.update(pdn_verified=result["verified"], pdn_ratio=result.get("worst_ratio"),
                   pdn_passed=result.get("meets_target"), pdn_refined=result.get("refined",False))
        details = dict(name=scenario.name, **{k: result.get(k) for k in (
            "verified","reason","before_peak_mohm","after_peak_mohm","frequency_points","frequency_converged",
            "worst_ratio","before_worst_ratio","worst_frequency_hz","worst_rail","worst_port","worst_target_mohm",
            "worst_mohm","meets_target","refined","regressed")})
        details["transient"] = result.get("after",{}).get("transient")
        if file_bound:
            details.update(before_sha256=old_hash, after_sha256=new_hash)
        records.append(details)
    candidate.data["uncertainty"] = statistics(opts, candidate.data["corners"])
    if not enabled:
        return nominal, False
    if file_bound:
        if (sha256_file(before.epcb2_path) != old_hash or sha256_file(after.epcb2_path) != new_hash
                or before.pcb_doc_uuid != config.pcb_uuid or after.pcb_doc_uuid != config.pcb_uuid):
            raise ValueError("PDN input changed during scenario verification")
        nominal.update(file_bound=True,before_sha256=old_hash,after_sha256=new_hash)
    nominal["corners"] = records
    if not all(r["verified"] and r["frequency_converged"] for r in records):
        invalid = next(r for r in records if not r["verified"] or not r["frequency_converged"])
        nominal.update(verified=False, meets_target=False, frequency_converged=False,
                       reason=f"{invalid['name']}: {invalid['reason']}")
        return nominal, True
    worst = max(records,key=lambda x:x["worst_ratio"])
    nominal.update(nominal_meets_target=nominal["meets_target"], worst_corner=worst["name"],
                   worst_ratio=worst["worst_ratio"], worst_frequency_hz=worst["worst_frequency_hz"],
                   worst_port=worst["worst_port"], worst_rail=worst["worst_rail"],
                   worst_target_mohm=worst["worst_target_mohm"], worst_mohm=worst["worst_mohm"],
                   meets_target=all(r["meets_target"] for r in records),
                   regressed=any(r["worst_ratio"]>r["before_worst_ratio"]*(1+1e-6) for r in records))
    return nominal, True


def design_config(config, row):
    if row.get("strategy") != "decoupling":
        return config
    from physpcb.agent.decoupling import spec_for_plan
    return replace(config, power_spec=spec_for_plan(config.power_spec, row["parameters"]))


def verify_design(project, row):
    if row.get("strategy") == "decoupling":
        from physpcb.agent.decoupling import verify_plan
        verify_plan(project, row["parameters"])
