"""Official EasyEDA Pro V3 (.eprj3 / .epcb2 / .esch2) append-only log parser.

Implements eventual consistency folding on (PCB UUID, type, id) keeping the
highest ticket (latest record on ties), resolves embedded DEVICE and
FOOTPRINT sections into global PCB coordinates (mil), and binds PAD_NET records.
"""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from physpcb.native_paths import decode_poured, path_points, ring_area
from physpcb.models import (
    LAYER_BOARD_OUTLINE,
    LAYER_BOTTOM,
    LAYER_BOTTOM_SILK,
    LAYER_MULTI,
    LAYER_TOP,
    LAYER_TOP_SILK,
    ComponentModel,
    FillRegionModel,
    LayerPhysModel,
    PadModel,
    PcbProjectModel,
    PourModel,
    SilkTextModel,
    TrackModel,
    V3Record,
    ViaModel,
)

COPPER_LAYERS = {LAYER_TOP, LAYER_BOTTOM} | set(range(15, 47))  # Top, Bottom, Inner1..32
SILK_LAYERS = {LAYER_TOP_SILK, LAYER_BOTTOM_SILK}


def _parse_v3_line(line: str, line_no: int, doc_index: int, doc_type: str) -> Optional[V3Record]:
    stripped = line.strip()
    if not stripped or "||" not in stripped:
        return None
    outer_str, rest = stripped.split("||", 1)
    outer = json.loads(outer_str)
    inner_str = rest[:-1] if rest.endswith("|") else rest
    deleted = inner_str == "" or inner_str == '""'
    inner = None if deleted else json.loads(inner_str)
    return V3Record(
        line_no=line_no,
        doc_index=doc_index,
        doc_type=doc_type,
        rec_type=str(outer.get("type", "")),
        rec_id=outer.get("id"),
        ticket=int(outer.get("ticket", 0)),
        inner=inner,
        raw_line=stripped,
        deleted=deleted,
    )


def _extract_rect_or_poly_points(path_obj: Any) -> List[List[Tuple[float, float]]]:
    """Decode EasyEDA V3 path arrays such as ['R', x, y, w, h, rx, ry] or [x0, y0, 'L', x1, y1, ...]."""
    if not path_obj or not isinstance(path_obj, list):
        return []

    # Single command list like ["R", 0, 940, 1475, 940, 0, 0]
    if isinstance(path_obj[0], (str, int, float)):
        sequences = [path_obj]
    else:
        sequences = path_obj

    polygons: List[List[Tuple[float, float]]] = []
    for seq in sequences:
        if not isinstance(seq, list) or not seq:
            continue
        first = seq[0]
        if first == "R" and len(seq) >= 5:
            x, y, w, h = float(seq[1]), float(seq[2]), float(seq[3]), float(seq[4])
            # EasyEDA Pro PCB rectangle: (x, y) is top-left in Y-up coordinates, extending right (+w) and down (-h)
            polygons.append([(x, y), (x + w, y), (x + w, y - h), (x, y - h), (x, y)])
        else:
            pts: List[Tuple[float, float]] = []
            i = 0
            while i < len(seq):
                tok = seq[i]
                if isinstance(tok, str):
                    i += 1
                    continue
                if i + 1 < len(seq) and isinstance(seq[i + 1], (int, float)):
                    pts.append((float(tok), float(seq[i + 1])))
                    i += 2
                else:
                    i += 1
            if len(pts) >= 3:
                if pts[0] != pts[-1]:
                    pts.append(pts[0])
                polygons.append(pts)
    return polygons


def _extract_closed_copper_rings(path: Any) -> List[List[Tuple[float, float]]]:
    """Decode closed LINE / ARC paths in mil. Invalid cutouts invalidate the set."""
    if not isinstance(path, list) or not path:
        return []
    sequences = path if isinstance(path[0], list) else [path]
    try:
        rings = tuple(path_points(seq) for seq in sequences)
        return [list(ring) for ring in rings] if not ring_area(rings).is_empty else []
    except (ValueError, IndexError, TypeError, ArithmeticError):
        return []


def _parse_power_w(raw: Any) -> Optional[float]:
    if not raw:
        return None
    s = str(raw).strip().lower()
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(mw|w)", s)
    if not m:
        return None
    val = float(m.group(1))
    return val / 1000.0 if m.group(2) == "mw" else val


