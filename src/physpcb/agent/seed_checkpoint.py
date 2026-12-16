"""File-bound checkpoints for completed offline ablation seeds."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from physpcb.tx_engine import sha256_file


def write_atomic_text(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _save(path: Path, data: dict) -> None:
    write_atomic_text(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def _read(path: Path) -> dict:
    if path.resolve() != path:
        raise ValueError("Checkpoint paths cannot use links")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid checkpoint document")
    return data


def _tree_digest(folder: Path) -> str:
    digest = sha256()
    for path in sorted(folder.rglob("*")):
        if path.resolve() != path:
            raise ValueError("Seed snapshots cannot contain links")
        if path.is_file():
            digest.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
            digest.update(bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()


class _SeedRun:
    def __init__(self, out: Path) -> None:
        self.out = out

    def reuse(self, seed: int) -> tuple[Path, dict] | None:
        receipt = self.out / f"seed-{seed}.receipt.json"
        if not receipt.exists() and not receipt.is_symlink():
            return None
        data = _read(receipt)
        name = data.get("directory")
        if not isinstance(name, str) or name not in self._names(seed):
            raise ValueError(f"Invalid seed {seed} checkpoint directory")
        folder = self.out / name
        if folder.resolve() != folder or not folder.is_dir():
            raise ValueError(f"Seed {seed} checkpoint directory is missing")
        if _tree_digest(folder) != data.get("sha256"):
            raise ValueError(f"Seed {seed} checkpoint files changed")
        result = _read(folder / "ablation.json")
        if result.get("complete") is not True:
            raise ValueError(f"Seed {seed} checkpoint did not complete")
        return folder, result

    @staticmethod
    def _names(seed: int):
        return [f"seed-{seed}", *(f"seed-{seed}-retry-{n}" for n in range(1, 100))]

    def new_dir(self, seed: int) -> Path:
        for name in self._names(seed):
            folder = self.out / name
            if not folder.exists() and not folder.is_symlink():
                return folder
        raise ValueError(f"No free run directory for seed {seed}")

    def complete(self, seed: int, run_dir: Path, result: dict) -> None:
        if (run_dir.parent != self.out or run_dir.name not in self._names(seed)
                or run_dir.resolve() != run_dir):
            raise ValueError("Invalid seed output directory")
        if result.get("complete") is not True or _read(run_dir / "ablation.json") != result:
            raise ValueError(f"Seed {seed} report differs from completed result")
        _save(self.out / f"seed-{seed}.receipt.json",
              {"directory": run_dir.name, "sha256": _tree_digest(run_dir)})


@contextmanager
def open_seed_run(out: Path, manifest: dict, *, resume: bool):
    if resume:
        if not out.is_dir():
            raise ValueError("Resume requires a previous paired seed directory")
    else:
        out.mkdir(parents=True, exist_ok=False)
    lock = out / ".seed-run.lock"
    if lock.resolve() != lock:
        raise ValueError("Seed run lock cannot use links")
    with lock.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("Another process is using the paired seed directory") from exc
        path = out / "seed-run.json"
        if resume:
            if _read(path) != manifest:
                raise ValueError("Paired seed manifest differs from the requested run")
        else:
            _save(path, manifest)
        yield _SeedRun(out)
