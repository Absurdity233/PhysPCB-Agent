"""Pure-Python deterministic PCB physics, electromagnetics, thermal, impedance, routing & DFM engines."""

from physpcb.physics.astar_router import AStarRouteResult, astar_route_45deg
from physpcb.physics.crosstalk_si import (
    CrosstalkSiReport,
    analyze_crosstalk_si,
    compute_crosstalk_pair,
    insertion_loss_db_per_inch,
    odd_even_mode_impedances,
    skin_depth_um,
)
from physpcb.physics.dfm_geom import DfmReport, analyze_dfm_geometry, ipc2221_min_clearance_mil
from physpcb.physics.field_2d_em import Field2DImpedanceResult, solve_2d_cross_section_impedance
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    EtchToleranceReport,
    ImpedanceReport,
    analyze_controlled_impedance,
    analyze_etch_tolerance,
    cpwg_z0_ohm,
    diff_microstrip_zdiff_ohm,
    diff_stripline_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
    stripline_z0_ohm,
)
from physpcb.physics.ir_drop import IrDropReport, solve_ir_drop
from physpcb.physics.loop_return import (
    FloatingGndIsland,
    GeodesicReturnMetric,
    LoopReturnReport,
    analyze_loop_and_return,
)
from physpcb.physics.mech_3d import HeightKeepoutZone, Mech3DReport, analyze_3d_mechanical_clearance
from physpcb.physics.pdn_peec import (
    PdnImpedanceReport,
    analyze_pdn_peec,
    grover_trace_inductance_nh,
    solve_pdn_rlc_sweep,
    via_barrel_inductance_nh,
)
from physpcb.physics.pour_fdm import (
    PourFdmResult,
    TransientThermalResult,
    solve_pour_fdm_2d,
    solve_pour_transient_thermal,
)

__all__ = [
    "AStarRouteResult",
    "astar_route_45deg",
    "CrosstalkSiReport",
    "analyze_crosstalk_si",
    "compute_crosstalk_pair",
    "insertion_loss_db_per_inch",
    "odd_even_mode_impedances",
    "skin_depth_um",
    "DfmReport",
    "analyze_dfm_geometry",
    "ipc2221_min_clearance_mil",
    "Field2DImpedanceResult",
    "solve_2d_cross_section_impedance",
    "HeightKeepoutZone",
    "Mech3DReport",
    "analyze_3d_mechanical_clearance",
    "JLCPCB_STACKUPS",
    "EtchToleranceReport",
    "ImpedanceReport",
    "analyze_controlled_impedance",
    "analyze_etch_tolerance",
    "cpwg_z0_ohm",
    "diff_microstrip_zdiff_ohm",
    "diff_stripline_zdiff_ohm",
    "microstrip_z0_ohm",
    "stripline_z0_ohm",
    "solve_target_width_mil",
    "IrDropReport",
    "solve_ir_drop",
    "FloatingGndIsland",
    "GeodesicReturnMetric",
    "LoopReturnReport",
    "analyze_loop_and_return",
    "PdnImpedanceReport",
    "analyze_pdn_peec",
    "grover_trace_inductance_nh",
    "solve_pdn_rlc_sweep",
    "via_barrel_inductance_nh",
    "PourFdmResult",
    "TransientThermalResult",
    "solve_pour_fdm_2d",
    "solve_pour_transient_thermal",
]