def _check_poured_snapshots(
    project: PcbProjectModel, snapshots: Dict[str, int], records: Dict[Tuple[str, str], V3Record],
) -> None:
    """Keep stale native copper for inspection but exclude it from connectivity.

    The derived pour is valid for its source revision. An intersecting later
    foreign conductor or a changed boundary requires an editor rebuild. Drop
    older sibling pours of the same net too, since the cached island-pruning
    decision may depend on plated paths to the stale layer.
    """
    from physpcb.copper import pad_shape, region_shape, track_shape, via_shape

    latest = min(snapshots.values())
    edited = []
    for tr in project.tracks.values():
        if tr.ticket > latest:
            edited.append((tr.ticket, tr.layer_id, tr.net_name, track_shape(tr)))
    for via in project.vias.values():
        if via.ticket > latest:
            edited.append((via.ticket, LAYER_MULTI, via.net_name, via_shape(via)))
    for pad in project.all_pads():
        key = ("COMPONENT", pad.component_id) if pad.component_id else ("PAD", pad.pad_id)
        ticket = records[key].ticket
        if ticket > latest:
            edited.append((ticket, pad.layer_id, pad.net_name, pad_shape(pad)))
    for kind, group in (("FILL", project.fill_regions), ("POUR", project.pours)):
        for uid, region in group.items():
            ticket = records[kind, uid].ticket
            if ticket > latest:
                edited.append((ticket, region.layer_id, region.net_name, region_shape(region)))
    stale = {}
    for uid, ticket in snapshots.items():
        pour = project.pours[uid]
        invalidated = records["POUR", uid].ticket
        shape = None
        for changed, layer, net, other in edited:
            if changed <= ticket or net == pour.net_name or layer not in (LAYER_MULTI, pour.layer_id):
                continue
            if shape is None:
                shape = region_shape(pour)
            if shape.intersects(other):
                invalidated = max(invalidated, changed)
        if invalidated > ticket:
            stale[pour.net_name] = max(stale.get(pour.net_name, 0), invalidated)
    for uid, ticket in snapshots.items():
        pour = project.pours[uid]
        if ticket < stale.get(pour.net_name, 0):
            pour.connectivity_polygons = []


def _parse_voltage_v(raw: Any) -> Optional[float]:
    if not raw:
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*v", str(raw).strip().lower())
    return float(m.group(1)) if m else None


def _local_to_global(
    cx: float, cy: float, angle_deg: float, layer_id: int, lx: float, ly: float
) -> Tuple[float, float]:
    """Transform footprint-local (lx, ly) into PCB global coordinates (mil).

    EasyEDA Pro rotation is counter-clockwise positive in degrees; bottom-layer
    components flip across the local X-axis (ly -> -ly) before rotation.
    """
    if layer_id == LAYER_BOTTOM:
        ly = -ly
    rad = math.radians(angle_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    gx = cx + lx * cos_a - ly * sin_a
    gy = cy + lx * sin_a + ly * cos_a
    return (round(gx, 4), round(gy, 4))


def _pad_geometry(data, *, bottom=False, free=False):
    default = data.get("defaultPad") or {}
    kind = str(default.get("padType") or ("ELLIPSE" if free else "RECT"))
    size = 60.0 if free else 20.0
    if kind.upper() != "POLYGON":
        return dict(pad_type=kind, width=float(default.get("width") or size),
                    height=float(default.get("height") or size))
    # POLYGON vertices are in the parent document's frame, already including
    # padOffset. Mirror around the anchor before applying the global pad angle.
    invalid = dict(pad_type=kind, width=0., height=0.)
    try:
        x, y = data["centerX"], data["centerY"]
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (x, y)):
            return invalid
        path = default["path"]
        paths = path if isinstance(path[0], list) else [path]
        if data.get("specialPad") or not all(isinstance(p, list) for p in paths):
            return invalid
        rings = tuple(tuple((px - x, (y - py) if bottom else (py - y))
                            for px, py in path_points(p)) for p in paths)
        area = ring_area(rings)
        # One terminal cannot electrically join disconnected polygon islands.
        if area.geom_type != "Polygon" or area.is_empty:
            return invalid
        left, low, right, high = area.bounds
        return dict(pad_type=kind, width=right-left, height=high-low, polygon_rings=rings)
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        return invalid


