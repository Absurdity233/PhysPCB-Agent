"""Operating loads and manufacturing excursions evaluated on in-memory board copies."""
from __future__ import annotations

import math
from dataclasses import dataclass, fields, replace


@dataclass(frozen=True)
class Corner:
    name: str
    current_scale: float = 1.0
    heat_scale: float = 1.0
    copper_scale: float = 1.0
    width_delta_mil: float = 0.0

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
        return replace(project, copper_oz=oz), replace(spec, copper_oz=oz, loads=scaled(spec.loads)), options


@dataclass(frozen=True)
class SearchOptions:
    workers: int = 3
    max_candidates: int = 8
    max_rounds: int = 3
    require_pdn: bool = False
    corners: tuple[Corner, ...] = (Corner("nominal"), Corner("peak_thin", 1.1, 1.1, 0.9, -0.5),
                                   Corner("wide", width_delta_mil=0.5))

    def __post_init__(self):
        for name, limit in (("workers", 8), ("max_candidates", 32), ("max_rounds", 8)):
            x = getattr(self, name)
            if type(x) is not int or not 1 <= x <= limit:
                raise ValueError(f"{name} must be an integer in [1, {limit}]")
        if type(self.require_pdn) is not bool:
            raise ValueError("require_pdn must be boolean")
        if not 1 <= len(self.corners) <= 16 or self.corners[0] != Corner("nominal"):
            raise ValueError("Expected a nominal corner and at most 15 additional corners")
        names = set()
        for c in self.corners:
            if not isinstance(c.name, str) or not c.name.strip() or c.name in names:
                raise ValueError("Each corner must have a distinct, nonempty name")
            names.add(c.name)
            for key in ("current_scale", "heat_scale", "copper_scale", "width_delta_mil"):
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
