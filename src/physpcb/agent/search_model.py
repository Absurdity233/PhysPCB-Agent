"""Constrained expected improvement and NSGA-II on immutable operator requests."""
from __future__ import annotations

from copy import deepcopy
import math

import numpy as np
from scipy.linalg import cho_factor, cho_solve
from scipy.special import ndtr
from scipy.spatial.distance import cdist

OPERATORS = ("widen_trace_in_corridor", "add_parallel_layer_shunt", "widen_and_shunt",
             "push_shove_corridor", "add_via_array", "add_return_stitching_via", "bridge_pour_neck",
             "relocate_decoupling_cap", "decoupling", "local_astar_reroute",
             "tune_impedance_width", "reroute_and_tune", "fix_silkscreen_and_dfm",
             "widen_and_bridge", "widen_reroute_tune", "dfm_repair", "plane_repair", "signal_repair", "pair_route")
WIDTHS = ("target_width_mil", "required_width_mil", "shunt_width_mil", "tie_width_mil")


def features(op, params, width):
    """Dimensionless operator embedding, independent of PCB names and record IDs."""
    changes = params.get("changes", [])
    return [float(op == name or (op == "dfm_repair" and params.get("operation") == name))
            for name in OPERATORS] + [
        math.log1p(params.get(k, 0) / width) for k in WIDTHS] + [
        params.get("count", params.get("vias_per_end", 0)) / 3,
        len(params.get("track_ids", [])) / 4,
        float(params.get("trim", False)), len(changes), sum(1 for c in changes if c["dnp"]),
        sum(1 for c in changes if c.get("move")),
        sum(math.log10(c["capacitance_f"] / c["previous_f"]) for c in changes if not c["dnp"]),
    ]


def _kernel(x, y):
    return np.exp(-0.5 * cdist(x, y, metric="sqeuclidean"))


def posterior(observations, x, prior, incumbent):
    """GP corrects the coarse model. A beta-kernel classifier learns feasibility.

    Train the GP on *residuals* from the coarse prediction, never as if an
    isothermal estimate were a high-fidelity label. Failed trials with no valid
    objectives still inform the constraint model.
    """
    x = np.asarray(x)
    mean = np.asarray(prior, dtype=float)
    std = np.full(len(x), .35)
    prob = np.full(len(x), .5)
    causes = [{} for _ in x]
    if observations:
        similarities = _kernel(x, [r["features"] for r in observations])
        flags = np.array([r["feasible"] for r in observations], dtype=float)
        mass = 1 + similarities.sum(axis=1)
        prob = (.5 + similarities @ flags) / mass
        for code in sorted({r["failure"] for r in observations if r["failure"]}):
            values = similarities @ [r["failure"] == code for r in observations]
            for row, risk in zip(causes, values / mass):
                row[code] = float(risk)
    known = [obs for obs in observations if obs.get("residual") is not None]
    if known:
        train = np.array([r["features"] for r in known])
        residual = np.array([r["residual"] for r in known])
        signal = max(.10, float(residual.std()), abs(float(residual.mean())) * .4)
        weights = _kernel(train, train) + np.diag([r["noise"] for r in known])
        factor = cho_factor(weights)
        k = _kernel(x, train)
        mean = mean + k @ cho_solve(factor, residual)
        std = signal * np.sqrt(np.maximum(1e-12, 1 - (k * cho_solve(factor, k.T).T).sum(axis=1)))
    improvement = incumbent - mean
    z = improvement / std
    ei = np.maximum(0, improvement * ndtr(z) + std * np.exp(-.5 * z*z) / math.sqrt(2 * math.pi))
    return [dict(predicted_cost=float(m), expected_improvement=float(e), sigma=float(s),
                 failure_probability=float(1-p), failure_risks=c, constrained_ei=float(e*p),
                 observations=len(observations), regression_samples=len(known))
            for m, s, e, p, c in zip(mean, std, ei, prob, causes)]


def nsga_order(population):
    """Deb's constraint-domination sort and per-front normalized crowding."""
    def dominates(a, b):
        if a["violation"] != b["violation"]:
            return a["violation"] < b["violation"]
        if a["violation"] > 0:
            return False
        diff = list(zip(a["axes"], b["axes"]))
        return all(x <= y for x, y in diff) and any(x < y for x, y in diff)

    counts = [0] * len(population)
    beaten = [[] for _ in population]
    for i, a in enumerate(population):
        for j, b in enumerate(population):
            if i != j and dominates(a, b):
                beaten[i].append(j)
                counts[j] += 1
    front = [i for i, n in enumerate(counts) if not n]
    ordered = []
    rank = 0
    while front:
        following = []
        distances = {i: 0. for i in front}
        for k in range(len(population[0]["axes"])):
            def axis(i):
                return population[i]["axes"][k]
            order = sorted(front, key=axis)
            span = axis(order[-1]) - axis(order[0])
            if span > 0:
                distances[order[0]] = distances[order[-1]] = math.inf
                for left, i, right in zip(order, order[1:], order[2:]):
                    distances[i] += (axis(right)-axis(left))/span
        for i in front:
            for j in beaten[i]:
                counts[j] -= 1
                if counts[j] == 0:
                    following.append(j)
            member = population[i]
            member.update(rank=rank, crowding=distances[i])
            ordered.append(member)
        front = following
        rank += 1
    return sorted(ordered, key=lambda m: (m["rank"], -m["crowding"], m["id"]))


def offspring(population, count, rng):
    """Binary tournaments, real-valued crossover and bounded mutation.

    Non-numeric identifiers and capacitor site options only originate from
    the current board. Keep the number of approved edits for each parent.
    """
    def tournament():
        a, b = rng.choices(population, k=2)
        return min((a, b), key=lambda m: (m["rank"], -m["crowding"]))

    for _ in range(count):
        left, right = tournament(), tournament()
        op, params = deepcopy(left["plan"])
        _, peer = right["plan"]
        for key in WIDTHS:
            if key not in params:
                continue
            value = params[key]
            if key in peer:
                value += rng.random() * (peer[key] - value)
            params[key] = round(max(1, value * rng.uniform(.75, 1.25)), 2)
        for key in ("vias_per_end", "count"):
            if key in params:
                params[key] = min(6, max(1, rng.choice([peer.get(key, params[key]), params[key]]) +
                                         rng.choice([-1, 0, 1])))
        if op == "decoupling":
            combined = {c["designator"]: c for c in params["changes"] + peer.get("changes", [])}
            params["changes"] = deepcopy(rng.sample(list(combined.values()), len(params["changes"])))
            params["changes"].sort(key=lambda c: c["designator"])
        yield op, params
