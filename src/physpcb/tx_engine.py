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
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from physpcb.models import (
    LAYER_BOARD_OUTLINE,
    MIL_TO_MM,
    ConstraintLock,
    PcbProjectModel,
    TxCheckpoint,
)
from physpcb.parser import PcbLog, load_pcb_log


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_search_ids = ContextVar("search_ids", default=None)


@contextmanager
def candidate_ids(seed: str, occupied):
    """Reproducible IDs local to a worker, with the normal random default elsewhere."""
    token = _search_ids.set((seed, count(), set(occupied)))
    try:
        yield
    finally:
        _search_ids.reset(token)


def new_element_id() -> str:
    """Generate a 16-hex-char EasyEDA Pro V3 element ID."""
    context = _search_ids.get()
    if context is None:
        return secrets.token_hex(8)
    seed, cursor, occupied = context
    while True:
        value = hashlib.sha256(f"{seed}/{next(cursor)}".encode()).hexdigest()[:16]
        if value not in occupied:
            occupied.add(value)
            return value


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
        self._log = load_pcb_log(self.project_dir, pcb_uuid=pcb_uuid)
        self.project = self._log.materialize()
        self.epcb2_path = Path(self.project.epcb2_path)
        self._pcb_uuid = self.project.pcb_doc_uuid or None
        self.lock = lock or ConstraintLock()
        self._ticket_cursor = self.project.max_ticket
        self._tx_counter = 0
        self._disk_hash = sha256_file(self.epcb2_path)
        self._disk_stamp = self._file_stamp()
        self._tx_mem_snapshots: Dict[str, Tuple[str, int, PcbLog, PcbProjectModel]] = {}

    def _file_stamp(self) -> Tuple[int, int, int]:
        stat = self.epcb2_path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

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
        selected = load_pcb_log(src, pcb_uuid=pcb_uuid)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        # JLCEDA Pro requires the .eprj3 manifest stem to match its parent folder name
        eprj3_files = sorted(dst.glob("*.eprj3"))
        if eprj3_files and eprj3_files[0].stem != dst.name:
            eprj3_files[0].rename(dst / f"{dst.name}.eprj3")
        return cls(dst, lock=lock, pcb_uuid=selected.pcb_doc_uuid or None)

    def refresh(self, *, force: bool = True) -> PcbProjectModel:
        disk_hash = sha256_file(self.epcb2_path)
        if not force and disk_hash == self._disk_hash:
            return self.project
        log = load_pcb_log(self.epcb2_path, pcb_uuid=self._pcb_uuid)
        project = log.materialize()
        if disk_hash != self._disk_hash:
            self._tx_mem_snapshots.clear()
        self._log = log
        self.project = project
        self._ticket_cursor = max(self._ticket_cursor, project.max_ticket)
        self._disk_hash = disk_hash
        self._disk_stamp = self._file_stamp()
        return self.project

    def next_ticket(self) -> int:
        self._ticket_cursor += 1
        return self._ticket_cursor

    def record_payload(self, rec_type: str, rec_id: str) -> Optional[Dict[str, Any]]:
        """Return an editable copy of the selected board's latest live record."""
        rec = self._log.records.get((rec_type, rec_id))
        return copy.deepcopy(rec.inner) if rec and not rec.deleted else None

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
                    pad.pad_type, pad.hole_diameter, pad.polygon_rings,
                )
        for comp in proj.components.values():
            for pad in comp.pads:
                if pad.net_name.strip().upper() in locked:
                    snap[f"PAD:{comp.comp_id}:{pad.pad_id}"] = (
                        pad.net_name, pad.layer_id, round(pad.x, 4), round(pad.y, 4),
                        round(pad.width, 4), round(pad.height, 4), round(pad.angle, 4),
                        pad.pad_type, pad.hole_diameter, pad.polygon_rings,
                    )
        return snap

    def begin(self, label: str = "tx") -> TxCheckpoint:
        self.refresh(force=False)
        self._tx_counter += 1
        tx_id = f"{label}_{self._tx_counter:03d}"
        # Keep an isolated model, even if an operator mutates a live object in place.
        byte_offset = self.epcb2_path.stat().st_size
        self._tx_mem_snapshots[tx_id] = (self._disk_hash, byte_offset, self._log, self._log.materialize())
        # Keep snapshot cache bounded
        if len(self._tx_mem_snapshots) > 8:
            oldest = next(iter(self._tx_mem_snapshots))
            self._tx_mem_snapshots.pop(oldest, None)
        return TxCheckpoint(
            tx_id=tx_id,
            epcb2_path=str(self.epcb2_path),
            byte_offset=byte_offset,
            line_count=self._log.line_count,
            max_ticket=self._ticket_cursor,
            sha256_before=self._disk_hash,
            locked_snapshot=self._capture_lock_snapshot(self.project),
            locked_net_snapshot=self._capture_locked_net_snapshot(self.project),
            board_outline_snapshot=tuple((round(x, 4), round(y, 4)) for x, y in self.project.board_outline),
        )

    def append_records(self, records: List[Tuple[str, str, Optional[Dict[str, Any]]]]) -> List[str]:
        """Append (rec_type, rec_id, inner_dict_or_None) tuples to the .epcb2 log."""
        if not records:
            return []
        self.refresh(force=False)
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
        lines = [
            serialize_v3_record(kind, rid, self._ticket_cursor + i, inner)
            for i, (kind, rid, inner) in enumerate(records, 1)
        ]
        # Validate the entire batch first. Reuse the full parser's geometry and
        # metadata projection, including interdependent ATTR and PAD_NET records.
        log = self._log.append(lines)
        project = log.materialize()
        batch = [self._log.continuation_header, *lines] if self._log.continuation_header else lines
        payload = "|\n".join(batch).encode("utf-8")
        with self.epcb2_path.open("r+b") as f:
            offset = f.seek(0, 2)
            if offset:
                f.seek(max(0, offset - 3))
                tail = f.read()
                if not tail.endswith((b"\n", b"\r")):
                    # A deletion ends in "||" before the record delimiter.
                    delimiter = b"\n" if tail.endswith(b"|") and tail != b"}||" else b"|\n"
                    payload = delimiter + payload
            try:
                f.write(payload)
                f.flush()
            except OSError:
                f.truncate(offset)
                raise
        self._log, self.project = log, project
        self._ticket_cursor = log.max_ticket
        self._disk_hash = sha256_file(self.epcb2_path)
        self._disk_stamp = self._file_stamp()
        return lines

    def rollback(self, checkpoint: TxCheckpoint) -> None:
        """O(1) file truncation back to the exact pre-transaction byte offset."""
        if checkpoint.epcb2_path != str(self.epcb2_path):
            raise ValueError("Cannot roll back a checkpoint for a different PCB")
        mem = self._tx_mem_snapshots.get(checkpoint.tx_id)
        if mem and mem[:2] != (checkpoint.sha256_before, checkpoint.byte_offset):
            raise ValueError("Checkpoint does not match its stored revision")
        with self.epcb2_path.open("r+b") as f:
            if checkpoint.byte_offset < 0 or f.seek(0, 2) < checkpoint.byte_offset:
                raise ValueError("Checkpoint is beyond the current PCB log")
            if not mem or self._file_stamp() != self._disk_stamp:
                # Reopened, externally edited or evicted revisions need proof
                # that the original bytes still exist before we truncate.
                f.seek(0)
                if hashlib.sha256(f.read(checkpoint.byte_offset)).hexdigest() != checkpoint.sha256_before:
                    raise ValueError("PCB log no longer has this checkpoint's prefix")
            f.truncate(checkpoint.byte_offset)
        self._ticket_cursor = checkpoint.max_ticket
        self._tx_mem_snapshots = {
            key: snapshot for key, snapshot in self._tx_mem_snapshots.items()
            if snapshot[1] < checkpoint.byte_offset
        }
        if mem is not None:
            self._log, self.project = mem[2:]
            self._disk_hash = checkpoint.sha256_before
            self._disk_stamp = self._file_stamp()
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
