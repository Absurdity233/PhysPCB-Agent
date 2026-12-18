"""Repeatable manufacturing draws. Ranges are independent uniform distributions."""
from __future__ import annotations

import math
import numpy as np
from scipy.stats import qmc

AXES = {"current_scale", "heat_scale", "copper_scale", "width_delta_mil", "ambient_delta_c"}


def validate_sampling(cfg):
    if not isinstance(cfg, dict) or cfg.keys() - {"method", "samples", "seed", "ranges"}:
        raise ValueError("Unknown sampling settings")
    if not cfg:
        return
    if cfg.get("method") not in ("monte_carlo", "latin_hypercube"):
        raise ValueError("Choose monte_carlo or latin_hypercube")
    if type(cfg.get("samples")) is not int or not 2 <= cfg["samples"] <= 4096:
        raise ValueError("Use 2 to 4096 samples")
    if type(cfg.get("seed", 0)) is not int or cfg.get("seed", 0) < 0:
        raise ValueError("Invalid sampling seed")
    ranges = cfg.get("ranges")
    if not isinstance(ranges, dict) or not ranges or ranges.keys() - AXES:
        raise ValueError("Invalid sampling ranges")
    for name, bounds in ranges.items():
        if (not isinstance(bounds, list) or len(bounds) != 2 or
                not all(type(v) in (int, float) and math.isfinite(v) for v in bounds)
                or bounds[0] >= bounds[1] or (name.endswith("_scale") and bounds[0] <= 0)):
            raise ValueError(f"Invalid bounds for {name}")


def draws(settings):
    from physpcb.physics.corners import Corner
    cfg = settings.sampling
    if not cfg:
        return ()
    validate_sampling(cfg)
    names = sorted(cfg["ranges"])
    lo, hi = np.asarray([cfg["ranges"][k] for k in names]).T
    n, seed = cfg["samples"], cfg.get("seed", 0)
    if cfg["method"] == "latin_hypercube":
        x = qmc.LatinHypercube(d=len(names), seed=seed).random(n)
    else:
        x = np.random.default_rng(seed).random((n, len(names)))
    result = tuple(Corner(f"sample_{i:04d}", **dict(zip(names, row)))
                   for i, row in enumerate(qmc.scale(x, lo, hi).tolist(), 1))
    if any(c.name.startswith("sample_") for c in settings.corners):
        raise ValueError("sample_ names are reserved when sampling")
    return result


def statistics(settings, rows):
    if not settings.sampling:
        return {}
    items = rows[len(settings.corners):]
    valid = [c for c in items if c["verified"] and c.get("pdn_verified") is not False]
    passed = sum(c["within_limits"] and not c["element_violations"] and not c["dfm"]
                 and not c["impedance"] and c.get("pdn_passed") is not False
                 and all(p["passed"] for p in c.get("pair_checks", ())) for c in valid)
    n = settings.sampling["samples"]
    answer = dict(method=settings.sampling["method"], seed=settings.sampling.get("seed", 0),
                  requested=n, valid=len(valid), passed=passed, pass_fraction=passed/n,
                  complete=len(valid)==n, tail_resolution_limited=n < 100,
                  invalid=[s["name"] for s in items if s not in valid])
    if not answer["complete"]:
        return answer
    # Exact order-statistic intervals for iid draws. LHS rows aren't independent:
    # use replicate strata-preserving runs for formal CIs, report descriptive tails only.
    from scipy.stats import binom, beta
    iid = answer["method"] == "monte_carlo"
    if iid:
        answer["yield_ci95"] = [float(beta.ppf(.025,passed,n-passed+1)) if passed else 0.,
                                float(beta.ppf(.975,passed+1,n-passed)) if passed<n else 1.]
    answer["interval_method"] = "binomial_order_statistics" if iid else "descriptive_stratified"
    for k in ("drop_mv", "temp_c", "pdn_ratio"):
        if any(c.get(k) is None for c in valid):
            continue
        values = np.sort([c[k] for c in valid])
        summary = dict(mean=float(values.mean()), std=float(values.std(ddof=1)), maximum=float(values[-1]))
        for p in (.95, .99):
            name = f"p{round(p*100)}"
            summary[name] = float(np.quantile(values, p))
            if iid:
                low, high = int(binom.ppf(.025,n,p)), int(binom.ppf(.975,n,p))
                summary[name+"_ci95"] = [float(values[low-1]) if low else None,
                                         float(values[high]) if high<n else None]
        answer[k] = summary
    return answer
