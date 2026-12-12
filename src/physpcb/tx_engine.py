"""Append-Only V3 Hardware Transaction Engine for EasyEDA Pro (.epcb2).

Leverages EasyEDA Pro V3 eventual-consistency append-only log format:
- Begin transaction records file byte offset, line count, max_ticket, SHA-256,
  and a mechanical lock snapshot of immutable components/mounting holes.
- Mutations append schema-compliant V3 JSON lines with strictly increasing tickets.
- Rollback truncates the file back to byte_offset in O(1) time with zero residue.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import secrets
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from physpcb.models import (
    LAYER_BOARD_OUTLINE,
    LAYER_BOTTOM_SILK,
    LAYER_TOP_SILK,
    MIL_TO_MM,
    ConstraintLock,
    PcbProjectModel,
    SilkTextModel,
    TrackModel,
    TxCheckpoint,
    ViaModel,
)
from physpcb.parser import COPPER_LAYERS, parse_epcb2


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def new_element_id() -> str:
    """Generate a 16-hex-char EasyEDA Pro V3 element ID."""
    return secrets.token_hex(8)


def serialize_v3_record(rec_type: str, rec_id: str, ticket: int, inner: Optional[Dict[str, Any]]) -> str:
    """Format a single V3 append-only record (records are joined by '|\\n' in .epcb2)."""
    outer_json = json.dumps({"type": rec_type, "ticket": ticket, "id": rec_id}, separators=(",", ":"))
    if inner is None:
        return f"{outer_json}||"
    inner_json = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
    return f"{outer_json}||{inner_json}"


def make_line_payload(
    *,
    net_name: str,
    layer_id: int,
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    width: float,
    locked: bool = False,
    partition_id: str = "",
    group_id: Any = 0,
    z_index: int = -1,
) -> Dict[str, Any]:
    """Construct a schema-valid TPcbLine payload (real groupId=0 integer)."""
    return {
        "partitionId": partition_id,
        "groupId": group_id,
        "netName": net_name,
        "layerId": int(layer_id),
        "startX": round(float(start_x), 4),
        "startY": round(float(start_y), 4),
        "endX": round(float(end_x), 4),
        "endY": round(float(end_y), 4),
        "width": round(float(width), 4),
        "locked": bool(locked),
        "zIndex": int(z_index),
    }


def make_via_payload(
    *,
    net_name: str,
    center_x: float,
    center_y: float,
    hole_diameter: float = 12.0078,
    via_diameter: float = 24.0158,
    via_type: str = "NORMAL",
    rule_name: str = "",
    locked: bool = False,
) -> Dict[str, Any]:
    """Construct a schema-valid TPcbVia payload."""
    return {
        "partitionId": "",
        "groupId": 0,
        "netName": net_name,
        "ruleName": rule_name,
        "centerX": round(float(center_x), 4),
        "centerY": round(float(center_y), 4),
        "holeDiameter": round(float(hole_diameter), 4),
        "viaDiameter": round(float(via_diameter), 4),
        "viaType": via_type,
        "topSolderExpansion": None,
        "bottomSolderExpansion": None,
        "zIndex": -1,
        "locked": bool(locked),
        "unusedInnerLayers": [],
        "propagationDelay": 0,
    }


class HardwareTransactionManager:
    """Manages atomic append-only mutations and O(1) rollback on a sandbox .eprj3 copy."""

    def __init__(self, project_dir: str | Path, lock: Optional[ConstraintLock] = None, *, pcb_uuid: Optional[str] = None) -> None:
        self.project_dir = Path(project_dir).resolve()
        self.project = parse_epcb2(self.project_dir, pcb_uuid=pcb_uuid)
        self.epcb2_path = Path(self.project.epcb2_path)
        self._pcb_uuid = self.project.pcb_doc_uuid or None
        self.lock = lock or ConstraintLock()
        self._ticket_cursor = self.project.max_ticket
        self._tx_counter = 0
        self._last_disk_size = self.epcb2_path.stat().st_size if self.epcb2_path.exists() else 0
        self._tx_mem_snapshots: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def create_sandbox(
        cls,
        src_project_dir: str | Path,
        sandbox_dir: str | Path,
        lock: Optional[ConstraintLock] = None,
        *,
        pcb_uuid: Optional[str] = None,
    ) -> "HardwareTransactionManager":
        src = Path(src_project_dir).resolve()
        dst = Path(sandbox_dir).resolve()
        # Never let a sandbox operation remove or recursively copy into the
        # source project.  The old implementation removed an existing `dst`
        # before copying, so passing the source path by mistake destroyed the
        # original project before the transaction manager was constructed.
        # Descendant/ancestor destinations are unsafe as well because
        # `copytree` can recurse into the source or `rmtree` can remove it.
        if src == dst or src.is_relative_to(dst) or dst.is_relative_to(src):
            raise ValueError(
                f"Sandbox path must be disjoint from source project: src={src}, dst={dst}"
            )
        if not src.is_dir():
            raise NotADirectoryError(f"Source project directory not found: {src}")
        selected = parse_epcb2(src, pcb_uuid=pcb_uuid)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        # JLCEDA Pro requires the .eprj3 manifest stem to match its parent folder name
        eprj3_files = sorted(dst.glob("*.eprj3"))
        if eprj3_files and eprj3_files[0].stem != dst.name:
            eprj3_files[0].rename(dst / f"{dst.name}.eprj3")
        return cls(dst, lock=lock, pcb_uuid=selected.pcb_doc_uuid or None)

    def refresh(self, *, force: bool = True) -> PcbProjectModel:
        disk_size = self.epcb2_path.stat().st_size if self.epcb2_path.exists() else 0
        if not force and disk_size == self._last_disk_size:
            return self.project
        self.project = parse_epcb2(self.epcb2_path, pcb_uuid=self._pcb_uuid)
        self._ticket_cursor = max(self._ticket_cursor, self.project.max_ticket)
        self._last_disk_size = disk_size
        return self.project

    def _apply_record_incremental(self, rec_type: str, rec_id: str, ticket: int, inner: Optional[Dict[str, Any]]) -> bool:
        """Fold a single V3 record directly into the in-memory PcbProjectModel (avoids re-parsing 5MB+ files)."""
        self.project.max_ticket = max(self.project.max_ticket, ticket)
        if rec_type == "LINE":
            if inner is None:
                self.project.tracks.pop(rec_id, None)
                return True
            lid = int(inner.get("layerId", 1))
            if lid in COPPER_LAYERS:
                self.project.tracks[rec_id] = TrackModel(
                    line_id=rec_id,
                    ticket=ticket,
                    net_name=str(inner.get("netName") or ""),
                    layer_id=lid,
                    start_x=float(inner.get("startX", 0.0)),
                    start_y=float(inner.get("startY", 0.0)),
                    end_x=float(inner.get("endX", 0.0)),
                    end_y=float(inner.get("endY", 0.0)),
                    width=float(inner.get("width", 10.0)),
                    locked=bool(inner.get("locked", False)),
                    partition_id=str(inner.get("partitionId", "")),
                    group_id=inner.get("groupId", 0),
                    z_index=int(inner.get("zIndex", -1)),
                    raw=dict(inner),
                )
            return True
        if rec_type == "VIA":
            if inner is None:
                self.project.vias.pop(rec_id, None)
                return True
            self.project.vias[rec_id] = ViaModel(
                via_id=rec_id,
                ticket=ticket,
                net_name=str(inner.get("netName") or ""),
                x=float(inner.get("centerX", 0.0)),
                y=float(inner.get("centerY", 0.0)),
                hole_diameter=float(inner.get("holeDiameter", 12.0)),
                via_diameter=float(inner.get("viaDiameter", 24.0)),
                via_type=str(inner.get("viaType", "NORMAL")),
                rule_name=str(inner.get("ruleName", "")),
                locked=bool(inner.get("locked", False)),
                raw=dict(inner),
            )
            return True
        if rec_type in ("STRING", "ATTR"):
            if inner is None:
                self.project.silk_texts.pop(rec_id, None)
                return True
            lid = int(inner.get("layerId", 0))
            if lid in (LAYER_TOP_SILK, LAYER_BOTTOM_SILK):
                text_val = str(inner.get("text") or inner.get("val") or "")
                if rec_id in self.project.silk_texts and not text_val:
                    text_val = self.project.silk_texts[rec_id].text
                self.project.silk_texts[rec_id] = SilkTextModel(
                    item_id=rec_id,
                    record_type="STRING" if rec_type == "STRING" else "ATTR",
                    ticket=ticket,
                    parent_id=inner.get("parentId"),
                    layer_id=lid,
                    text=text_val,
                    x=float(inner.get("x", 0.0)),
                    y=float(inner.get("y", 0.0)),
                    font_size=float(inner.get("fontSize", 45.0)),
                    stroke_width=float(inner.get("strokeWidth", 6.0)),
                    angle=float(inner.get("angle", 0.0)),
                    locked=bool(inner.get("locked", False)),
                    raw=dict(inner),
                )
            return True
        if rec_type == "COMPONENT" and inner is not None and rec_id in self.project.components:
            comp = copy.deepcopy(self.project.components[rec_id])
            old_x, old_y, old_ang = comp.x, comp.y, comp.angle
            new_x = float(inner.get("x", old_x))
            new_y = float(inner.get("y", old_y))
            new_ang = float(inner.get("angle", old_ang))
            drot = new_ang - old_ang
            rad = math.radians(drot)
            ca, sa = math.cos(rad), math.sin(rad)
            for p in comp.pads:
                lx, ly = p.x - old_x, p.y - old_y
                p.x = round(new_x + lx * ca - ly * sa, 4)
                p.y = round(new_y + lx * sa + ly * ca, 4)
                p.angle = (p.angle + drot) % 360.0
            comp.x, comp.y, comp.angle = new_x, new_y, new_ang
            comp.locked = bool(inner.get("locked", comp.locked))
            self.project.components[rec_id] = comp
            return True
        return False

    def next_ticket(self) -> int:
        self._ticket_cursor += 1
        return self._ticket_cursor

    def _capture_lock_snapshot(self, proj: PcbProjectModel) -> Dict[str, Tuple[float, float, float]]:
        snap: Dict[str, Tuple[float, float, float]] = {}
        locked_des = {d.strip().upper() for d in self.lock.locked_designators}
        for comp in proj.components.values():
            if comp.locked or comp.designator.strip().upper() in locked_des:
                snap[f"COMP:{comp.comp_id}:{comp.designator}"] = (comp.x, comp.y, comp.angle)
        if self.lock.lock_mounting_holes:
            for mh in proj.mounting_holes:
                snap[f"MH:{mh.pad_id}"] = (mh.x, mh.y, 0.0)
        return snap

    def _capture_locked_net_snapshot(self, proj: PcbProjectModel) -> Dict[str, Tuple[Any, ...]]:
        """Capture immutable geometry records for nets explicitly locked by the caller."""
        locked = {str(n).strip().upper() for n in self.lock.locked_nets if str(n).strip()}
        snap: Dict[str, Tuple[Any, ...]] = {}
        for tr in proj.tracks.values():
            if tr.net_name.strip().upper() in locked:
                snap[f"LINE:{tr.line_id}"] = (
                    tr.net_name, tr.layer_id, round(tr.start_x, 4), round(tr.start_y, 4),
                    round(tr.end_x, 4), round(tr.end_y, 4), round(tr.width, 4), bool(tr.locked),
                )
        for via in proj.vias.values():
            if via.net_name.strip().upper() in locked:
                snap[f"VIA:{via.via_id}"] = (
                    via.net_name, round(via.x, 4), round(via.y, 4),
                    round(via.hole_diameter, 4), round(via.via_diameter, 4), bool(via.locked),
                )
        for pour in proj.pours.values():
            if pour.net_name.strip().upper() in locked:
                snap[f"POUR:{pour.pour_id}"] = (
                    pour.net_name, pour.layer_id,
                    tuple(tuple((round(x, 4), round(y, 4)) for x, y in poly) for poly in pour.outline_polygons),
                    tuple(tuple((round(x, 4), round(y, 4)) for x, y in poly) for poly in pour.filled_polygons),
                )
        for fill in proj.fill_regions.values():
            if fill.net_name.strip().upper() in locked:
                snap[f"FILL:{fill.fill_id}"] = (
                    fill.net_name, fill.layer_id,
                    tuple(tuple((round(x, 4), round(y, 4)) for x, y in poly) for poly in fill.polygons),
                )
        for pad in proj.free_pads:
            if pad.net_name.strip().upper() in locked:
                snap[f"PAD:{pad.pad_id}"] = (
                    pad.net_name, pad.layer_id, round(pad.x, 4), round(pad.y, 4),
                    round(pad.width, 4), round(pad.height, 4), round(pad.angle, 4),
                )
        for comp in proj.components.values():
            for pad in comp.pads:
                if pad.net_name.strip().upper() in locked:
                    snap[f"PAD:{comp.comp_id}:{pad.pad_id}"] = (
                        pad.net_name, pad.layer_id, round(pad.x, 4), round(pad.y, 4),
                        round(pad.width, 4), round(pad.height, 4), round(pad.angle, 4),
                    )
        return snap

    def begin(self, label: str = "tx") -> TxCheckpoint:
        self.refresh(force=False)
        self._tx_counter += 1
        raw_bytes = self.epcb2_path.read_bytes()
        line_count = raw_bytes.count(b"\n")
        tx_id = f"{label}_{self._tx_counter:03d}"
        # Save shallow in-memory snapshot for O(1) memory rollback alongside byte truncation
        self._tx_mem_snapshots[tx_id] = {
            "tracks": dict(self.project.tracks),
            "vias": dict(self.project.vias),
            "pours": dict(self.project.pours),
            "fill_regions": dict(self.project.fill_regions),
            "free_pads": list(self.project.free_pads),
            "silk_texts": dict(self.project.silk_texts),
            "components": dict(self.project.components),
            "board_outline": list(self.project.board_outline),
            "max_ticket": self.project.max_ticket,
        }
        # Keep snapshot cache bounded
        if len(self._tx_mem_snapshots) > 8:
            oldest = next(iter(self._tx_mem_snapshots))
            self._tx_mem_snapshots.pop(oldest, None)
        return TxCheckpoint(
            tx_id=tx_id,
            epcb2_path=str(self.epcb2_path),
            byte_offset=len(raw_bytes),
            line_count=line_count,
            max_ticket=self._ticket_cursor,
            sha256_before=sha256_file(self.epcb2_path),
            locked_snapshot=self._capture_lock_snapshot(self.project),
            locked_net_snapshot=self._capture_locked_net_snapshot(self.project),
            board_outline_snapshot=tuple((round(x, 4), round(y, 4)) for x, y in self.project.board_outline),
        )

    def append_records(self, records: List[Tuple[str, str, Optional[Dict[str, Any]]]]) -> List[str]:
        """Append (rec_type, rec_id, inner_dict_or_None) tuples to the .epcb2 log."""
        if not records:
            return []
        locked_nets = {str(n).strip().upper() for n in self.lock.locked_nets if str(n).strip()}
        if locked_nets:
            for rec_type, rec_id, inner in records:
                payload_net = str((inner or {}).get("netName") or (inner or {}).get("padNet") or "").strip().upper()
                prior_net = ""
                if rec_type == "LINE" and rec_id in self.project.tracks:
                    prior_net = self.project.tracks[rec_id].net_name.strip().upper()
                elif rec_type == "VIA" and rec_id in self.project.vias:
                    prior_net = self.project.vias[rec_id].net_name.strip().upper()
                elif rec_type == "POUR" and rec_id in self.project.pours:
                    prior_net = self.project.pours[rec_id].net_name.strip().upper()
                elif rec_type == "FILL" and rec_id in self.project.fill_regions:
                    prior_net = self.project.fill_regions[rec_id].net_name.strip().upper()
                elif rec_type == "PAD":
                    pads = list(self.project.free_pads)
                    for comp in self.project.components.values():
                        pads.extend(comp.pads)
                    pad = next((p for p in pads if p.pad_id == rec_id), None)
                    if pad is not None:
                        prior_net = pad.net_name.strip().upper()
                if rec_type in {"LINE", "VIA", "POUR", "FILL", "PAD", "PAD_NET"} and (
                    payload_net in locked_nets or prior_net in locked_nets
                ):
                    raise PermissionError(
                        f"Mutation of locked net is forbidden: {payload_net or prior_net}"
                    )
        if self.lock.lock_board_outline:
            for rec_type, _rec_id, inner in records:
                if rec_type in {"BOARD", "POLY"}:
                    data = inner or {}
                    lid = int(data.get("layerId") or 0)
                    if rec_type == "BOARD" or inner is None or lid == LAYER_BOARD_OUTLINE or str(data.get("polyType") or "").upper() == "BOARD_OUTLINE":
                        raise PermissionError("Mutation of locked board outline is forbidden")
        lines: List[str] = []
        stamped: List[Tuple[str, str, int, Optional[Dict[str, Any]]]] = []
        for rec_type, rec_id, inner in records:
            ticket = self.next_ticket()
            lines.append(serialize_v3_record(rec_type, rec_id, ticket, inner))
            stamped.append((rec_type, rec_id, ticket, inner))

        existing = self.epcb2_path.read_bytes()
        if not existing:
            prefix = b""
        elif existing.endswith(b"|\n") or existing.endswith(b"|\r\n"):
            prefix = b""
        elif existing.endswith(b"\n"):
            prefix = b""
        else:
            prefix = b"|\n"
        # A file can contain several document log sections. After an EOF
        # append, select the intended board rather than the last document.
        if self._pcb_uuid:
            last_header = next((line for line in reversed(existing.splitlines()) if b'"DOCHEAD"' in line.split(b"||", 1)[0]), b"")
            if last_header:
                inner = json.loads(last_header.split(b"||", 1)[1].removesuffix(b"|"))
                if inner.get("docType") != "PCB" or inner.get("uuid") != self._pcb_uuid:
                    header = serialize_v3_record("DOCHEAD", None, 0, {"docType": "PCB", "uuid": self._pcb_uuid})
                    prefix += header.encode("utf-8") + b"|\n"
        payload = ("|\n".join(lines)).encode("utf-8")
        with open(self.epcb2_path, "ab") as f:
            f.write(prefix + payload)
        self._last_disk_size = len(existing) + len(prefix) + len(payload)
        all_folded = all(self._apply_record_incremental(rt, rid, tk, inn) for rt, rid, tk, inn in stamped)
        if not all_folded:
            self.refresh(force=True)
        return lines

    def rollback(self, checkpoint: TxCheckpoint) -> None:
        """O(1) file truncation back to the exact pre-transaction byte offset."""
        with open(self.epcb2_path, "r+b") as f:
            f.truncate(checkpoint.byte_offset)
        self._ticket_cursor = checkpoint.max_ticket
        self._last_disk_size = checkpoint.byte_offset
        mem = self._tx_mem_snapshots.pop(checkpoint.tx_id, None)
        if mem is not None:
            self.project.tracks = mem["tracks"]
            self.project.vias = mem["vias"]
            self.project.pours = mem["pours"]
            self.project.fill_regions = mem["fill_regions"]
            self.project.free_pads = mem["free_pads"]
            self.project.silk_texts = mem["silk_texts"]
            self.project.components = mem["components"]
            self.project.board_outline = mem["board_outline"]
            self.project.max_ticket = mem["max_ticket"]
        else:
            self.refresh(force=True)

    def verify_lock_integrity(self, checkpoint: TxCheckpoint) -> Tuple[bool, float, List[str]]:
        """Verify zero mechanical displacement on locked components/mounting holes."""
        self.refresh(force=False)
        current_snap = self._capture_lock_snapshot(self.project)
        current_net_snap = self._capture_locked_net_snapshot(self.project)
        max_disp_mil = 0.0
        violations: List[str] = []
        for key, (ox, oy, oang) in checkpoint.locked_snapshot.items():
            if key not in current_snap:
                violations.append(f"Locked entity removed: {key}")
                max_disp_mil = max(max_disp_mil, 9999.0)
                continue
            nx, ny, nang = current_snap[key]
            dist = math.hypot(nx - ox, ny - oy)
            # Compare orientations on a circle.  A 359° -> 0° transition is
            # a one-degree move, while the previous modulo-only calculation
            # treated the reverse 0° -> 359° transition as 359°.
            ang_diff = abs((nang - oang) % 360.0)
            ang_diff = min(ang_diff, 360.0 - ang_diff)
            max_disp_mil = max(max_disp_mil, dist)
            if dist > self.lock.max_allowed_displacement_mil or ang_diff > 0.01:
                violations.append(
                    f"Locked entity {key} displaced by {dist * MIL_TO_MM:.4f} mm / {ang_diff:.2f} deg"
                )
        if self.lock.locked_nets and current_net_snap != checkpoint.locked_net_snapshot:
            before_keys = set(checkpoint.locked_net_snapshot)
            after_keys = set(current_net_snap)
            for key in sorted(before_keys | after_keys):
                if key not in before_keys:
                    violations.append(f"Locked-net entity added: {key}")
                elif key not in after_keys:
                    violations.append(f"Locked-net entity removed: {key}")
                elif current_net_snap[key] != checkpoint.locked_net_snapshot[key]:
                    violations.append(f"Locked-net entity mutated: {key}")
            max_disp_mil = max(max_disp_mil, 9999.0)
        if self.lock.lock_board_outline:
            current_outline = tuple((round(x, 4), round(y, 4)) for x, y in self.project.board_outline)
            if current_outline != checkpoint.board_outline_snapshot:
                violations.append("Board outline mutated while lock_board_outline is enabled")
                max_disp_mil = max(max_disp_mil, 9999.0)
        return (len(violations) == 0, round(max_disp_mil * MIL_TO_MM, 5), violations)
