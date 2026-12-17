"""Reproduce frozen, no-memory board holdouts. See docs/HOLDOUT.md."""
from __future__ import annotations

import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

from physpcb.agent.ablation import _digest, compare_repeated
from physpcb.agent.evaluator import _fingerprint
from physpcb.agent.optimizer import _hashes
from physpcb.agent.seed_checkpoint import _SeedRun, write_atomic_text
from physpcb.parser import parse_epcb2
from physpcb.project_config import load_project_config
from physpcb.tx_engine import sha256_file


FROZEN = Path(__file__).resolve().parents[1] / "docs" / "holdout"
MODES = ("rules", "hybrid", "bayesian", "nsga2", "autonomous")
MEASURES = ("drop_mv", "temp_c", "changed_copper_mm2", "via_changes")


def fetch(pin, dst):
    """Publish a complete snapshot only after matching every frozen checkout hash."""
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dst.parent) as tmp:
        stage = Path(tmp) / "checkout"
        stage.mkdir()
        _download(pin, stage)
        stage.rename(dst)


def _download(pin, dst):
    base = f"https://raw.githubusercontent.com/{pin['repository']}/{pin['commit']}/"
    eol = pin.get("checkout_eol", "raw")
    if eol not in ("raw", "crlf"):
        raise ValueError("Unknown checkout_eol")
    for name, digest in pin["files"].items():
        target = (dst / name).resolve()
        if not target.is_relative_to(dst.resolve()) or target.exists():
            raise ValueError("Invalid upstream file path")
        with urlopen(base + quote(pin["subdir"] + "/" + name), timeout=60) as stream:
            data = stream.read()
        # These snapshots were frozen from Git for Windows checkouts. Require
        # pure LF upstream so the transformation is reversible, then hash it.
        if eol == "crlf":
            if b"\r" in data or b"\0" in data:
                raise ValueError(f"Expected LF text for {name}")
            data = data.replace(b"\n", b"\r\n")
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected bytes for {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def check_ports(board, cfg):
    """Require named, unique contacts on the specified rail and on the return."""
    spec = cfg.power_spec
    if not spec.loads:
        raise ValueError("Missing loads")
    locked = set(cfg.lock.locked_designators)
    pads = list(board.all_pads())
    measured = {}

    def contact(ref, net):
        d, n = ref.get("designator"), ref.get("pin")
        matches = [p for p in pads if p.designator == d and p.num == n]
        if not d or not n or d not in locked or len(matches) != 1 or matches[0].net_name != net:
            raise ValueError(f"Missing, ambiguous, unlocked or wrong-net contact {d}.{n}")
        p = matches[0]
        measured[f"{d}.{n}"] = [net, p.layer_id, round(p.x, 4), round(p.y, 4)]

    contact(dict(designator=spec.source_designator, pin=spec.source_pin), spec.net_name)
    contact(spec.source_return or {}, "GND")
    for load in spec.loads:
        amps = load.get("current_a")
        if type(amps) not in (int, float) or not math.isfinite(amps) or amps <= 0:
            raise ValueError("Missing or invalid positive load current")
        contact(load, spec.net_name)
        contact(load.get("return_pad") or {}, "GND")
    return measured


def preflight(src, pin, cfg):
    if cfg.optimization.exploration.get("experience"):
        raise ValueError("Holdout must not consume experience")
    if cfg.pcb_uuid != pin["pcb_uuid"] or _digest(_hashes(src)) != pin["project_sha256"]:
        raise ValueError("Board UUID or project fingerprint mismatch")
    board = parse_epcb2(src, pcb_uuid=cfg.pcb_uuid)
    if (Path(board.epcb2_path).resolve() != (src / pin["pcb_file"]).resolve()
            or sha256_file(board.epcb2_path) != pin["pcb_sha256"]):
        raise ValueError("Selected PCB file mismatch")
    if check_ports(board, cfg) != pin["pads"]:
        raise ValueError("Pad locations differ from audited source")
    settings = asdict(cfg)
    settings.pop("path")
    if _digest(settings) != pin["config_sha256"]:
        raise ValueError("Configuration differs from the frozen design")
    return board


def controls(board, cfg):
    """Exercise the same hard refusals as preflight, without modifying the input files."""
    spec = cfg.power_spec
    rejected = {}
    for reason, mutation in (
        ("source", replace(spec, source_designator=None)),
        ("loads", replace(spec, loads=[])),
        ("load_current", replace(spec, loads=[dict(spec.loads[0], current_a=None)])),
        ("return", replace(spec, source_return=None)),
    ):
        try:
            check_ports(board, replace(cfg, power_spec=mutation))
        except ValueError as exc:
            rejected[reason] = dict(error=str(exc), signed_off=False)
        else:
            raise ValueError(f"Unexpected acceptance of missing {reason}")
    return rejected


def audit_run(run, pin, seed, fingerprint, settings, corners):
    if (run["memory_sha256"] != [] or "experience_transfer" in run
            or run["signed_off"] is not False or run["official_drc"] != "not_requested"
            or run["search_seed"] != seed or run["pcb_uuid"] != pin["pcb_uuid"]
            or run["original_sha256"] != pin["pcb_sha256"]
            or run["project_sha256"] != pin["project_sha256"]
            or run["config_sha256"] != settings or run["benchmark_sha256"] != fingerprint):
        raise ValueError("Leaked experience or incorrect seed, source or configuration")
    arms = {a["mode"]: a for a in run["arms"]}
    if len(arms) != len(run["arms"]) or set(arms) != set(MODES):
        raise ValueError("Missing, repeated or unexpected method")
    rows = {}
    for mode, arm in arms.items():
        if (arm["provider"] is not None or arm.get("retrieved") or arm.get("llm_decisions")
                or arm.get("fallback_count") or arm["input_sha256"] != pin["pcb_sha256"]
                or not arm["comparable"] or arm["state"] != "COMPLETED"
                or [c["name"] for c in arm["corners"]] != corners):
            raise ValueError(f"{mode} did not complete the isolated offline protocol")
        verified = all(c["verified"] is True for c in arm["corners"])
        passed = arm["offline_passed"]
        if passed != (not arm["failed"]) or (passed and not verified):
            raise ValueError("Inconsistent gate outcome")
        state = "OFFLINE_PASS" if passed else "REJECTED" if verified else "PHYSICS_UNVERIFIED"
        worst = arm["worst"] if verified else {}
        changes = arm["disturbance"]
        rows[mode] = dict(
            seed=seed, state=state, failed=arm["failed"], output_sha256=arm["output_sha256"],
            selected=arm.get("selected"), drop_mv=worst.get("drop_mv"), temp_c=worst.get("temp_c"),
            changed_copper_mm2=changes["changed_copper_mm2"], via_changes=changes["via_changes"],
            errors=sorted({c["failure_code"] for c in arm["corners"] if c.get("failure_code")}),
            worst_dfm=max(c["dfm"] for c in arm["corners"]),
            worst_impedance_count=max(c["impedance"] for c in arm["corners"]),
            pdn_ratio=arm["pdn_ratio"],
        )
    return rows


def evaluate(name, src, out, manifest, resume, *, seed_workers=1):
    pin = manifest["boards"][name]
    cfg = load_project_config(src, FROZEN / f"{name}.json")
    board = preflight(src, pin, cfg)
    negative = controls(board, cfg)
    fingerprint = _fingerprint(src, False)
    seeds = manifest["seeds"]
    batch = compare_repeated(src, out, cfg, seeds=seeds, resume=resume, seed_workers=seed_workers)
    if not batch["complete"] or fingerprint != _fingerprint(src, False):
        raise ValueError("Incomplete batch or source changed during evaluation")
    preflight(src, pin, cfg)
    records = {mode: [] for mode in MODES}
    receipts = []
    for seed in seeds:
        saved = _SeedRun(out).reuse(seed)
        if saved is None:
            raise ValueError("Missing seed receipt")
        folder, run = saved
        effective = asdict(cfg)
        effective.pop("path")
        effective["optimization"]["exploration"]["seed"] = seed
        rows = audit_run(run, pin, seed, fingerprint, _digest(effective),
                         [c.name for c in cfg.optimization.corners])
        for mode, row in rows.items():
            records[mode].append(row)
        receipts.append(dict(seed=seed, ablation_sha256=sha256_file(folder / "ablation.json"),
                             receipt_sha256=sha256_file(out / f"seed-{seed}.receipt.json")))
    methods = {}
    for mode, rows in records.items():
        measured = {}
        for key in MEASURES:
            values = [r[key] for r in rows if r[key] is not None]
            measured[key] = median(values) if values else None
        passed = sum(r["state"] == "OFFLINE_PASS" for r in rows)
        methods[mode] = dict(passed=passed, n=len(seeds), pass_rate=passed / len(seeds),
                             median=measured, trials=rows)
    return dict(name=name, version=batch["version"], seeds=seeds, pcb_uuid=pin["pcb_uuid"],
                original_sha256=pin["pcb_sha256"], project_sha256=pin["project_sha256"],
                config_sha256=pin["config_sha256"], benchmark_sha256=fingerprint,
                memory_sha256=[], signed_off=False, official_drc="not_requested",
                rejected_controls=negative, receipts=receipts, methods=methods)


def main():
    manifest = json.loads((FROZEN / "manifest.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--sources", type=Path, help="Offline parent of pinned project directories")
    parser.add_argument("--board", choices=manifest["boards"], help="Evaluate a single holdout")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--seed-workers", type=int, choices=range(1, 9), default=1)
    args = parser.parse_args()
    root = args.out.resolve()
    for name in ([args.board] if args.board else manifest["boards"]):
        src = ((args.sources or root / "sources") / name).resolve()
        run_dir = root / f"run-{name}"
        if args.sources is None and not (args.resume and src.exists()):
            fetch(manifest["boards"][name], src)
        result = evaluate(name, src, run_dir, manifest, args.resume and run_dir.exists(),
                          seed_workers=args.seed_workers)
        write_atomic_text(root / f"{name}.result.json", json.dumps(
            result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        print(name, {k: v["passed"] for k, v in result["methods"].items()}, flush=True)


if __name__ == "__main__":
    main()
