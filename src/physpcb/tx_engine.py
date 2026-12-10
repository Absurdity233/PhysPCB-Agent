"""Append-Only V3 Hardware Transaction Engine for EasyEDA Pro (.epcb2).

Leverages EasyEDA Pro V3 eventual-consistency append-only log format:
- Begin transaction records file byte offset, line count, max_ticket, SHA-256,
  and a mechanical lock snapshot of immutable components/mounting holes.
- Mutations append schema-compliant V3 JSON lines with strictly increasing tickets.
- Rollback truncates the file back to byte_offset in O(1) time with zero residue.
"""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from physpcb.models import (
    MIL_TO_MM,
    ConstraintLock,
    PcbProjectModel,
    TxCheckpoint,
)
from physpcb.parser import parse_epcb2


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

    def __init__(self, project_dir: str | Path, lock: Optional[ConstraintLock] = None) -> None:
        self.project_dir = Path(project_dir).resolve()
        self.project = parse_epcb2(self.project_dir)
        self.epcb2_path = Path(self.project.epcb2_path)
        self.lock = lock or ConstraintLock()
        self._ticket_cursor = self.project.max_ticket
        self._tx_counter = 0

    @classmethod
    def create_sandbox(
        cls,
        src_project_dir: str | Path,
        sandbox_dir: str | Path,
        lock: Optional[ConstraintLock] = None,
    ) -> "HardwareTransactionManager":
        src = Path(src_project_dir).resolve()
        dst = Path(sandbox_dir).resolve()
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        # JLCEDA Pro requires the .eprj3 manifest stem to match its parent folder name
        eprj3_files = sorted(dst.glob("*.eprj3"))
        if eprj3_files and eprj3_files[0].stem != dst.name:
            eprj3_files[0].rename(dst / f"{dst.name}.eprj3")
        return cls(dst, lock=lock)

    def refresh(self) -> PcbProjectModel:
        self.project = parse_epcb2(self.epcb2_path)
        self._ticket_cursor = max(self._ticket_cursor, self.project.max_ticket)
        return self.project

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

    def begin(self, label: str = "tx") -> TxCheckpoint:
        self.refresh()
        self._tx_counter += 1
        raw_bytes = self.epcb2_path.read_bytes()
        line_count = raw_bytes.count(b"\n")
        return TxCheckpoint(
            tx_id=f"{label}_{self._tx_counter:03d}",
            epcb2_path=str(self.epcb2_path),
            byte_offset=len(raw_bytes),
            line_count=line_count,
            max_ticket=self._ticket_cursor,
            sha256_before=sha256_file(self.epcb2_path),
            locked_snapshot=self._capture_lock_snapshot(self.project),
        )

    def append_records(self, records: List[Tuple[str, str, Optional[Dict[str, Any]]]]) -> List[str]:
        """Append (rec_type, rec_id, inner_dict_or_None) tuples to the .epcb2 log."""
        if not records:
            return []
        lines: List[str] = []
        for rec_type, rec_id, inner in records:
            ticket = self.next_ticket()
            lines.append(serialize_v3_record(rec_type, rec_id, ticket, inner))

        existing = self.epcb2_path.read_bytes()
        if not existing:
            prefix = b""
        elif existing.endswith(b"|\n") or existing.endswith(b"|\r\n"):
            prefix = b""
        elif existing.endswith(b"\n"):
            prefix = b""
        else:
            prefix = b"|\n"
        payload = ("|\n".join(lines)).encode("utf-8")
        with open(self.epcb2_path, "ab") as f:
            f.write(prefix + payload)
        self.refresh()
        return lines

    def rollback(self, checkpoint: TxCheckpoint) -> None:
        """O(1) file truncation back to the exact pre-transaction byte offset."""
        with open(self.epcb2_path, "r+b") as f:
            f.truncate(checkpoint.byte_offset)
        self._ticket_cursor = checkpoint.max_ticket
        self.refresh()

    def verify_lock_integrity(self, checkpoint: TxCheckpoint) -> Tuple[bool, float, List[str]]:
        """Verify zero mechanical displacement on locked components/mounting holes."""
        self.refresh()
        current_snap = self._capture_lock_snapshot(self.project)
        max_disp_mil = 0.0
        violations: List[str] = []
        for key, (ox, oy, oang) in checkpoint.locked_snapshot.items():
            if key not in current_snap:
                violations.append(f"Locked entity removed: {key}")
                max_disp_mil = max(max_disp_mil, 9999.0)
                continue
            nx, ny, nang = current_snap[key]
            dist = math.hypot(nx - ox, ny - oy)
            ang_diff = abs((nang - oang) % 360.0)
            max_disp_mil = max(max_disp_mil, dist)
            if dist > self.lock.max_allowed_displacement_mil or ang_diff > 0.01:
                violations.append(
                    f"Locked entity {key} displaced by {dist * MIL_TO_MM:.4f} mm / {ang_diff:.2f} deg"
                )
        return (len(violations) == 0, round(max_disp_mil * MIL_TO_MM, 5), violations)
