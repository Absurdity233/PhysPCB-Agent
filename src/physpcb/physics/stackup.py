"""Copper midplane positions used by the DC and hybrid field solvers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from physpcb.models import LAYER_BOTTOM, LAYER_TOP, PcbProjectModel


@dataclass(frozen=True)
class CopperDepths:
    z_mm: dict[int, float]
    estimated: bool

    def span_mm(self, first: int, last: int) -> float:
        return abs(self.z_mm[first] - self.z_mm[last])


def copper_depths(project: PcbProjectModel, layers: Sequence[int]) -> CopperDepths:
    """Measure each barrel interval once, even when inner annuli are omitted.

    V3 projects with no dielectric entries provide no physical spacing. In
    that case distribute the nominal board thickness between active layers.
    For partial stackups interpolate missing depths between known midplanes.
    """
    stack = sorted(project.layers.values(), key=lambda layer: layer.z_index)
    depths: dict[int, float] = {}
    z = 0.0
    has_dielectric = False
    for layer in stack:
        t = layer.thickness_mm
        if not math.isfinite(t) or t <= 0:
            continue
        if layer.layer_id in layers:
            depths[layer.layer_id] = z + 0.5 * t
        elif LAYER_TOP in depths and LAYER_BOTTOM not in depths:
            has_dielectric = True
        z += t
    known = [(index, depths[lid]) for index, lid in enumerate(layers) if lid in depths]
    if not has_dielectric or LAYER_TOP not in depths or LAYER_BOTTOM not in depths or any(
        a >= b for (_, a), (_, b) in zip(known, known[1:])
    ):
        return CopperDepths({
            lid: project.board_thickness_mm * i / (len(layers) - 1)
            for i, lid in enumerate(layers)
        }, estimated=True)
    estimated = len(depths) < len(layers)
    for (i, a), (j, b) in zip(known, known[1:]):
        for k in range(i + 1, j):
            depths[layers[k]] = a + (b - a) * (k - i) / (j - i)
    return CopperDepths(depths, estimated)
