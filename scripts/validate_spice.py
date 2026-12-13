"""Compare extracted PCB port impedances against independent ngspice AC decks.

Run python scripts/validate_spice.py. Set PHYSPCB_NGSPICE to a console
executable or put ngspice on PATH. Missing or invalid output is not a pass.
"""
from __future__ import annotations

import json
from itertools import combinations
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np

from physpcb.models import ComponentModel, PadModel, PcbProjectModel, PowerSpec, TrackModel
from physpcb.physics.pdn_revision import _assemble


# Reference geometry: 200 x 100 mil supply/return pair, C1 at x=50 mil.
# At 25 C the 8 mil x 35 um traces have R=rho*length/area, rho=1.7578766e-8.
# Freeze the two nominal self-inductances to 0.1 pH, independent of production changes.
_TRACE = {"a": (0.0031390653571428573, 0.7388e-9), "b": (0.009417196071428572, 3.0323e-9)}
_LIMIT_PCT = 0.001
_POINTS_PER_DECADE = 1000


def _find_ngspice():
    override = os.environ.get("PHYSPCB_NGSPICE")
    if override:
        return shutil.which(override)
    for name in ("ngspice_con", "ngspice"):
        for directory in (Path(sys.prefix) / "Library" / "bin", Path(sys.prefix) / "bin", None):
            exe = shutil.which(name, path=str(directory) if directory else None)
            if exe:
                return exe
    return None


def _board(mode):
    board = PcbProjectModel("", "", pcb_doc_uuid="pdn-reference")
    for ref, x in (("J1", 0), ("C1", 50), ("U1", 200)):
        component = ComponentModel(ref, ref, "100nF" if ref == "C1" else "", "", "", "", "0402",
                                   "", "", x, 50, 0, 1)
        component.pads = [PadModel(f"{ref}.{pin}", ref, ref, pin, net, 1, x, y, 10, 10)
                          for pin, net, y in (("1", "VDD", 0), ("2", "GND", 100))]
        board.components[ref] = component
    for net, y in (("VDD", 0), ("GND", 100)):
        board.tracks[net] = TrackModel(net, 1, net, 1, 0, y, 200, y, 8)
    model = dict(temperature_c=25.0, skin=False, proximity=False, mutual=mode == "coupled", loss_tangent=0.0)
    if mode == "derated":
        model["capacitors"] = {"C1": dict(
            part_number="SYNTHETIC-100N", capacitance_f=100e-9, esr_ohm=0.042, esl_nh=0.67,
            temperature_c=75.0, bias_curve=[[0, 1.0], [10, 0.4]],
            temperature_curve=[[25, 1.0], [125, 0.8]],
        )}
    spec = PowerSpec("VDD", nominal_voltage_v=5.0, source_pad_id="J1.1",
                     loads=[{"pad_id": "U1.1", "current_a": 1.0}], pdn_model=model)
    return board, spec


def _coupling_cards():
    # Integrate the Neumann kernel directly on a tensor-product grid. The
    # analytical parallel-filament primitive in the PCB solver is not used.
    xi, wi = np.polynomial.legendre.leggauss(96)
    radius = (8 * 25.4e-6 + 35e-6) / 2
    spans = []
    for side, y in (("p", 0), ("g", 100 * 25.4e-6)):
        for letter, start, end in (("a", 0, 50), ("b", 50, 200)):
            half = 0.5 * (end - start) * 25.4e-6
            spans.append(("L" + side + letter, start * 25.4e-6 + half * (xi + 1),
                          wi * half, y, _TRACE[letter][1]))
    cards = []
    for (first, x, w, y, l1), (second, u, v, z, l2) in combinations(spans, 2):
        distance = np.hypot(x[:, None] - u, max(abs(y - z), radius))
        m_h = 1e-7 * np.sum(np.outer(w, v) / distance)
        k = m_h / math.sqrt(l1 * l2)
        if not 0 < abs(k) < 1:
            raise ValueError("Invalid mutual coupling coefficient")
        cards.append(f"K{len(cards)} {first} {second} {k:.17g}")
    return cards


