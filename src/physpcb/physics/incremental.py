"""Verified DC solves with isolated readers and ordered publication between generations."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import astuple
from threading import Lock

from physpcb.copper import CopperModel
from physpcb.models import ConstraintLock, PcbProjectModel, PowerSpec
from physpcb.physics.ir_drop import IrDropReport, render_ir_heatmap_svg, solve_ir_drop


def _freeze(value):
    if isinstance(value, dict):
        return tuple((k, _freeze(v)) for k, v in sorted(value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(map(_freeze, value))
    return type(value), value


class RailCache:
    """Each worker forks the baseline and owns its LRU and geometry snapshot."""

    def __init__(self, max_entries: int = 32):
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple, IrDropReport] = OrderedDict()
        self._copper: CopperModel | None = None
        self._pending = {}
        self._lock = Lock()
        self.stats = {"hits": 0, "misses": 0}

    def fork(self) -> RailCache:
        branch = RailCache(self._max_entries)
        # Cached reports stay private. Callers only receive independent copies.
        branch._entries = self._entries.copy()
        branch._copper = self._copper
        return branch

    def stage(self, candidate_id: str, branch: RailCache) -> None:
        """Workers publish only new verified reports. Never retain a worker's PCB."""
        with self._lock:
            self._pending[candidate_id] = [(key, report) for key, report in branch._entries.items()
                                           if key not in self._entries]

    def publish(self) -> None:
        """Call after all readers finish. Thread completion order must not affect eviction."""
        with self._lock:
            for cid in sorted(self._pending):
                for key, report in self._pending[cid]:
                    self._entries[key] = report
                    self._entries.move_to_end(key)
                    if len(self._entries) > self._max_entries:
                        self._entries.popitem(last=False)
            self._pending.clear()

    def solve(self, project: PcbProjectModel, spec: PowerSpec, *, copper: CopperModel | None = None,
              lock: ConstraintLock | None = None, solver_options: dict | None = None) -> IrDropReport:
        if copper is None:
            copper = self._copper
        if copper is None:
            copper = CopperModel(project)
        elif not copper.matches(project):
            copper = copper.updated(project)
        self._copper = copper
        # Copper geometry omits pad labels, which are needed for terminal resolution.
        # Even an edit on a different net can add a layer to all plated barrels.
        layered = bool(spec.thermal_model or (len(copper.layers) >= 4 and project.board_outline))
        key = (
            project.pcb_doc_uuid, copper.board_key() if layered else copper.rail_key(spec.net_name),
            tuple((c.designator, c.layer_id, tuple(p.pad_id for p in c.pads))
                  for c in project.components.values()) if layered else (),
            tuple(astuple(p) for p in project.all_pads() if layered or p.net_name == spec.net_name),
            tuple(astuple(layer) for layer in project.layers.values()),
            project.board_thickness_mm, project.copper_oz, _freeze(project.board_outline),
            _freeze(astuple(spec)), _freeze(astuple(lock)) if lock else None, _freeze(solver_options),
        )
        if key not in self._entries:
            self.stats["misses"] += 1
            report = solve_ir_drop(project, spec, lock=lock, copper=copper, solver_options=solver_options)
            if report.connectivity_verified and report.diagnostics.get("verified"):
                self._entries[key] = deepcopy(report)
                if len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
            return report

        self.stats["hits"] += 1
        self._entries.move_to_end(key)
        report = deepcopy(self._entries[key])
        # Background geometry belongs to the new PCB, even for a reused rail.
        report.heatmap_svg = render_ir_heatmap_svg(
            project, report.branch_metrics, f"DC IR-Drop & Thermal Field ({spec.net_name}, {report.copper_oz}oz)",
            report.diagnostics["drop_mv"], report.diagnostics["temperature_rise_c"],
            spec.max_temp_rise_c, report.endpoints,
        )
        return report
