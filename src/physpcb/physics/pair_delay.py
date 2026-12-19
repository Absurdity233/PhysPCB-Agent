"""First-order flight time of native two-layer paths under an ideal plane."""

from __future__ import annotations

import math

from physpcb.models import MIL_TO_MM
from physpcb.physics.field_2d_em import C0_M_S
from physpcb.physics.impedance import microstrip_parameters


def validate_delay(options):
    required = {"max_skew_ps", "max_trials"}
    if (
        not isinstance(options, dict)
        or set(options) - {"via_excess_l_nh", "via_excess_c_pf"} != required
        or type(options["max_trials"]) is not int
        or not 1 <= options["max_trials"] <= 32
    ):
        raise ValueError("Invalid matching.delay fields or trial count")
    for name, limit in (("max_skew_ps", 1000), ("via_excess_l_nh", 100), ("via_excess_c_pf", 100)):
        v = options.get(name, 0)
        if type(v) not in (int, float) or not 0 <= v <= limit:
            raise ValueError(f"Invalid matching.delay {name}")


def ps_per_mil(width, stack):
    if not math.isfinite(width) or width < 1 or stack.h_mil < 1 or stack.t_mil < 0.1:
        raise ValueError("Trace outside microstrip delay model")
    _, eff = microstrip_parameters(width, stack.h_mil, stack.er, stack.t_mil)
    return MIL_TO_MM * 1e9 * math.sqrt(eff) / C0_M_S


def link_delay(board, trace, stack, target, options, *, width_delta=0.0):
    """Use each line once per path, excluding the tap and the series body.

    The optional *excess* L and C are user inputs beyond barrel flight time.
    First-order phase slope for a small series L and shunt C in a matched
    single-ended port of resistance R is (L/R + R*C)/2.
    """
    if (
        stack.layers != 2
        or not math.isfinite(target)
        or target <= 0
        or not math.isfinite(stack.er)
        or stack.er < 1
    ):
        raise ValueError("Unsupported delay stack or target")
    resistance = target / 2
    barrel = stack.dielectric_h_mm * 1e9 * math.sqrt(stack.er) / C0_M_S
    excess = (
        1000 * options.get("via_excess_l_nh", 0) / resistance + resistance * options.get("via_excess_c_pf", 0)
    ) / 2
    paths = []
    for path in trace["paths"]:
        planar, vias, total = [], [], []
        for leg, pin in zip(trace["legs"], path["pins"], strict=True):
            arms = (leg["upstream"], leg["destinations"][pin])
            tracks = [board.tracks[k] for arm in arms for k in arm["lines"]]
            planar.append(math.fsum(t.length_mil * ps_per_mil(t.width + width_delta, stack) for t in tracks))
            vias.append(sum(len(arm["vias_mil"]) for arm in arms) * (barrel + excess))
            total.append(planar[-1] + vias[-1])
        if len(total) != 2 or not all(math.isfinite(v) and v > 0 for v in total):
            raise ValueError("Invalid delay path")
        paths.append(
            {
                "pins": path["pins"],
                "planar_ps": planar,
                "via_ps": vias,
                "total_ps": total,
                "signed_skew_ps": total[0] - total[1],
                "skew_ps": abs(total[0] - total[1]),
            }
        )
    worst = max(p["skew_ps"] for p in paths)
    return {
        "model": "microstrip_ideal_plane",
        "barrel_ps": barrel,
        "via_excess_ps": excess,
        "paths": paths,
        "max_skew_ps": worst,
        "limit_ps": options["max_skew_ps"],
        "passed": worst <= options["max_skew_ps"],
        "electrical_timing_verified": False,
    }
