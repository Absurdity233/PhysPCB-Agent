"""Tests for 20-check analytical/EM/3D self-test, 9-fault mutation self-proof, and tamper-evident signoff certificates."""

from __future__ import annotations

import json
from pathlib import Path

from physpcb.agent.runtime import run_healing_loop
from physpcb.certificate import verify_signoff_certificate, write_signoff_certificate
from physpcb.models import ConstraintLock, PowerSpec
from physpcb.selftest import run_full_selftest

ROOT = Path(__file__).resolve().parent.parent


def test_analytical_and_5_mutation_self_proof_all_pass() -> None:
    res = run_full_selftest(ROOT / "tests" / "fixtures" / "official_example")
    assert res["total"] == 20
    assert res["passed"] == 20, f"Selftest failures: {[c for c in res['checks'] if not c['passed']]}"
    assert res["ok"] is True


def test_signoff_certificate_integrity_and_tamper_detection(tmp_path: Path) -> None:
    src = ROOT / "cases" / "case1_power_pour_neck" / "project"
    spec = PowerSpec(
        net_name="VBUS_PWR",
        source_xy=(150.0, 860.0),
        loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}],
        max_drop_mv=60.0,
        max_temp_rise_c=30.0,
        nominal_voltage_v=12.0,
    )
    out_sb = tmp_path / "healed_sb"
    res = run_healing_loop(src, out_sb, spec, lock=ConstraintLock(locked_designators=["C1"]), validate_v3_format=False)
    cert_path = write_signoff_certificate(res, tmp_path / "signoff-certificate.json", profile_name="power_strict")

    # 1. Valid certificate + matching output .epcb2 file passes verification
    epcb_after = out_sb / "pcb" / "PCB1.epcb2"
    v_ok = verify_signoff_certificate(cert_path, epcb_after)
    assert v_ok["valid"] is True
    assert v_ok["digest_valid"] is True
    assert v_ok["file_hash_valid"] is True

    # 2. Tampering even 1 field in certificate must fail digest check
    tampered = json.loads(cert_path.read_text(encoding="utf-8"))
    tampered["verdict"] = "FAKE_PASSED"
    tampered_path = tmp_path / "tampered-cert.json"
    tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    v_bad = verify_signoff_certificate(tampered_path, epcb_after)
    assert v_bad["valid"] is False
    assert v_bad["digest_valid"] is False
