"""Core strongly-typed domain models for PhysPCB-Agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM

# Standard JLCEDA Pro layer IDs
LAYER_TOP = 1
LAYER_BOTTOM = 2
LAYER_TOP_SILK = 3
LAYER_BOTTOM_SILK = 4
LAYER_BOARD_OUTLINE = 11
LAYER_MULTI = 12


@dataclass
class V3Record:
    """Single line record from an EasyEDA Pro V3 append-only log document."""

    line_no: int
    doc_index: int
    doc_type: str
    rec_type: str
    rec_id: Optional[str]
    ticket: int
    inner: Optional[Dict[str, Any]]
    raw_line: str
    deleted: bool = False


@dataclass
class PadModel:
    """Resolved PCB pad in global PCB coordinates (mil)."""

    pad_id: str
    component_id: Optional[str]
    designator: str
    num: str
    net_name: str
    layer_id: int
    x: float
    y: float
    width: float
    height: float
    angle: float = 0.0
    hole_diameter: float = 0.0
    pad_type: str = "RECT"
    # Closed contours relative to the pad anchor, before its global rotation.
    polygon_rings: tuple[tuple[tuple[float, float], ...], ...] = ()


@dataclass
class ComponentModel:
    """Placed PCB component with resolved metadata and footprint pads."""

    comp_id: str
    designator: str
    value: str
    device_name: str
    device_uuid: str
    footprint_uuid: str
    footprint_name: str
    lcsc_part: str
    jlc_part_class: str
    x: float
    y: float
    angle: float
    layer_id: int
    locked: bool = False
    power_rating_w: Optional[float] = None
    max_voltage_v: Optional[float] = None
    attrs: Dict[str, Any] = field(default_factory=dict)
    pads: List[PadModel] = field(default_factory=list)
    silk_attr_ids: List[str] = field(default_factory=list)


@dataclass
class TrackModel:
    """PCB routing track segment (V3 type='LINE' on copper layers)."""

    line_id: str
    ticket: int
    net_name: str
    layer_id: int
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    width: float
    locked: bool = False
    partition_id: str = ""
    group_id: Any = 0
    z_index: int = -1
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def length_mil(self) -> float:
        dx = self.end_x - self.start_x
        dy = self.end_y - self.start_y
        return (dx * dx + dy * dy) ** 0.5


@dataclass
class ViaModel:
    """PCB via connecting layers (V3 type='VIA')."""

    via_id: str
    ticket: int
    net_name: str
    x: float
    y: float
    hole_diameter: float
    via_diameter: float
    via_type: str = "NORMAL"
    rule_name: str = ""
    locked: bool = False
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PourModel:
    """Copper pour outline and optionally poured fill polygons."""

    pour_id: str
    net_name: str
    layer_id: int
    name: str
    outline_polygons: List[List[Tuple[float, float]]] = field(default_factory=list)
    filled_polygons: List[List[Tuple[float, float]]] = field(default_factory=list)
    connectivity_polygons: Optional[List[List[Tuple[float, float]]]] = None


@dataclass
class FillRegionModel:
    """Static solid copper fill region (V3 type='FILL', NOT auto-repoured by EDA)."""

    fill_id: str
    net_name: str
    layer_id: int
    polygons: List[List[Tuple[float, float]]] = field(default_factory=list)
    connectivity_polygons: Optional[List[List[Tuple[float, float]]]] = None


@dataclass
class SilkTextModel:
    """Silkscreen text primitive (STRING or visible component ATTR on silk layer)."""

    item_id: str
    record_type: Literal["STRING", "ATTR"]
    ticket: int
    parent_id: Optional[str]
    layer_id: int
    text: str
    x: float
    y: float
    font_size: float
    stroke_width: float
    angle: float = 0.0
    locked: bool = False
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LayerPhysModel:
    """Physical stackup entry (LAYER_PHYS). Note: disk thickness is 0.1 mm units."""

    layer_id: int
    layer_name: str
    layer_type: str
    thickness_mm: float
    z_index: int
    material: Optional[str] = None
    permittivity: Optional[float] = None


@dataclass
class PcbProjectModel:
    """Complete parsed representation of an EasyEDA Pro .eprj3 PCB document."""

    project_dir: str
    epcb2_path: str
    esch2_paths: List[str] = field(default_factory=list)
    pcb_doc_index: int = 0
    pcb_doc_uuid: str = ""
    pcb_start_line: int = 1
    max_ticket: int = 0
    copper_oz: float = 1.0
    board_thickness_mm: float = 1.6
    rule_template: str = ""
    board_outline: List[Tuple[float, float]] = field(default_factory=list)
    layers: Dict[int, LayerPhysModel] = field(default_factory=dict)
    nets: List[str] = field(default_factory=list)
    components: Dict[str, ComponentModel] = field(default_factory=dict)
    free_pads: List[PadModel] = field(default_factory=list)
    tracks: Dict[str, TrackModel] = field(default_factory=dict)
    vias: Dict[str, ViaModel] = field(default_factory=dict)
    pours: Dict[str, PourModel] = field(default_factory=dict)
    fill_regions: Dict[str, FillRegionModel] = field(default_factory=dict)
    silk_texts: Dict[str, SilkTextModel] = field(default_factory=dict)
    mounting_holes: List[PadModel] = field(default_factory=list)

    def all_pads(self) -> List[PadModel]:
        pads = list(self.free_pads)
        for comp in self.components.values():
            pads.extend(comp.pads)
        return pads

    def component_by_designator(self, designator: str) -> Optional[ComponentModel]:
        target = designator.strip().upper()
        for comp in self.components.values():
            if comp.designator.strip().upper() == target:
                return comp
        return None


@dataclass
class ConstraintLock:
    """Immutable mechanical/topological constraints enforced by the transaction gate."""

    locked_designators: List[str] = field(default_factory=list)
    locked_nets: List[str] = field(default_factory=list)
    lock_mounting_holes: bool = True
    lock_board_outline: bool = True
    max_allowed_displacement_mil: float = 0.01  # effectively 0.00 mm
    forbid_layer_change: bool = False
    forbid_trace_widening: bool = False


@dataclass
class PowerSpec:
    """Explicit or inferred current load specification for DC IR-Drop analysis."""

    net_name: str
    source_designator: Optional[str] = None
    source_xy: Optional[Tuple[float, float]] = None
    # Each load identifies a pad (pad_id or designator and pin) or a copper
    # coordinate (xy and optional layer_id), and specifies current_a.
    loads: List[Dict[str, Any]] = field(default_factory=list)
    max_drop_mv: float = 50.0
    max_temp_rise_c: float = 25.0
    nominal_voltage_v: float = 5.0
    copper_oz: Optional[float] = None
    source_pin: Optional[str] = None
    source_pad_id: Optional[str] = None
    source_layer_id: Optional[int] = None
    # PDN returns use a pad_id or a designator/pin pair, optionally with a layer_id.
    # A load names its corresponding ground pad via loads[i]["return_pad"].
    source_return: Optional[Dict[str, Any]] = None
    element_limits: Dict[str, Dict[str, float]] = field(default_factory=dict)
    thermal_model: Dict[str, Any] = field(default_factory=dict)
    pdn_model: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PowerEndpoint:
    """A terminal resolved to physical copper on the selected PCB."""

    role: Literal["source", "load"]
    label: str
    xy_mil: Tuple[float, float]
    layer_id: int
    current_a: float
    pad_id: str = ""
    heat_w: float = 0.0


@dataclass
class PhysicsFinding:
    """Evidence-backed physical or DFM defect."""

    finding_id: str
    engine: Literal["IR_DROP", "LOOP_RETURN", "DFM_GEOM", "FEASIBILITY"]
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    code: str
    title: str
    net_name: str = ""
    target_ids: List[str] = field(default_factory=list)
    location_mil: Tuple[float, float] = (0.0, 0.0)
    measured_value: float = 0.0
    limit_value: float = 0.0
    unit: str = ""
    evidence: str = ""
    recommended_ops: List[str] = field(default_factory=list)


@dataclass
class TxCheckpoint:
    """O(1) append-only log rollback point for an .epcb2 file."""

    tx_id: str
    epcb2_path: str
    byte_offset: int
    line_count: int
    max_ticket: int
    sha256_before: str
    locked_snapshot: Dict[str, Tuple[float, float, float]] = field(default_factory=dict)
    # Immutable snapshots for topology locks that are broader than a single
    # component.  These are populated by HardwareTransactionManager.begin.
    locked_net_snapshot: Dict[str, Tuple[Any, ...]] = field(default_factory=dict)
    board_outline_snapshot: Tuple[Tuple[float, float], ...] = field(default_factory=tuple)


@dataclass
class TxActionResult:
    """Auditable record of one healing round."""

    round_index: int
    tx_id: str
    operator: str
    params: Dict[str, Any]
    status: Literal["COMMITTED", "ROLLED_BACK", "REJECTED_INFEASIBLE"]
    records_appended: int
    format_valid: bool
    cli_drc_errors: Optional[int]
    lock_displacement_mm: float
    reason: str
    metrics_before: Dict[str, float] = field(default_factory=dict)
    metrics_after: Dict[str, float] = field(default_factory=dict)
    appended_lines: List[str] = field(default_factory=list)
    reasoning_trace: Dict[str, Any] = field(default_factory=dict)