def _deck(mode):
    lines = ["PhysPCB 1 A differential AC port", "Iin gout pout AC 1",
             "Rvrm vin vreg 0.015", "Lvrm vreg 0 250n"]
    for side, nodes in (("p", ("vin", "pdec", "pout")), ("g", ("0", "gdec", "gout"))):
        for idx, (letter, (resistance, inductance)) in enumerate(_TRACE.items()):
            tag = side + letter
            lines += [f"R{tag} {nodes[idx]} x{tag} {resistance:.17g}",
                      f"L{tag} x{tag} {nodes[idx + 1]} {inductance:.17g}"]
    if mode == "coupled":
        lines.extend(_coupling_cards())
    # Synthetic C1 at 5 V/75 C: 100 nF x 0.7 x 0.9 = 63 nF.
    if mode == "derated":
        lines.extend(["Resr pdec e 0.042", "Lesl e c 0.67n", "C1 c gdec 63n"])
    else:
        lines.extend(["Resr pdec e 0.035", "Lesl e c 0.5n", "C1 c gdec 100n"])
    lines.extend([".control", "set numdgt=15", f"ac dec {_POINTS_PER_DECADE} 100k 100meg",
                  "let zport = mag(v(pout)-v(gout))", "wrdata port.dat zport", "quit", ".endc", ".end"])
    return "\n".join(lines) + "\n"


def _reference(exe, netlist):
    with TemporaryDirectory(prefix="physpcb-spice-") as folder:
        root = Path(folder)
        (root / "coupon.cir").write_text(netlist, encoding="ascii")
        proc = subprocess.run([exe, "-n", "-b", "coupon.cir"], cwd=root, capture_output=True, timeout=30)
        if proc.returncode or not (root / "port.dat").is_file():
            raise RuntimeError("ngspice failed to solve the AC reference")
        table = np.loadtxt(root / "port.dat")
    target = np.geomspace(1e5, 1e8, 3 * _POINTS_PER_DECADE + 1)
    if (table.shape != (len(target), 2) or not np.isfinite(table).all() or np.any(table[:, 1] <= 0)
            or not np.allclose(table[:, 0], target, rtol=1e-9, atol=0)):
        raise ValueError("Invalid ngspice frequency grid or port impedance")
    return table[:, 0], table[:, 1] * 1000.0


def _compare(mode, exe):
    solve, _ = _assemble(*_board(mode))
    deck = _deck(mode)
    hz, reference = _reference(exe, deck)
    actual = np.array([float(solve(f)[0]) for f in hz])
    if not np.isfinite(actual).all() or np.any(actual <= 0):
        raise ValueError("Invalid extracted PCB impedance")
    error_pct = np.abs(actual / reference - 1) * 100
    worst = int(error_pct.argmax())
    return dict(name=mode, points=len(hz), ok=bool(error_pct[worst] <= _LIMIT_PCT),
                tolerance_pct=_LIMIT_PCT, max_relative_error_pct=float(error_pct[worst]),
                worst_frequency_hz=float(hz[worst]), reference_peak_mohm=float(reference.max()),
                actual_peak_mohm=float(actual.max()), reference_peak_hz=float(hz[reference.argmax()]),
                actual_peak_hz=float(hz[actual.argmax()]), netlist=deck)


def run_validation():
    result = dict(ok=False, solver="ngspice", solver_version=None, available=False, cases=[],
                  scope="Synthetic AC port impedance magnitude, 100 kHz to 100 MHz. "
                        "Constant trace R, no proximity or dielectric losses. "
                        "Coupled case uses independent Neumann quadrature for six mutual terms.")
    exe = _find_ngspice()
    if not exe:
        result["reason"] = "Install ngspice or set PHYSPCB_NGSPICE to its console executable"
        return result
    try:
        version = subprocess.run([exe, "--version"], capture_output=True, timeout=10, check=True)
        match = re.search(rb"\bngspice-([0-9.]+)", version.stdout + version.stderr, re.I)
        if not match:
            raise ValueError("Unexpected ngspice version response")
        result.update(available=True, solver_version=match.group(1).decode("ascii"))
        for mode in ("nominal", "derated", "coupled"):
            result["cases"].append(_compare(mode, exe))
        result["ok"] = all(c["ok"] for c in result["cases"])
    except (OSError, RuntimeError, ValueError, ArithmeticError, subprocess.SubprocessError) as exc:
        result["reason"] = str(exc)
    return result


if __name__ == "__main__":
    validation = run_validation()
    print(json.dumps(validation, indent=2, allow_nan=False))
    sys.exit(0 if validation["ok"] else 1)
