"""Persist a frozen candidate pool, never an approval or a live editor session."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import sys

from physpcb import __version__
from physpcb.agent.seed_checkpoint import write_atomic_text
from physpcb.project_config import _unique_object
from physpcb.tx_engine import sha256_file


FILENAME = "delivery-checkpoint.json"
SEARCH_FILENAME = "search-checkpoint.json"


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def solver_digest():
    """The Python sources and numerical libraries must still match the search."""
    root = Path(__file__).resolve().parents[1]
    files = {p.relative_to(root).as_posix(): sha256_file(p) for p in root.rglob("*.py")}
    return _digest(dict(files=files, python=list(sys.version_info[:3]),
                        packages={p: version(p) for p in ("numpy", "scipy", "shapely")}))


def settings(config):
    result = asdict(config)
    result.pop("path")
    return json.loads(json.dumps(result, allow_nan=False))


def check_replay(saved, replayed):
    """Compare serialized quantities, including tuples which JSON represents as lists."""
    for key in ("eligible", "corners", "objectives", "topology_preserved", "uncertainty",
                "pdn_required", "pdn_verified", "design_limits", "disturbance"):
        if json.loads(json.dumps(replayed.get(key), allow_nan=False)) != saved.get(key):
            raise ValueError(f"Independent replay differs from candidate {saved['id']}: {key}")


def save(out, *, source_files, original_sha256, requested_config, config, autonomous,
         solver_sha256, rows, rounds, exploration, resumed_from=None, search_state=None):
    """Publish before the first delivery attempt, including before selection callbacks."""
    body = dict(schema=1, version=__version__, solver_sha256=solver_sha256,
                pcb_uuid=config.pcb_uuid, original_sha256=original_sha256, source_files=source_files,
                requested_config_sha256=_digest(requested_config), config=settings(config),
                autonomous=autonomous, candidates=rows, search_rounds=rounds, exploration=exploration)
    if search_state is not None:
        body["search_state"] = search_state
    # JSON normalizes tuples and numeric mapping keys. Hash the recorded representation.
    payload = json.loads(json.dumps(body, allow_nan=False))
    payload["content_sha256"] = _digest(payload)
    path = out / (SEARCH_FILENAME if search_state is not None else FILENAME)
    write_atomic_text(path, json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                       indent=None if search_state is not None else 2) + "\n")
    return dict(file=path.name, sha256=sha256_file(path), resumed_from_sha256=resumed_from,
                search_reused=resumed_from is not None)


@dataclass
class FrozenPool:
    filename = FILENAME
    path: Path
    digest: str
    data: dict

    @classmethod
    def load(cls, location, *, expected_digest, src, out, source_files, config, solver_sha256):
        root = Path(location)
        path = root / cls.filename if root.is_dir() else root
        if path.is_symlink() or path.name != cls.filename or not path.is_file():
            raise ValueError(f"Expected {cls.filename}")
        path = path.resolve()
        for other in (src, out):
            if other.is_relative_to(path.parent) or path.parent.is_relative_to(other):
                raise ValueError("Delivery checkpoint, original project and new output must be separate")
        raw = path.read_bytes()
        digest = sha256(raw).hexdigest()
        if expected_digest is not None and (not isinstance(expected_digest, str) or digest != expected_digest.lower()):
            raise ValueError("Delivery checkpoint SHA-256 mismatch")
        body = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(body, dict):
            raise ValueError("Invalid delivery checkpoint")
        recorded_digest = body.pop("content_sha256", None)
        if recorded_digest != _digest(body):
            raise ValueError("Delivery checkpoint content changed")
        if ("search_state" in body) != (cls.filename == SEARCH_FILENAME):
            raise ValueError("Wrong checkpoint type")
        if body.get("schema") != 1 or body.get("version") != __version__ or body.get("solver_sha256") != solver_sha256:
            raise ValueError("Delivery checkpoint version or solver changed")
        if body.get("source_files") != source_files:
            raise ValueError("Source project changed since search")
        if (body.get("pcb_uuid") != config.pcb_uuid
                or body.get("requested_config_sha256") != _digest(settings(config))):
            raise ValueError("PCB UUID or project configuration changed since search")
        rows = body.get("candidates")
        if (type(body.get("autonomous")) is not bool or not isinstance(rows, list) or not rows
                or not isinstance(body.get("search_rounds"), list)
                or not isinstance(body.get("config"), dict)
                or not isinstance(body["config"].get("optimization"), dict)
                or not isinstance(body["config"]["optimization"].get("exploration"), dict)
                or not all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in rows)
                or rows[0]["id"] != "original" or rows[0].get("sha256") != body.get("original_sha256")
                or any(not re.fullmatch(r"c[0-9]{2,6}", r["id"]) for r in rows[1:])
                or len({r["id"] for r in rows}) != len(rows)):
            raise ValueError("Invalid delivery candidate list")
        frozen = cls(path, digest, body)
        frozen.verify_files()
        return frozen

    def restore_settings(self, config):
        """Freeze search-only priors without reading the current, possibly newer, memory."""
        recorded = self.data["config"]
        priors = recorded["optimization"]["exploration"].get("experience")
        if priors is not None:
            search = dict(config.optimization.exploration, experience=priors)
            config = replace(config, optimization=replace(config.optimization, exploration=search))
        if settings(config) != recorded:
            raise ValueError("Effective project configuration changed since search")
        return config

    def folder(self, row):
        # All paths are derived from validated IDs, never read from a report.
        if row["id"] == "original":
            return self.path.parent / "original"
        sub = "repour_inputs" if row.get("retry_repour") else "candidates"
        return self.path.parent / sub / row["id"]

    def verify_files(self):
        from physpcb.agent.optimizer import _hashes

        if sha256_file(self.path) != self.digest:
            raise ValueError("Delivery checkpoint changed during verification")
        for row in self.data["candidates"]:
            files = self.data["source_files"] if row["id"] == "original" else row.get("files")
            if not files and not (row.get("eligible") or row.get("retry_repour")):
                continue  # rolled-back operation or no materialized candidate
            folder = self.folder(row)
            if not files or folder.resolve() != folder or not folder.is_dir() or _hashes(folder) != files:
                raise ValueError(f"Frozen candidate {row['id']} changed or missing")

    def restore(self, out, config, checkpoint):
        """Materialize a new pool, so the editor never mutates the previous run."""
        from physpcb.agent.optimizer import _hashes, _require_locks, _sandbox

        for row in self.data["candidates"][1:]:
            if not row.get("files"):
                continue
            copy = _sandbox(self.folder(row), out / "candidates" / row["id"], config)
            _require_locks(copy, checkpoint)
            if (copy.project.pcb_doc_uuid != config.pcb_uuid or sha256_file(copy.epcb2_path) != row["sha256"]
                    or _hashes(copy.project_dir) != row["files"]):
                raise ValueError(f"Restored candidate {row['id']} differs from checkpoint")
