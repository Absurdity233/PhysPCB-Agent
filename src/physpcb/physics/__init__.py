"""Pure-Python deterministic PCB physics & DFM engines."""

from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.physics.ir_drop import IrDropReport, solve_ir_drop
from physpcb.physics.loop_return import analyze_loop_and_return

__all__ = [
    "IrDropReport",
    "solve_ir_drop",
    "analyze_loop_and_return",
    "analyze_dfm_geometry",
]
