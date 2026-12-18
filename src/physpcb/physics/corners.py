"""Operating loads and manufacturing excursions evaluated on in-memory board copies."""
from __future__ import annotations

import math
from dataclasses import dataclass, field, fields, replace


@dataclass(frozen=True)
class Corner:
    name: str
    current_scale: float = 1.0
    heat_scale: float = 1.0
    copper_scale: float = 1.0
    width_delta_mil: float = 0.0
    ambient_delta_c: float = 0.0

    def apply(self, project, spec, options):
        def scaled(loads):
            return [dict(load, current_a=load.get("current_a", 0) * self.current_scale,
                         heat_w=load.get("heat_w", 0) * self.heat_scale) for load in loads]

        if self.width_delta_mil:
            tracks = {k: replace(t, width=t.width + self.width_delta_mil) for k, t in project.tracks.items()}
            if any(t.width <= 0 for t in tracks.values()):
                raise ValueError(f"{self.name}: non-positive etched trace width")
            project = replace(project, tracks=tracks)
        oz = (spec.copper_oz or project.copper_oz or 1.0) * self.copper_scale
        options = dict(options)
        if options.get("pour_loads"):
            options["pour_loads"] = scaled(options["pour_loads"])
        thermal = dict(spec.thermal_model)
        if self.ambient_delta_c:
            thermal["ambient_c"] = thermal.get("ambient_c", 25.0) + self.ambient_delta_c
        if "devices" in thermal:
            thermal["devices"] = [dict(dev, power_w=dev["power_w"] * self.heat_scale)
                                  for dev in thermal["devices"]]
        pdn = dict(spec.pdn_model)
        if "rails" in pdn:
            pdn["rails"] = [dict(r, loads=scaled(r["loads"]),
                                  copper_oz=(r.get("copper_oz") or spec.copper_oz or project.copper_oz)
                                  * self.copper_scale) for r in pdn["rails"]]
        if "spectrum" in pdn:
            pdn["spectrum"] = [dict(s, rms_a=s["rms_a"]*self.current_scale) for s in pdn["spectrum"]]
        if "transient" in pdn:
            tr = pdn["transient"]
            pdn["transient"] = dict(tr, segments=[dict(s, currents_a=[x*self.current_scale for x in s["currents_a"]])
                                                 for s in tr["segments"]])
        return replace(project, copper_oz=oz), replace(spec, copper_oz=oz, loads=scaled(spec.loads),
                                                       thermal_model=thermal, pdn_model=pdn), options


from physpcb.agent.delivery_policy import CRITICAL_RETURN_CODES, validate_return_checks


@dataclass(frozen=True)
class SearchOptions:
    workers: int = 3
    max_candidates: int = 8
    max_rounds: int = 3
    require_pdn: bool = False
    sampling: dict = field(default_factory=dict)
    decoupling: dict = field(default_factory=dict)
    near_limit_fraction: float = 0.05
    corners: tuple[Corner, ...] = (Corner("nominal"), Corner("peak_thin", 1.1, 1.1, 0.9, -0.5),
                                   Corner("wide", width_delta_mil=0.5))
    exploration: dict = field(default_factory=dict)
    required_return_checks: tuple[str, ...] = CRITICAL_RETURN_CODES
    official_verify_budget: int = 2
    design_limits: dict = field(default_factory=dict)
    pair_constraints: list = field(default_factory=list)
    pair_routing: dict = field(default_factory=dict)

    def __post_init__(self):
        for name, limit in (("workers", 8), ("max_candidates", 32), ("max_rounds", 8)):
            x = getattr(self, name)
            if type(x) is not int or not 1 <= x <= limit:
                raise ValueError(f"{name} must be an integer in [1, {limit}]")
        from physpcb.physics.uncertainty import validate_sampling
        validate_sampling(self.sampling)
        if type(self.near_limit_fraction) not in (int, float) or not 0 <= self.near_limit_fraction < 1:
            raise ValueError("Invalid near_limit_fraction")
        if not isinstance(self.decoupling, dict):
            raise ValueError("decoupling must be an object")
        if self.decoupling:
            from physpcb.agent.decoupling import validate_decoupling
            validate_decoupling(self.decoupling)
        if self.exploration or not isinstance(self.exploration, dict):
            from physpcb.agent.exploration import validate_exploration
            validate_exploration(self.exploration)
        if type(self.require_pdn) is not bool:
            raise ValueError("require_pdn must be boolean")
        if type(self.official_verify_budget) is not int or not 1 <= self.official_verify_budget <= 4:
            raise ValueError("official_verify_budget must be an integer in [1, 4]")
        if self.design_limits or not isinstance(self.design_limits, dict):
            from physpcb.agent.design_limits import validate_design_limits
            validate_design_limits(self.design_limits)
        if self.pair_constraints or not isinstance(self.pair_constraints, list):
            from physpcb.physics.pair_sections import validate_pair_constraints
            validate_pair_constraints(self.pair_constraints)
        if self.pair_routing or not isinstance(self.pair_routing, dict):
            from physpcb.physics.pair_sections import validate_pair_routing
            validate_pair_routing(self.pair_routing)
        object.__setattr__(self, "required_return_checks", validate_return_checks(self.required_return_checks))
        if not 1 <= len(self.corners) <= 16 or self.corners[0] != Corner("nominal"):
            raise ValueError("Expected a nominal corner and at most 15 additional corners")
        names = set()
        for c in self.corners:
            if not isinstance(c.name, str) or not c.name.strip() or c.name in names:
                raise ValueError("Each corner must have a distinct, nonempty name")
            names.add(c.name)
            for key in ("current_scale", "heat_scale", "copper_scale", "width_delta_mil", "ambient_delta_c"):
                x = getattr(c, key)
                if type(x) not in (int, float) or not math.isfinite(x):
                    raise ValueError(f"Invalid {key}")
            if c.current_scale <= 0 or c.copper_scale <= 0 or c.heat_scale < 0:
                raise ValueError("Invalid load, heat or copper scale")

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict) or raw.keys() - {f.name for f in fields(cls)}:
            raise ValueError("Unknown optimization settings")
        values = dict(raw)
        if "corners" in raw:
            extra = raw["corners"]
            if not isinstance(extra, list) or not all(isinstance(c, dict) for c in extra):
                raise ValueError("optimization.corners must be a list of objects")
            try:
                values["corners"] = (Corner("nominal"), *(Corner(**c) for c in extra))
            except TypeError as exc:
                raise ValueError(f"Invalid corner configuration: {exc}") from exc
        return cls(**values)