def _fold_records(
    records: List[V3Record], previous: Optional[Dict[Tuple[str, str], V3Record]] = None,
) -> Dict[Tuple[str, str], V3Record]:
    """Retain tombstones and key order so deleted ids can be recreated consistently."""
    folded = previous.copy() if previous is not None else {}
    for rec in records:
        if rec.rec_type == "DOCHEAD" or rec.rec_id is None:
            continue
        key = (rec.rec_type, str(rec.rec_id))
        prev = folded.get(key)
        if prev is None or rec.ticket >= prev.ticket:
            folded[key] = rec
    return folded


@dataclass(frozen=True)
class PcbLog:
    """Selected V3 record index and embedded library data shared across revisions."""

    project_dir: str
    epcb2_path: str
    esch2_paths: List[str]
    pcb_doc_uuid: str
    pcb_doc_index: int
    pcb_start_line: int
    max_ticket: int
    records: Dict[Tuple[str, str], V3Record]
    devices: Dict[str, Dict[str, Any]]
    footprints: Dict[str, List[Dict[str, Any]]]
    line_count: int
    doc_count: int
    continuation_header: str

    def append(self, lines: List[str]) -> "PcbLog":
        """Decode exactly the serialized batch and fold it into a new index."""
        resume = bool(self.continuation_header)
        index = self.doc_count if resume else self.pcb_doc_index
        line_count = self.line_count + int(resume)
        delta = []
        for raw in lines:
            line_count += 1
            rec = _parse_v3_line(raw, line_count, index, "PCB")
            if not rec or rec.rec_type == "DOCHEAD" or rec.rec_id is None:
                raise ValueError("Expected a PCB record with an id")
            delta.append(rec)
        return replace(
            self, records=_fold_records(delta, self.records),
            max_ticket=max(self.max_ticket, max(rec.ticket for rec in delta)),
            line_count=line_count, doc_count=self.doc_count + int(resume),
            pcb_doc_index=index, pcb_start_line=self.line_count + 1 if resume else self.pcb_start_line,
            continuation_header="",
        )

    def materialize(self) -> PcbProjectModel:
        return _materialize_pcb(self)


def discover_project_files(project_or_epcb2: str | Path) -> Tuple[Path, Path, List[Path]]:
    """Locate project directory, primary .epcb2 file, and .esch2 files."""
    p = Path(project_or_epcb2).resolve()
    if p.is_file() and p.suffix.lower() == ".epcb2":
        proj_dir = p.parent.parent if p.parent.name.lower() == "pcb" else p.parent
        epcb2 = p
    elif p.is_file() and p.suffix.lower() == ".eprj3":
        proj_dir = p.parent
        epcbs = sorted(proj_dir.rglob("*.epcb2"))
        if not epcbs:
            raise FileNotFoundError(f"No .epcb2 file found under {proj_dir}")
        epcb2 = epcbs[0]
    elif p.is_dir():
        proj_dir = p
        epcbs = sorted(proj_dir.rglob("*.epcb2"))
        if not epcbs:
            raise FileNotFoundError(f"No .epcb2 file found under {proj_dir}")
        epcb2 = epcbs[0]
    else:
        raise FileNotFoundError(f"Path not found or unsupported: {p}")

    esch2_files = sorted(proj_dir.rglob("*.esch2"))
    return proj_dir, epcb2, esch2_files


def _pcb_doc_uuids(path: Path) -> set[str]:
    uuids = set()
    with path.open(encoding="utf-8-sig") as stream:
        for line_no, raw in enumerate(stream, 1):
            if '"DOCHEAD"' in raw.split("||", 1)[0]:
                record = _parse_v3_line(raw.strip(), line_no, 0, "DOCHEAD")
                if record and record.rec_type == "DOCHEAD" and (record.inner or {}).get("docType") == "PCB":
                    uuids.add(str((record.inner or {}).get("uuid") or ""))
    return uuids


def parse_epcb2(project_or_epcb2: str | Path, *, pcb_uuid: Optional[str] = None) -> PcbProjectModel:
    """Parse an EasyEDA Pro .eprj3 directory or .epcb2 file into PcbProjectModel."""
    return load_pcb_log(project_or_epcb2, pcb_uuid=pcb_uuid).materialize()


