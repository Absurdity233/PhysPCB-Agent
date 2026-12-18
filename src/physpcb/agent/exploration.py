"""Budgeted multi-fidelity search. Only independent full trials can enter Pareto."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import replace
import json
import math
import random
from time import perf_counter

from physpcb.agent.delivery_policy import first_failure_code
from physpcb.agent.dfm_repair import width_extremes
from physpcb.physics.dfm_geom import MIN_TRACE_WIDTH_MIL
from physpcb.agent.robustness import design_config
from physpcb.agent.search_experience import retrieve, validate
from physpcb.agent.search_model import features, nsga_order, offspring, posterior
from physpcb.physics.ir_drop import solve_ir_drop


def validate_exploration(raw):
    defaults = dict(method="hybrid", seed=15, screen_factor=4, promotion_factor=2, experience=[])
    if not isinstance(raw, dict) or raw.keys() - defaults.keys():
        raise ValueError("Unknown exploration settings")
    cfg = {**defaults, **raw}
    if cfg["method"] not in ("bayesian", "nsga2", "hybrid"):
        raise ValueError("Expected bayesian, nsga2 or hybrid exploration")
    for key, low, high in (("seed", 0, 2**32-1), ("screen_factor", 2, 10), ("promotion_factor", 1, 6)):
        if type(cfg[key]) is not int or not low <= cfg[key] <= high:
            raise ValueError(f"Invalid exploration {key}")
    if cfg["promotion_factor"] >= cfg["screen_factor"]:
        raise ValueError("Expected promotion_factor < screen_factor")
    if not isinstance(cfg["experience"], list) or len(cfg["experience"]) > 32:
        raise ValueError("Expected a list of at most 32 local exploration records")
    for entry in cfg["experience"]:
        validate(entry)
    return cfg


def adaptive_config(config):
    """One nominal adaptive solve with full thermal, temporal and AC feedback."""
    spec = config.power_spec
    # Loosen *only* intermediate thermal convergence, preserving any tighter
    # user settings in all final comparisons, original and official replays.
    if spec.thermal_model:
        mesh = spec.thermal_model.get("mesh", {})
        thermal = dict(spec.thermal_model, mesh=dict(mesh,
            absolute_c=min(.2, 2 * mesh.get("absolute_c", .1)),
            relative=min(.06, 2 * mesh.get("relative", .03))))
        spec = replace(spec, thermal_model=thermal)
    opts = config.optimization
    return replace(config, power_spec=spec,
                   optimization=replace(opts, corners=opts.corners[:1], sampling={}, exploration={}))


def _coarse(item, config):
    row, board = item
    spec = design_config(config, row).power_spec
    ambient = spec.thermal_model.get("ambient_c", 25.)
    estimate = dict(model="isothermal_dc", temperature_c=ambient, step_mil=40., verified=False)
    row.update(fidelity="coarse", coarse=estimate)
    try:
        report = solve_ir_drop(board, spec, lock=config.lock, solver_options=dict(
            isothermal_c=ambient, step_mil=40., max_levels=1, max_cells=5000))
        d = report.diagnostics
        # A single sheet level intentionally cannot certify mesh convergence.
        # Reuse its DC estimate for prioritization only.
        level = next(iter(d.get("levels", [])), {})
        drop = d.get("drop_mv", level.get("drop_mv"))
        estimate.update(cells=level.get("cells"), mesh_converged=d.get("mesh_converged"),
                        reason=d.get("reason"), code=d.get("code"))
        if drop is not None and math.isfinite(drop) and drop >= 0:
            estimate.update(drop_mv=drop, joule_w=level.get("joule_w"))
    except Exception as exc:
        estimate.update(reason=str(exc), code="COARSE_ERROR")
    return item


def _failure(row):
    return first_failure_code(row)


def _axes(row, spec):
    corners = row.get("corners", [])
    if not corners or not all(c["verified"] for c in corners):
        return None
    return [max(c["drop_mv"] for c in corners)/spec.max_drop_mv,
            max(c["temp_c"] for c in corners)/spec.max_temp_rise_c,
            max(c.get("pdn_ratio") or 0 for c in corners), _disturbance(row)]


def _disturbance(row):
    if "disturbance" in row:
        return row["disturbance"]["cost"]
    return row["edits"]/100


def _cost(axes):
    return math.log1p(max(axes[:3])) + .08 * math.log1p(axes[3])


def _constraint_residual(row, board, nominal, thin_delta):
    """Rank partial solutions without crediting a screen as full verification."""
    counts = [corner.get("dfm", 0) for corner in nominal["corners"]]
    counts.extend(s["after"] for s in row.get("dfm_repair", {}).get("screens", ()))
    # Adaptive physics runs at nominal. A thin corner can still expose narrow
    # tracks even when the nominal violation count is zero.
    if thin_delta < 0:
        counts.append(sum(t.width + thin_delta < MIN_TRACE_WIDTH_MIL for t in board.tracks.values()))
    # Rank remaining mismatches by severity as well as count. A compliant
    # impedance must not incur a penalty or affect least-change selection.
    error = max((abs(check["error_pct"]) for c in nominal["corners"] if c.get("impedance")
                 for check in c.get("impedance_checks", ())), default=0.)
    violations = [p for c in nominal["corners"] for p in c.get("pair_checks", ()) if not p["passed"]]
    return dict(dfm=max(counts), impedance_severity=error/(100 + error),
                impedance=max(c.get("impedance", 0) for c in nominal["corners"]) + len(violations),
                return_path=max(c.get("return_path_violations", 0) for c in nominal["corners"]))


def _key(plan):
    return json.dumps(plan, sort_keys=True, allow_nan=False)


class Explorer:
    def __init__(self, config, profile, plans, origin, *, planner=None):
        self.planner = planner
        self.cfg = cfg = validate_exploration(config.optimization.exploration)
        self.config = config
        self.width = profile["width_mil"]
        self.rng = random.Random(cfg["seed"])
        self.thin_delta = width_extremes(config)[0]
        matches, requests = retrieve(profile, cfg["experience"], plans)
        self.priors = {_key(p): m["similarity"] for m, p in zip(matches, requests)}
        self.seeds = requests + plans
        self.seen = {origin["geometry_sha256"]: "original"}
        self.tried = set()
        self.known = []
        self.population = []
        self.blocked_width = {}
        self.rows = []
        self.rounds = []
        self.spec = spec = config.power_spec
        start = _axes(origin, spec)
        self.incumbent = _cost(start) if start is not None else math.log(2)
        self.has_feasible = start is not None and not _failure(origin)
        self.timings_s = dict(trial_edit_s=0.0, coarse_s=0.0, adaptive_s=0.0, full_s=0.0)
        self.report = dict(method=cfg["method"], seed=cfg["seed"], retrieved=matches,
                           attempted=0, coarse=0, adaptive=0, full=0, failures={},
                           failed_trials=dict(edit_failed=0, duplicates=0, coarse_failed=0,
                                              adaptive_failed=0, full_rejected=0),
                           generated_offspring=0, skipped_locked=0, screen_factor=cfg["screen_factor"],
                           promotion_factor=cfg["promotion_factor"])
        if planner:
            self.report["agent"] = planner.report

    def _features(self, plan):
        return features(*plan, self.width)

    def _observe(self, row):
        code = _failure(row)
        axes = _axes(row, self.spec)
        residual = None
        if axes is not None:
            cost = _cost(axes)
            residual = cost - row["coarse"]["prior_cost"]
            if not code and row["fidelity"] == "full":
                self.incumbent = min(cost, self.incumbent) if self.has_feasible else cost
                self.has_feasible = True
        return dict(features=self._features((row["strategy"], row["parameters"])),
                    feasible=not code, failure=code, residual=residual,
                    noise=.02 if row["fidelity"] == "full" else .2)

    def _options(self, plans, amount):
        if not amount:
            return []
        seeds = [dict(plan=p, rank=0, crowding=0.) for p in self.seeds]
        children = []
        if self.population and self.cfg["method"] != "bayesian":
            children = list(offspring(self.population, 3*amount, self.rng))
            self.report["generated_offspring"] += len(children)
        if seeds:
            plans = plans + list(offspring(seeds, 2*amount, self.rng))
        options = {}
        for plan in children + plans:
            op, params = plan
            key = _key(plan)
            if (op == "push_shove_corridor" and
                    params["required_width_mil"] >= self.blocked_width.get(params["target_track_id"], math.inf)):
                if key not in self.tried:
                    self.report["skipped_locked"] += 1
                continue
            if key not in self.tried:
                options.setdefault(key, plan)
        keys = list(options)
        if keys and self.known:
            # Use measured feasibility before paying for another sandbox.
            estimates = posterior(self.known, [self._features(options[k]) for k in keys],
                                  [self.incumbent] * len(keys), self.incumbent)
            ratings = {k: (e["constrained_ei"] if self.cfg["method"] != "nsga2"
                            else 1 - e["failure_probability"]) for k, e in zip(keys,estimates)}
            keys.sort(key=lambda k: -ratings[k])
            # Reserve a place for a less familiar operator after exploitation.
            if len(keys) > amount > 1:
                keys.insert(amount-1, keys.pop(self.rng.randrange(amount, len(keys))))
        if self.planner:
            keys = self.planner.prioritize(keys, options)
        # Retain a measured parent's follow-up even under a tight edit budget.
        keys.sort(key=lambda k: not (options[k][0] == "dfm_repair" and "parent" in options[k][1]))
        requests = []
        for key in keys[:amount]:
            self.tried.add(key)
            requests.append((len(self.tried), deepcopy(options[key])))
        return requests

    def _promote(self, unique, count):
        if not unique:
            return []
        priors, x = [], []
        for row, _ in unique:
            plan = row["strategy"], row["parameters"]
            x.append(self._features(plan))
            coarse = row["coarse"]
            drop = coarse.get("drop_mv")
            loss = (math.log1p(drop/self.spec.max_drop_mv) if drop is not None else self.incumbent + .35)
            coarse["prior_cost"] = loss + .08*math.log1p(_disturbance(row))
            priors.append(coarse["prior_cost"])
        estimates = posterior(self.known, x, priors, self.incumbent)
        for (row, _), prediction in zip(unique, estimates):
            row["surrogate"] = prediction
            bonus = row.get("experience_similarity", 0.)
            if self.cfg["method"] == "nsga2":
                score = (1-prediction["failure_probability"]) / (1 + row["coarse"]["prior_cost"])
            else:
                score = prediction["constrained_ei"]
            prediction["acquisition"] = score * (1 + bonus)
        ranked = sorted(unique, key=lambda item: -item[0]["surrogate"]["acquisition"])
        # Avoid spending an entire batch on neighbouring inconsequential width changes.
        variety, seen = [], set()
        for item in ranked:
            strategy = item[0]["strategy"]
            if strategy not in seen:
                variety.append(item)
            seen.add(strategy)
        first = min(len(variety), math.ceil(count / 2))
        if self.planner:
            variety.sort(key=lambda item: self.planner.priority(item[0]["strategy"]))
            first = min(len(variety), count)
        variety.sort(key=lambda item: not (item[0]["strategy"] == "dfm_repair"
                                            and "parent" in item[0]["parameters"]))
        if not self.planner:
            variety.sort(key=lambda item: {"pair_route": 0, "signal_repair": 1}.get(item[0]["strategy"], 2))
        preferred = variety[:first]
        ids = {row["id"] for row, _ in preferred}
        return preferred + [item for item in ranked if item[0]["id"] not in ids][:count-first]

    def _select(self, assessed, quota):
        members, by_id = [], {}
        for row, board, nominal in assessed:
            failure = _failure(nominal)
            axes = _axes(nominal, self.spec)
            row.update(fidelity="adaptive", adaptive=dict(
                eligible=nominal["eligible"], failure=failure, reasons=nominal["reasons"],
                objectives=nominal.get("objectives"), corners=nominal.get("corners"),
                rail_cache=nominal.get("rail_cache"), geometry_cache=nominal.get("geometry_cache")))
            if axes is None or not nominal["eligible"]:
                row["reasons"].extend(nominal["reasons"] or ["Adaptive solve unverified"])
                continue
            residual = _constraint_residual(row, board, nominal, self.thin_delta)
            n = sum(residual.values())
            # Bound the discrete residual below one gate so it cannot grow
            # without limit relative to normalized voltage, heat and PDN excess.
            violation = sum(max(0., v-1) for v in axes[:3]) + int(bool(failure or n)) + n/(1+n)
            row["adaptive"]["residual"] = residual
            member = dict(id=row["id"], plan=(row["strategy"],row["parameters"]),
                          axes=axes, violation=violation, score=_cost(axes))
            members.append(member)
            by_id[row["id"]] = row, board
        ranked = nsga_order(members)
        for m in ranked:
            row = by_id[m["id"]][0]
            row["adaptive"].update(rank=m["rank"],
                                   crowding=m["crowding"] if math.isfinite(m["crowding"]) else "boundary")
        if self.cfg["method"] != "bayesian":
            # Elitist replacement compares parents and children at the same fidelity.
            self.population = nsga_order(self.population + members)[:max(4,self.config.optimization.max_candidates)]
        if self.cfg["method"] != "nsga2":
            if self.cfg["method"] == "bayesian":
                ranked.sort(key=lambda m: (m["violation"], m["score"]))
            elif ranked:
                winner = min(ranked, key=lambda m: (m["violation"],m["score"]))
                ranked = [winner] + [m for m in ranked if m is not winner]
        if self.planner:
            ranked.sort(key=lambda m: (m["violation"] > 0,
                                       m["axes"][3] if m["violation"] == 0 else m["violation"]))
        return [by_id[m["id"]] for m in ranked[:quota]]

    def run(self, pool, evaluate, adaptive, solve, refinements, journal=None, publish_cache=None):
        from physpcb.agent.search_checkpoint import stage
        plans = self.seeds
        opts = self.config.optimization
        remaining = opts.max_candidates
        attempts_left = self.cfg["screen_factor"] * remaining
        adaptive_left = self.cfg["promotion_factor"] * remaining
        t_edit = t_coarse = t_adaptive = t_full = 0.0
        edit_failed = duplicates = coarse_failed = adaptive_failed = full_rejected = 0
        for generation in range(1, opts.max_rounds+1):
            if not remaining or not self.seeds or not adaptive_left or not attempts_left:
                break
            quota = math.ceil(remaining / (opts.max_rounds - generation + 1))
            if self.planner:
                plans = self.planner.plan(generation, plans, remaining, journal)
            requests = self._options(plans, min(attempts_left, self.cfg["screen_factor"] * quota))
            if journal:
                journal.generation(generation, remaining, attempts_left=attempts_left,
                                   adaptive_left=adaptive_left, rng_state=self.rng.getstate())
            if not requests:
                break
            t0 = perf_counter()
            unique, batch = [], []
            for (_, plan), (row, board) in zip(requests, stage(pool, journal, "edit", evaluate, requests)):
                row.update(round=generation, fidelity="edit")
                batch.append(row)
                if board is None:
                    edit_failed += 1
                    if row["strategy"] == "push_shove_corridor" and _failure(row) == "locked":
                        tid = plan[1]["target_track_id"]
                        self.blocked_width[tid] = min(plan[1]["required_width_mil"],
                                                      self.blocked_width.get(tid, math.inf))
                    self.known.append(self._observe(row))
                    continue
                key = row["geometry_sha256"]
                if key in self.seen:
                    duplicates += 1
                    row["duplicate_of"] = self.seen[key]
                    row["reasons"].append(f"Equivalent geometry to {self.seen[key]}")
                    continue
                self.seen[key] = row["id"]
                clean = deepcopy(plan)
                for c in clean[1].get("changes", []):
                    c.pop("placement", None)
                if _key(clean) in self.priors:
                    row["experience_similarity"] = self.priors[_key(clean)]
                unique.append((row, board))
            if self.planner:
                for row in batch:
                    self.planner.trial(row)
            t_edit += perf_counter() - t0

            t0 = perf_counter()
            estimates = list(stage(pool, journal, "coarse", lambda item: _coarse(item, self.config), unique))
            coarse_failed += sum(row.get("coarse", {}).get("drop_mv") is None for row, _ in estimates)
            promoted = self._promote(estimates, min(adaptive_left, self.cfg["promotion_factor"] * quota))
            t_coarse += perf_counter() - t0

            t0 = perf_counter()
            assessed = []
            for item in stage(pool, journal, "adaptive", adaptive, promoted):
                assessed.append(item)
                fail_code = _failure(item[2])
                if not item[2].get("eligible") or fail_code:
                    adaptive_failed += 1
                if self.planner:
                    self.planner.result(item[2], fail_code)
            if publish_cache:
                publish_cache()
            selected = self._select(assessed, quota)
            t_adaptive += perf_counter() - t0

            t0 = perf_counter()
            solved = []
            for row in stage(pool, journal, "full", solve, selected):
                solved.append(row)
                fail_code = _failure(row)
                if not row.get("eligible") or fail_code:
                    full_rejected += 1
                if self.planner:
                    self.planner.result(row, fail_code)
            t_full += perf_counter() - t0
            if self.planner:
                self.planner.reflect(batch)
            for row, board, nominal in assessed:
                self.known.append(self._observe(row if row["fidelity"] == "full" else nominal))
            for row, _ in unique:
                if row["fidelity"] != "full" and not row["reasons"]:
                    row["reasons"].append(f"Not promoted from {row['fidelity']} fidelity")
            self.rows.extend(batch)
            remaining -= len(selected)
            attempts_left -= len(batch)
            adaptive_left -= len(assessed)
            self.rounds.append(dict(round=generation, attempted=len(batch), coarse=len(unique),
                                    adaptive=len(assessed), solved=len(solved),
                                    rejected=sum(not row["eligible"] for row in batch)))
            plans = refinements(solved, self.spec) + self.seeds
        self.timings_s = dict(trial_edit_s=round(t_edit, 4), coarse_s=round(t_coarse, 4),
                              adaptive_s=round(t_adaptive, 4), full_s=round(t_full, 4))
        self.report.update(attempted=len(self.rows), coarse=sum(r["coarse"] for r in self.rounds),
                           adaptive=sum(r["adaptive"] for r in self.rounds),
                           full=sum(r["solved"] for r in self.rounds),
                           failed_trials=dict(edit_failed=edit_failed, duplicates=duplicates,
                                              coarse_failed=coarse_failed, adaptive_failed=adaptive_failed,
                                              full_rejected=full_rejected),
                           failures=dict(Counter(o["failure"] for o in self.known if o["failure"])))
        return self.rows, self.rounds, self.report
