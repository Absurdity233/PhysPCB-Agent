"""Pure-Python deterministic PCB physics, impedance, routing & DFM engines."""

from physpcb.physics.astar_router import AStarRouteResult, astar_route_45deg
from physpcb.physics.dfm_geom import DfmReport, analyze_dfm_geometry
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    ImpedanceReport,
    analyze_controlled_impedance,
    diff_microstrip_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
)
from physpcb.physics.ir_drop import IrDropReport, solve_ir_drop
from physpcb.physics.loop_return import LoopReturnReport, analyze_loop_and_return
from physpcb.physics.mech_3d import HeightKeepoutZone, Mech3DReport, analyze_3d_mechanical_clearance
from physpcb.physics.pour_fdm import PourFdmResult, solve_pour_fdm_2d

__all__ = [
    "AStarRouteResult",
    "astar_route_45deg",
    "DfmReport",
    "analyze_dfm_geometry",
    "HeightKeepoutZone",
    "Mech3DReport",
    "analyze_3d_mechanical_clearance",
    "JLCPCB_STACKUPS",
    "ImpedanceReport",
    "analyze_controlled_impedance",
    "diff_microstrip_zdiff_ohm",
    "microstrip_z0_ohm",
    "solve_target_width_mil",
    "IrDropReport",
    "solve_ir_drop",
    "LoopReturnReport",
    "analyze_loop_and_return",
    "PourFdmResult",
    "solve_pour_fdm_2d",
]