def load_pcb_log(project_or_epcb2: str | Path, *, pcb_uuid: Optional[str] = None) -> PcbLog:
    proj_dir, epcb2_path, esch2_files = discover_project_files(project_or_epcb2)
    input_path = Path(project_or_epcb2)
    candidates = [epcb2_path] if input_path.suffix.lower() == ".epcb2" and input_path.is_file() else sorted(proj_dir.rglob("*.epcb2"))
    if pcb_uuid is not None:
        matches = [path for path in candidates if pcb_uuid in _pcb_doc_uuids(path)]
        if not pcb_uuid or len(matches) != 1:
            raise ValueError(f"PCB UUID {pcb_uuid!r} must identify exactly one .epcb2 file in {proj_dir}")
        epcb2_path = matches[0]
    elif len(candidates) != 1:
        raise ValueError("工程包含多块 PCB，请在工程配置中指定 pcb_uuid")
    text = epcb2_path.read_text(encoding="utf-8-sig")
    # JSON strings may contain U+2028 / U+2029. Only file line endings,
    # normalized by read_text, delimit V3 records.
    raw_lines = text.removesuffix("\n").split("\n")

    sections: List[Dict[str, Any]] = []
    cur_section: Optional[Dict[str, Any]] = None

    for line_no, raw in enumerate(raw_lines, 1):
        stripped = raw.strip()
        if not stripped or "||" not in stripped:
            continue
        outer_str = stripped.split("||", 1)[0]
        outer = json.loads(outer_str)
        if outer.get("type") == "DOCHEAD":
            rec = _parse_v3_line(raw, line_no, len(sections), "DOCHEAD")
            doc_type = str((rec.inner or {}).get("docType", "UNKNOWN")) if rec else "UNKNOWN"
            doc_uuid = str((rec.inner or {}).get("uuid", "")) if rec else ""
            cur_section = {
                "index": len(sections),
                "doc_type": doc_type,
                "uuid": doc_uuid,
                "start_line": line_no,
                "header": rec.inner if rec else {},
                "records": [],
            }
            sections.append(cur_section)
        elif cur_section is not None:
            rec = _parse_v3_line(raw, line_no, cur_section["index"], cur_section["doc_type"])
            if rec is not None:
                cur_section["records"].append(rec)

    board_sections = {sec["uuid"] for sec in sections if sec["doc_type"] == "PCB"}
    if pcb_uuid is None and len(board_sections) > 1:
        raise ValueError("板文件包含多个 PCB 文档，请指定 pcb_uuid")
    # Index embedded DEVICE metadata and FOOTPRINT pads by doc UUID
    devices_by_uuid: Dict[str, Dict[str, Any]] = {}
    footprints_by_uuid: Dict[str, List[Dict[str, Any]]] = {}
    pcb_section: Optional[Dict[str, Any]] = None

    for sec in sections:
        dt = sec["doc_type"]
        if dt == "DEVICE":
            for (rtype, _), rec in _fold_records(sec["records"]).items():
                if rtype == "META" and rec.inner:
                    devices_by_uuid[sec["uuid"]] = rec.inner
        elif dt == "FOOTPRINT":
            fp_pads: List[Dict[str, Any]] = []
            for (rtype, rid), rec in _fold_records(sec["records"]).items():
                if rtype == "PAD" and rec.inner:
                    fp_pads.append({"id": rid, **rec.inner})
            footprints_by_uuid[sec["uuid"]] = fp_pads
        elif dt == "PCB" and (pcb_uuid is None or sec["uuid"] == pcb_uuid):
            pcb_section = sec

    if pcb_section is None:
        raise ValueError(f"No docType='PCB' DOCHEAD section found in {epcb2_path}")

    pcb_records = [
        record for sec in sections if sec["doc_type"] == "PCB" and sec["uuid"] == pcb_section["uuid"]
        for record in sec["records"]
    ]
    max_ticket = max((r.ticket for r in pcb_records), default=0)
    # The next append must continue the selected PCB if the file ends in a
    # different document. Preserve the source header including native metadata.
    header = raw_lines[pcb_section["start_line"] - 1].strip().removesuffix("|")
    return PcbLog(
        project_dir=str(proj_dir),
        epcb2_path=str(epcb2_path),
        esch2_paths=[str(p) for p in esch2_files],
        pcb_doc_index=pcb_section["index"],
        pcb_doc_uuid=pcb_section["uuid"],
        pcb_start_line=pcb_section["start_line"],
        max_ticket=max_ticket,
        records=_fold_records(pcb_records),
        devices=devices_by_uuid,
        footprints=footprints_by_uuid,
        line_count=len(raw_lines),
        doc_count=len(sections),
        continuation_header=header if pcb_section is not sections[-1] else "",
    )


def _materialize_pcb(log: PcbLog) -> PcbProjectModel:
    """Resolve all derived geometry and metadata from the current record versions."""
    devices_by_uuid = log.devices
    footprints_by_uuid = log.footprints
    folded_pcb = {k: v for k, v in log.records.items() if not v.deleted and v.inner is not None}
    project = PcbProjectModel(
        project_dir=log.project_dir,
        epcb2_path=log.epcb2_path,
        esch2_paths=list(log.esch2_paths),
        pcb_doc_index=log.pcb_doc_index,
        pcb_doc_uuid=log.pcb_doc_uuid,
        pcb_start_line=log.pcb_start_line,
        max_ticket=log.max_ticket,
    )

    # 1. Layers, physical stackup, rules, and nets
    layer_meta: Dict[int, Tuple[str, str]] = {}
    for (rtype, rid), rec in folded_pcb.items():
        data = rec.inner or {}
        if rtype == "LAYER":
            try:
                key_arr = json.loads(rid)
                lid = int(key_arr[1])
                layer_meta[lid] = (str(data.get("layerName", f"L{lid}")), str(data.get("layerType", "")))
            except Exception:
                pass
        elif rtype == "RULE_TEMPLATE":
            project.rule_template = str(data.get("name", ""))
        elif rtype == "NET":
            try:
                key_arr = json.loads(rid)
                net_name = str(key_arr[1])
                if net_name:
                    project.nets.append(net_name)
            except Exception:
                pass

    total_thick_mm = 0.0
    for (rtype, rid), rec in folded_pcb.items():
        if rtype == "LAYER_PHYS":
            data = rec.inner or {}
            try:
                lid = int(json.loads(rid)[1])
            except Exception:
                continue
            lname, ltype = layer_meta.get(lid, (f"Layer {lid}", ""))
            # Real .epcb2 LAYER_PHYS.thickness is stored in mil (e.g., 1.379 mil = 0.035mm = 1oz, 59.449 mil = 1.51mm core)
            thick_mil = float(data.get("thickness") or 0.0)
            thick_mm = round(thick_mil * 0.0254, 4)
            total_thick_mm += thick_mm
            if lid == LAYER_TOP and thick_mil > 0.5:
                project.copper_oz = round(thick_mil / 1.378, 1)
            project.layers[lid] = LayerPhysModel(
                layer_id=lid,
                layer_name=lname,
                layer_type=ltype,
                thickness_mm=thick_mm,
                z_index=int(data.get("zIndex") or 0),
                material=data.get("material"),
                permittivity=data.get("permittivity"),
            )
    if total_thick_mm > 0.2:
        project.board_thickness_mm = round(total_thick_mm, 3)

    # 2. PAD_NET map: (component_id, pad_id_or_num) -> net_name
    pad_net_by_id: Dict[Tuple[str, str], str] = {}
    pad_net_by_num: Dict[Tuple[str, str], str] = {}
    for (rtype, rid), rec in folded_pcb.items():
        if rtype == "PAD_NET" and rec.inner:
            try:
                key_arr = json.loads(rid)
                comp_id = str(key_arr[1])
                pad_num = str(key_arr[2])
                pad_elem_id = str(key_arr[3]) if len(key_arr) > 3 else ""
                net_name = str(rec.inner.get("padNet") or "")
                if pad_elem_id:
                    pad_net_by_id[(comp_id, pad_elem_id)] = net_name
                pad_net_by_num[(comp_id, pad_num)] = net_name
            except Exception:
                pass

    # 3. ATTR grouped by parentId (for component designator, value, footprint UUID, silkscreen)
    attrs_by_parent: Dict[str, List[V3Record]] = {}
    for (rtype, _), rec in folded_pcb.items():
        if rtype == "ATTR" and rec.inner:
            pid = str(rec.inner.get("parentId") or "")
            if pid:
                attrs_by_parent.setdefault(pid, []).append(rec)

    # 4. Components + transformed global pads
    for (rtype, rid), rec in folded_pcb.items():
        if rtype != "COMPONENT" or not rec.inner:
            continue
        data = rec.inner
        comp_attrs = dict(data.get("attrs") or {})
        dev_name_raw = comp_attrs.get("DeviceName", "")
        device_name = ""
        device_uuid = ""
        if isinstance(dev_name_raw, str) and dev_name_raw.startswith("{"):
            try:
                dn = json.loads(dev_name_raw)
                device_name = str(dn.get("name", ""))
                device_uuid = str(dn.get("uuid", ""))
            except Exception:
                device_name = dev_name_raw
        else:
            device_name = str(dev_name_raw)

        designator = str(comp_attrs.get("Designator") or comp_attrs.get("Unique ID") or rid[:6])
        value = str(comp_attrs.get("Value") or "")
        footprint_uuid = str(comp_attrs.get("Footprint") or "")
        footprint_name = ""
        silk_attr_ids: List[str] = []

        for arec in attrs_by_parent.get(rid, []):
            ad = arec.inner or {}
            k = str(ad.get("key") or "")
            v = str(ad.get("value") or "")
            if k == "Designator" and v:
                designator = v
            elif k in ("Value", "Name") and v and not value:
                value = v
            elif k == "Footprint" and v:
                footprint_uuid = v
            elif k == "FootprintName" and v:
                footprint_name = v
            # Visible silkscreen text attribute on Top/Bottom Silkscreen
            alayer = int(ad.get("layerId") or 0)
            if alayer in SILK_LAYERS and (ad.get("valueVisible") or ad.get("keyVisible")):
                if ad.get("x") is not None and ad.get("y") is not None:
                    text_val = v if ad.get("valueVisible") else k
                    if text_val:
                        sid = str(arec.rec_id)
                        silk_attr_ids.append(sid)
                        project.silk_texts[sid] = SilkTextModel(
                            item_id=sid,
                            record_type="ATTR",
                            ticket=arec.ticket,
                            parent_id=rid,
                            layer_id=alayer,
                            text=text_val,
                            x=float(ad["x"]),
                            y=float(ad["y"]),
                            font_size=float(ad.get("fontSize") or 45.0),
                            stroke_width=float(ad.get("strokeWidth") or 6.0),
                            angle=float(ad.get("angle") or 0.0),
                            locked=bool(ad.get("locked", False)),
                            raw=copy.deepcopy(ad),
                        )

        dev_meta = devices_by_uuid.get(device_uuid, {})
        dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta, dict) else {}
        if not value:
            value = str(dev_attrs.get("Value") or dev_meta.get("title") or "")
        if not footprint_uuid:
            footprint_uuid = str(dev_attrs.get("Footprint") or "")
        if not footprint_name:
            fp_raw = dev_attrs.get("FootprintName", "")
            if isinstance(fp_raw, str) and fp_raw.startswith("{"):
                try:
                    footprint_name = str(json.loads(fp_raw).get("name", ""))
                except Exception:
                    footprint_name = fp_raw
            else:
                footprint_name = str(dev_attrs.get("Supplier Footprint") or fp_raw)

        cx = float(data.get("x") or 0.0)
        cy = float(data.get("y") or 0.0)
        angle = float(data.get("angle") or 0.0)
        layer_id = int(data.get("layerId") or LAYER_TOP)

        comp = ComponentModel(
            comp_id=rid,
            designator=designator,
            value=value,
            device_name=device_name or str(dev_meta.get("title") or ""),
            device_uuid=device_uuid,
            footprint_uuid=footprint_uuid,
            footprint_name=footprint_name,
            lcsc_part=str(dev_attrs.get("Supplier Part") or ""),
            jlc_part_class=str(dev_attrs.get("JLCPCB Part Class") or ""),
            x=cx,
            y=cy,
            angle=angle,
            layer_id=layer_id,
            locked=bool(data.get("locked", False)),
            power_rating_w=_parse_power_w(dev_attrs.get("Power(Watts)")),
            max_voltage_v=_parse_voltage_v(dev_attrs.get("Voltage-Supply(Max)")),
            attrs=copy.deepcopy({**dev_attrs, **comp_attrs}),
            silk_attr_ids=silk_attr_ids,
        )

        # Resolve footprint pads into global PCB space
        for fp_pad in footprints_by_uuid.get(footprint_uuid, []):
            lx = float(fp_pad.get("centerX") or 0.0)
            ly = float(fp_pad.get("centerY") or 0.0)
            gx, gy = _local_to_global(cx, cy, angle, layer_id, lx, ly)
            pad_num = str(fp_pad.get("num") or "")
            fp_pad_id = str(fp_pad.get("id") or "")
            net_name = (
                pad_net_by_id.get((rid, fp_pad_id))
                or pad_net_by_num.get((rid, pad_num))
                or str(fp_pad.get("netName") or "")
            )
            pad_layer = int(fp_pad.get("layerId") or LAYER_TOP)
            if pad_layer == LAYER_TOP and layer_id == LAYER_BOTTOM:
                pad_layer = LAYER_BOTTOM
            elif pad_layer == LAYER_BOTTOM and layer_id == LAYER_BOTTOM:
                pad_layer = LAYER_TOP
            hole = fp_pad.get("hole") or {}
            hole_d = float(hole.get("width") or 0.0) if isinstance(hole, dict) else 0.0
            pad_local_ang = float(fp_pad.get("padAngle") or 0.0)
            global_pad_ang = ((angle - pad_local_ang) if layer_id == LAYER_BOTTOM else (angle + pad_local_ang)) % 360.0
            comp.pads.append(
                PadModel(
                    pad_id=f"{rid}:{fp_pad_id}",
                    component_id=rid,
                    designator=designator,
                    num=pad_num,
                    net_name=net_name,
                    layer_id=pad_layer,
                    x=gx,
                    y=gy,
                    angle=round(global_pad_ang, 2),
                    hole_diameter=hole_d,
                    **_pad_geometry(fp_pad, bottom=layer_id == LAYER_BOTTOM),
                )
            )
        project.components[rid] = comp

    # 5. Standalone PADs, LINE tracks, VIAs, POUR/POURED, BOARD_OUTLINE, STRING silkscreen
    poured_by_pour_id: Dict[str, List[List[Tuple[float, float]]]] = {}
    native_pours = {}
    for (rtype, rid), rec in folded_pcb.items():
        if rtype == "POURED" and rec.inner:
            try:
                pid = str(json.loads(rid)[1])
            except Exception:
                pid = rid
            if ("POUR", pid) not in folded_pcb:
                continue
            fills = rec.inner.get("pourFill") or []
            poured_by_pour_id[pid] = decode_poured(fills)
            if poured_by_pour_id[pid] and fills[0].get("id"):
                native_pours[pid] = rec.ticket

    for (rtype, rid), rec in folded_pcb.items():
        data = rec.inner or {}
        if rtype == "LINE":
            lid = int(data.get("layerId") or 0)
            sx, sy = float(data.get("startX") or 0.0), float(data.get("startY") or 0.0)
            ex, ey = float(data.get("endX") or 0.0), float(data.get("endY") or 0.0)
            width = float(data.get("width") or 0.0)
            if lid in COPPER_LAYERS and width > 0 and math.hypot(ex - sx, ey - sy) >= 0.1:
                project.tracks[rid] = TrackModel(
                    line_id=rid,
                    ticket=rec.ticket,
                    net_name=str(data.get("netName") or ""),
                    layer_id=lid,
                    start_x=sx,
                    start_y=sy,
                    end_x=ex,
                    end_y=ey,
                    width=width,
                    locked=bool(data.get("locked", False)),
                    partition_id=str(data.get("partitionId") or ""),
                    group_id=data.get("groupId", 0),
                    z_index=int(data.get("zIndex") if data.get("zIndex") is not None else -1),
                    raw=copy.deepcopy(data),
                )
        elif rtype == "VIA":
            project.vias[rid] = ViaModel(
                via_id=rid,
                ticket=rec.ticket,
                net_name=str(data.get("netName") or ""),
                x=float(data.get("centerX") or 0.0),
                y=float(data.get("centerY") or 0.0),
                hole_diameter=float(data.get("holeDiameter") or 12.0),
                via_diameter=float(data.get("viaDiameter") or 24.0),
                via_type=str(data.get("viaType") or "NORMAL"),
                rule_name=str(data.get("ruleName") or ""),
                locked=bool(data.get("locked", False)),
                raw=copy.deepcopy(data),
            )
        elif rtype == "PAD":
            hole = data.get("hole") or {}
            hole_d = float(hole.get("width") or 0.0) if isinstance(hole, dict) else 0.0
            pad = PadModel(
                pad_id=rid,
                component_id=None,
                designator="FREE_PAD",
                num=str(data.get("num") or "1"),
                net_name=str(data.get("netName") or ""),
                layer_id=int(data.get("layerId") or LAYER_MULTI),
                x=float(data.get("centerX") or 0.0),
                y=float(data.get("centerY") or 0.0),
                angle=float(data.get("padAngle") or 0.0),
                hole_diameter=hole_d,
                **_pad_geometry(data, free=True),
            )
            project.free_pads.append(pad)
            if hole_d >= 70.0:  # >= ~1.8mm mounting hole
                project.mounting_holes.append(pad)
        elif rtype == "POUR":
            project.pours[rid] = PourModel(
                pour_id=rid,
                net_name=str(data.get("netName") or ""),
                layer_id=int(data.get("layerId") or LAYER_TOP),
                name=str(data.get("name") or rid),
                outline_polygons=_extract_closed_copper_rings(data.get("path")),
                filled_polygons=poured_by_pour_id.get(rid, []),
                connectivity_polygons=poured_by_pour_id.get(rid, []),
            )
        elif rtype == "FILL":
            lid = int(data.get("layerId") or 0)
            if lid in COPPER_LAYERS:
                polys = _extract_closed_copper_rings(data.get("path"))
                project.fill_regions[rid] = FillRegionModel(
                    fill_id=rid,
                    net_name=str(data.get("netName") or ""),
                    layer_id=lid,
                    polygons=polys,
                    connectivity_polygons=polys,
                )
        elif rtype == "BOARD" or (
            rtype == "POLY"
            and (int(data.get("layerId") or 0) == LAYER_BOARD_OUTLINE or data.get("polyType") == "BOARD_OUTLINE")
        ):
            polys = _extract_closed_copper_rings(data.get("path")) or _extract_rect_or_poly_points(data.get("path"))
            if polys and not project.board_outline:
                project.board_outline = polys[0]
        elif rtype == "STRING":
            lid = int(data.get("layerId") or 0)
            txt = str(data.get("text") or "")
            if lid in SILK_LAYERS and txt:
                project.silk_texts[rid] = SilkTextModel(
                    item_id=rid,
                    record_type="STRING",
                    ticket=rec.ticket,
                    parent_id=None,
                    layer_id=lid,
                    text=txt,
                    x=float(data.get("x") or 0.0),
                    y=float(data.get("y") or 0.0),
                    font_size=float(data.get("fontSize") or 60.0),
                    stroke_width=float(data.get("strokeWidth") or 6.0),
                    angle=float(data.get("angle") or 0.0),
                    locked=bool(data.get("locked", False)),
                    raw=copy.deepcopy(data),
                )

    if native_pours:
        _check_poured_snapshots(project, native_pours, folded_pcb)

    # Deduplicate nets discovered from tracks/pads/vias
    net_set = set(project.nets)
    for t in project.tracks.values():
        if t.net_name:
            net_set.add(t.net_name)
    for v in project.vias.values():
        if v.net_name:
            net_set.add(v.net_name)
    for pad in project.all_pads():
        if pad.net_name:
            net_set.add(pad.net_name)
    project.nets = sorted(net_set)

    # Infer fallback board outline from bounding box if missing
    if not project.board_outline:
        xs: List[float] = []
        ys: List[float] = []
        for t in project.tracks.values():
            xs.extend([t.start_x, t.end_x])
            ys.extend([t.start_y, t.end_y])
        for p in project.all_pads():
            xs.append(p.x)
            ys.append(p.y)
        if xs and ys:
            pad_m = 100.0
            x0, x1 = min(xs) - pad_m, max(xs) + pad_m
            y0, y1 = min(ys) - pad_m, max(ys) + pad_m
            project.board_outline = [(x0, y1), (x1, y1), (x1, y0), (x0, y0), (x0, y1)]

    return project
