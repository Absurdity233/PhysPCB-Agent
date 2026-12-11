"""Analytical Physics Self-Test & Mutation Self-Proof Engine (`physpcb selftest`).

Inspired by formal hardware verification best practices:
1. Analytical Self-Test (zero external project required): verifies numerical accuracy
   of our 1D resistance, 2D continuous pour FDM PDE, Hammerstad-Jensen impedance
   forward/inverse synthesis, and IPC-2152 formulas against exact closed-form physics.
2. Mutation Self-Proof (5 fault injections): injects deliberate physical defects into
   a clean baseline board and proves every single engine catches 100% of mutations
   (zero silent false-greens) and heals all feasible mutations back to green.
"""

from __future__ import annotations

import math
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List

from physpcb.agent.runtime import analyze_project, run_healing_loop
from physpcb.diff_visual import build_onion_skin_diff
from physpcb.models import (
    LAYER_BOTTOM,
    LAYER_TOP,
    LAYER_TOP_SILK,
    ConstraintLock,
    PcbProjectModel,
    PourModel,
    PowerSpec,
    TrackModel,
)
from physpcb.operators import op_push_shove_corridor
from physpcb.physics.crosstalk_si import (
    analyze_crosstalk_si,
    compute_crosstalk_pair,
    odd_even_mode_impedances,
    skin_depth_um,
)
from physpcb.physics.dfm_geom import analyze_dfm_geometry
from physpcb.physics.field_2d_em import solve_2d_cross_section_impedance
from physpcb.physics.impedance import (
    JLCPCB_STACKUPS,
    analyze_etch_tolerance,
    cpwg_z0_ohm,
    diff_microstrip_zdiff_ohm,
    microstrip_z0_ohm,
    solve_target_width_mil,
    stripline_z0_ohm,
)
from physpcb.physics.ir_drop import (
    OZ_TO_M,
    RHO_CU_20C,
    ipc_min_width_mil,
    ipc_temp_rise_c,
    track_resistance_ohm,
)
from physpcb.physics.loop_return import analyze_loop_and_return
from physpcb.physics.pdn_peec import grover_trace_inductance_nh, solve_pdn_rlc_sweep
from physpcb.physics.pour_fdm import solve_pour_fdm_2d
from physpcb.tx_engine import HardwareTransactionManager, make_line_payload, make_via_payload, sha256_file


@dataclass
class SelfTestCheck:
    check_id: str
    category: str  # "ANALYTICAL" | "MUTATION_PROOF"
    name: str
    passed: bool
    measured: str
    expected: str
    residual: str


def run_analytical_checks() -> List[SelfTestCheck]:
    """Verify numerical physics kernels against closed-form analytical solutions."""
    checks: List[SelfTestCheck] = []

    # 1. Analytical trace resistance at 20C: L=1000mil, W=10mil, 1oz => R = rho * (1000/10) / 35um
    r_exact = RHO_CU_20C * (1000.0 / 10.0) / (1.0 * OZ_TO_M)
    r_calc = track_resistance_ohm(1000.0, 10.0, copper_oz=1.0, temp_c=20.0)
    err_pct = abs(r_calc - r_exact) / r_exact * 100.0
    checks.append(
        SelfTestCheck(
            check_id="ANA_01",
            category="ANALYTICAL",
            name="1oz 铜箔方块电阻解析解校核 (L/W=100)",
            passed=err_pct < 0.05,
            measured=f"{r_calc:.6f} Ω",
            expected=f"{r_exact:.6f} Ω",
            residual=f"{err_pct:.4f}%",
        )
    )

    # 2. IPC-2152 forward/inverse roundtrip consistency (I=4.0A, dT=25C, 1oz)
    w_req = ipc_min_width_mil(4.0, 25.0, copper_oz=1.0, external=True)
    dt_back = ipc_temp_rise_c(4.0, w_req, copper_oz=1.0, external=True)
    dt_err = abs(dt_back - 25.0)
    checks.append(
        SelfTestCheck(
            check_id="ANA_02",
            category="ANALYTICAL",
            name="IPC-2152 载流温升正反解闭环 (4.0A / +25°C)",
            passed=dt_err < 0.05,
            measured=f"+{dt_back:.3f} °C (W={w_req:.2f} mil)",
            expected="+25.000 °C",
            residual=f"{dt_err:.4f} °C",
        )
    )

    # 3. 2D FDM rectangular copper strip vs analytical sheet resistance R_sheet * (L_eff / W)
    # Strip 800mil x 200mil (4 squares -> ~1.97 mOhm), 10A across x=100..700 (600/200 = 3 squares -> ~1.48 mOhm -> ~14.8 mV)
    synthetic = PcbProjectModel(
        project_dir="synthetic",
        epcb2_path="synthetic.epcb2",
        copper_oz=1.0,
        board_outline=[(0.0, 300.0), (900.0, 300.0), (900.0, 0.0), (0.0, 0.0), (0.0, 300.0)],
        pours={
            "p1": PourModel(
                pour_id="p1",
                net_name="TEST_STRIP",
                layer_id=LAYER_TOP,
                name="TEST_STRIP",
                filled_polygons=[[(50.0, 50.0), (850.0, 50.0), (850.0, 250.0), (50.0, 250.0), (50.0, 50.0)]],
            )
        },
    )
    fdm = solve_pour_fdm_2d(
        synthetic,
        net_name="TEST_STRIP",
        source_xy=(100.0, 150.0),
        loads=[{"xy": (700.0, 150.0), "current_a": 10.0}],
        copper_oz=1.0,
    )
    # Distributed circular pad contact (~42mil radius) yields effective spreading drop ~13-22 mV at 10A
    fdm_ok = fdm is not None and 10.0 <= fdm.max_drop_mv <= 25.0 and fdm.active_cells >= 400
    checks.append(
        SelfTestCheck(
            check_id="ANA_03",
            category="ANALYTICAL",
            name="2D 覆铜 FDM 拉普拉斯电势场量级自证 (800×200mil, 10A)",
            passed=fdm_ok,
            measured=f"{fdm.max_drop_mv:.2f} mV ({fdm.active_cells} cells)" if fdm else "None",
            expected="10.0 ~ 25.0 mV (理论 3 方阻 ~14.8 mV + 焊盘扩展阻)",
            residual=f"J_peak={fdm.peak_current_density_a_mm2:.1f} A/mm²" if fdm else "N/A",
        )
    )

    # 4. Hammerstad-Jensen 50-ohm single-ended synthesis on JLC04161H-3313
    s3313 = JLCPCB_STACKUPS["JLC04161H-3313"]
    w50 = solve_target_width_mil(50.0, s3313, mode="SINGLE")
    z50 = microstrip_z0_ohm(w50, s3313.h_mil, s3313.er, s3313.t_mil)
    checks.append(
        SelfTestCheck(
            check_id="ANA_04",
            category="ANALYTICAL",
            name="嘉立创 JLC04161H-3313 50Ω 单端阻抗正反解",
            passed=abs(z50 - 50.0) < 0.25,
            measured=f"{z50:.2f} Ω (W={w50:.2f} mil)",
            expected="50.00 ± 0.25 Ω",
            residual=f"{z50 - 50.0:+.2f} Ω",
        )
    )

    # 5. Fixed-pitch self-consistent USB 90-ohm differential synthesis on JLC04161H-7628 (pitch=16mil)
    s7628 = JLCPCB_STACKUPS["JLC04161H-7628"]
    w90 = solve_target_width_mil(90.0, s7628, mode="DIFF", fixed_pitch_mil=16.0, min_gap_mil=5.2)
    s90 = 16.0 - w90
    z90 = diff_microstrip_zdiff_ohm(w90, s90, s7628.h_mil, s7628.er, s7628.t_mil)
    checks.append(
        SelfTestCheck(
            check_id="ANA_05",
            category="ANALYTICAL",
            name="嘉立创 JLC04161H-7628 固定中心距 USB 90Ω 差分自洽解",
            passed=abs(z90 - 90.0) < 0.5 and s90 >= 5.2,
            measured=f"{z90:.2f} Ω (W={w90:.2f}, S={s90:.2f} mil)",
            expected="90.00 ± 0.50 Ω & S ≥ 5.2 mil",
            residual=f"{z90 - 90.0:+.2f} Ω",
        )
    )

    # 6. Inner-layer stripline 50-ohm synthesis on 6-layer JLC06161H-3313 (IPC-2141 / Cohn)
    s6l = JLCPCB_STACKUPS["JLC06161H-3313"]
    ws50 = solve_target_width_mil(50.0, s6l, mode="SINGLE", topology="STRIPLINE")
    zs50 = stripline_z0_ohm(ws50, s6l.b_mil, s6l.er, s6l.t_inner_mil)
    checks.append(
        SelfTestCheck(
            check_id="ANA_06",
            category="ANALYTICAL",
            name="嘉立创 6 层板 JLC06161H-3313 内层带状线 50Ω 正反解",
            passed=abs(zs50 - 50.0) < 0.25,
            measured=f"{zs50:.2f} Ω (W={ws50:.2f} mil, b={s6l.stripline_b_mm}mm)",
            expected="50.00 ± 0.25 Ω",
            residual=f"{zs50 - 50.0:+.2f} Ω",
        )
    )

    # 7. PEEC Grover rectangular bar self-inductance + 2-cap PDN parallel anti-resonance analytical peak
    l_bar_nh = grover_trace_inductance_nh(500.0, 10.0, 1.378)
    c1, l1, r1 = 10e-6, 2.0e-9, 0.015
    c2, l2, r2 = 100e-9, 1.0e-9, 0.025
    c_ser = (c1 * c2) / (c1 + c2)
    f_anti_exact_mhz = 1.0 / (2.0 * math.pi * math.sqrt((l1 + l2) * c_ser)) * 1e-6
    freqs_pdn, z_pdn = solve_pdn_rlc_sweep([(c1, r1, l1), (c2, r2, l2)], f_start_hz=1e6, f_stop_hz=4e7, n_points=500)
    mask_pdn = (freqs_pdn >= 3e6) & (freqs_pdn <= 2.5e7)
    f_peak_mhz = float(freqs_pdn[mask_pdn][int(z_pdn[mask_pdn].argmax())]) * 1e-6
    anti_err_pct = abs(f_peak_mhz - f_anti_exact_mhz) / f_anti_exact_mhz * 100.0
    checks.append(
        SelfTestCheck(
            check_id="ANA_07",
            category="ANALYTICAL",
            name="PEEC 矩形走线电感与双电容 PDN 反谐振峰值解析校核",
            passed=(12.0 <= l_bar_nh <= 13.5) and (anti_err_pct < 3.0),
            measured=f"L={l_bar_nh:.2f} nH, f_anti={f_peak_mhz:.2f} MHz",
            expected=f"L∈[12.0,13.5] nH, f_anti={f_anti_exact_mhz:.2f} MHz (±3%)",
            residual=f"{anti_err_pct:.2f}%",
        )
    )

    # 8. Copper skin depth @ 100MHz & odd/even-mode coupled microstrip reciprocity + 3H crosstalk suppression
    delta_100m = skin_depth_um(1e8)
    delta_exact = math.sqrt(RHO_CU_20C / (math.pi * 1e8 * 4.0 * math.pi * 1e-7)) * 1e6
    z0_ms = microstrip_z0_ohm(8.0, s7628.h_mil, s7628.er, s7628.t_mil)
    z_odd, z_even = odd_even_mode_impedances(8.0, 6.0, s7628)
    recip_err_pct = abs(math.sqrt(z_odd * z_even) - z0_ms) / z0_ms * 100.0
    _, next_tight_db, _, _ = compute_crosstalk_pair(8.0, 5.0, 400.0, s7628)
    _, next_3h_db, _, _ = compute_crosstalk_pair(8.0, 25.0, 400.0, s7628)
    checks.append(
        SelfTestCheck(
            check_id="ANA_08",
            category="ANALYTICAL",
            name="100MHz 趋肤深度、奇偶模互易与 3H 串扰抑制解析校核",
            passed=(abs(delta_100m - delta_exact) < 0.05) and (recip_err_pct < 0.5) and (next_tight_db > -24.0) and (next_3h_db < -35.0) and (next_tight_db - next_3h_db > 15.0),
            measured=f"δ={delta_100m:.3f}μm, NEXT(5mil)={next_tight_db:.1f}dB → NEXT(25mil)={next_3h_db:.1f}dB",
            expected=f"δ={delta_exact:.3f}μm, √(Ze·Zo)=Z0, 3H 串扰抑制 > 15dB",
            residual=f"recip_err={recip_err_pct:.3f}%, Δ={next_3h_db - next_tight_db:.1f}dB",
        )
    )

    # 9. First-principles 2D cross-section Laplace FVM field solver cross-check (50R microstrip + 90R odd/even diff)
    w50_7628 = solve_target_width_mil(50.0, s7628, mode="SINGLE")
    f_ms = solve_2d_cross_section_impedance(
        structure="MICROSTRIP", w_mil=w50_7628, h_mil=s7628.h_mil, er=s7628.er, t_mil=s7628.t_mil, render_svg=False
    )
    w90_7628 = solve_target_width_mil(90.0, s7628, mode="DIFF", spacing_mil=6.0)
    f_diff = solve_2d_cross_section_impedance(
        structure="MICROSTRIP_DIFF", w_mil=w90_7628, h_mil=s7628.h_mil, er=s7628.er, t_mil=s7628.t_mil, spacing_or_gap_mil=6.0, render_svg=False
    )
    checks.append(
        SelfTestCheck(
            check_id="ANA_09",
            category="ANALYTICAL",
            name="第一性原理 2D 截面静电场 FVM 交叉校验 (50Ω微带 + 90Ω奇偶模差分)",
            passed=(abs(f_ms.cross_check_err_pct) < 3.5) and (abs(f_diff.cross_check_err_pct) < 4.0),
            measured=f"MS={f_ms.z0_or_zdiff_ohm:.2f}Ω ({f_ms.cross_check_err_pct:+.2f}%), Diff={f_diff.z0_or_zdiff_ohm:.2f}Ω ({f_diff.cross_check_err_pct:+.2f}%)",
            expected="独立 2D 拉普拉斯数值场解与解析公式误差均 < 4.0%",
            residual=f"max_err={max(abs(f_ms.cross_check_err_pct), abs(f_diff.cross_check_err_pct)):.2f}%",
        )
    )

    # 10. CPWG elliptic-integral synthesis + 2D field cross-check + JLCPCB ±0.02mm etch tolerance budget
    w_cpwg = solve_target_width_mil(50.0, s7628, mode="SINGLE", topology="CPWG", spacing_mil=8.0)
    f_cpwg = solve_2d_cross_section_impedance(
        structure="CPWG", w_mil=w_cpwg, h_mil=s7628.h_mil, er=s7628.er, t_mil=s7628.t_mil, spacing_or_gap_mil=8.0, render_svg=False
    )
    etch_50 = analyze_etch_tolerance(w50_7628, s7628, mode="SINGLE", topology="MICROSTRIP")
    checks.append(
        SelfTestCheck(
            check_id="ANA_10",
            category="ANALYTICAL",
            name="CPWG 椭圆积分与 2D 场解校验 + 嘉立创 ±0.02mm 蚀刻公差预算",
            passed=(abs(f_cpwg.cross_check_err_pct) < 4.0) and etch_50.manufacturable and (1.5 <= etch_50.delta_z_pct <= 6.0) and (len(JLCPCB_STACKUPS) >= 16),
            measured=f"CPWG={f_cpwg.z0_or_zdiff_ohm:.2f}Ω ({f_cpwg.cross_check_err_pct:+.2f}%), 蚀刻±0.02mm→±{etch_50.delta_z_pct:.2f}% ({len(JLCPCB_STACKUPS)}叠层)",
            expected="CPWG 场解误差 < 4% 且 7628 50Ω 蚀刻漂移 < 10% 量产合格",
            residual=f"±{etch_50.delta_z_ohm:.2f}Ω / 允许±{etch_50.allowable_width_tol_mm:.3f}mm",
        )
    )

    # 11. 3D via-stitched GND floating island detection + 8-neighbor geodesic return detour around C-slot
    gnd_test = PcbProjectModel(
        project_dir="syn_gnd",
        epcb2_path="syn_gnd.epcb2",
        copper_oz=1.0,
        board_outline=[(0.0, 600.0), (900.0, 600.0), (900.0, 0.0), (0.0, 0.0), (0.0, 600.0)],
        pours={
            "g_main": PourModel(
                pour_id="g_main",
                net_name="GND",
                layer_id=LAYER_BOTTOM,
                name="GND_C_SLOT",
                # C-shaped reference plane with deep slot cut at x in [320, 420], y in [0, 420], connected across top bridge y in [420, 560]
                filled_polygons=[
                    [
                        (40.0, 40.0), (320.0, 40.0), (320.0, 420.0), (420.0, 420.0),
                        (420.0, 40.0), (640.0, 40.0), (640.0, 560.0), (40.0, 560.0), (40.0, 40.0),
                    ],
                    # Floating isolated GND island on the far right (area 180x300 mil^2 ~ 34.8 mm^2, zero vias)
                    [(700.0, 100.0), (880.0, 100.0), (880.0, 400.0), (700.0, 400.0), (700.0, 100.0)],
                ],
            )
        },
        tracks={
            "hs_clk": TrackModel(
                line_id="hs_clk",
                ticket=1,
                net_name="CLK_HS",
                layer_id=LAYER_TOP,
                start_x=200.0,
                start_y=150.0,
                end_x=540.0,
                end_y=150.0,
                width=8.0,
            )
        },
    )
    lr_syn = analyze_loop_and_return(gnd_test)
    isl_ok = len(lr_syn.floating_gnd_islands) == 1 and lr_syn.floating_gnd_islands[0].area_mm2 >= 30.0
    det_ok = len(lr_syn.geodesic_detours) == 1 and (not lr_syn.geodesic_detours[0].disconnected_planes) and lr_syn.geodesic_detours[0].detour_ratio >= 1.8
    det0 = lr_syn.geodesic_detours[0] if lr_syn.geodesic_detours else None
    checks.append(
        SelfTestCheck(
            check_id="ANA_11",
            category="ANALYTICAL",
            name="3D 过孔缝合地孤岛检出 + 8 邻域 C 形割槽测地回流绕行验证",
            passed=isl_ok and det_ok,
            measured=(
                f"孤岛={len(lr_syn.floating_gnd_islands)} ({lr_syn.floating_gnd_islands[0].area_mm2:.1f}mm²), "
                f"测地绕行={det0.geodesic_len_mm:.1f}mm/{det0.direct_len_mm:.1f}mm ({det0.detour_ratio:.2f}×)"
                if (lr_syn.floating_gnd_islands and det0)
                else "N/A"
            ),
            expected="精确检出 1 处悬空地孤岛且 C 形割槽测地绕行倍率 ≥ 1.8×",
            residual=f"+{det0.extra_inductance_nh:.1f}nH" if det0 else "FAILED",
        )
    )
    return checks


def run_mutation_self_proof(official_fixture_dir: str | Path) -> List[SelfTestCheck]:
    """Inject 5 lethal physical mutations and verify 100% detection + healing / refusal."""
    checks: List[SelfTestCheck] = []
    src_base = Path(official_fixture_dir).resolve()
    if not src_base.exists():
        return checks

    with tempfile.TemporaryDirectory(prefix="physpcb_mut_") as td:
        tmp = Path(td)

        # Mutation 1: Thin power trunk -> IR_DROP_EXCEEDED + healed drop > 60%
        m1_dir = tmp / "mut1_power"
        tx1 = HardwareTransactionManager.create_sandbox(src_base, m1_dir)
        tx1.append_records(
            [("LINE", "m100000000000001", make_line_payload(net_name="MUT_PWR", layer_id=LAYER_TOP, start_x=150, start_y=860, end_x=1050, end_y=860, width=8.0))]
        )
        spec1 = PowerSpec(net_name="MUT_PWR", source_xy=(150, 860), loads=[{"xy": (1050, 860), "current_a": 3.0}], max_drop_mv=60.0, max_temp_rise_c=30.0)
        res1 = run_healing_loop(m1_dir, tmp / "mut1_out", spec1, validate_v3_format=False)
        detected1 = any(f.code == "IR_DROP_EXCEEDED" for f in res1.before.all_findings)
        healed1 = res1.after.ir_drop.max_drop_mv < res1.before.ir_drop.max_drop_mv * 0.4
        checks.append(
            SelfTestCheck(
                check_id="MUT_01",
                category="MUTATION_PROOF",
                name="变异注入 1：8mil 细电源干路（3.0A 压降/过热）检出与自愈",
                passed=detected1 and healed1,
                measured=f"检出={detected1}, {res1.before.ir_drop.max_drop_mv:.1f}→{res1.after.ir_drop.max_drop_mv:.1f} mV",
                expected="检出 IR_DROP_EXCEEDED 且压降降幅 > 60%",
                residual=f"{(res1.after.ir_drop.max_drop_mv - res1.before.ir_drop.max_drop_mv)/max(res1.before.ir_drop.max_drop_mv,1)*100:.1f}%",
            )
        )

        # Mutation 2: USB 90-ohm impedance mismatch -> IMPEDANCE_MISMATCH + retuned < 5% error
        m2_dir = tmp / "mut2_imp"
        tx2 = HardwareTransactionManager.create_sandbox(src_base, m2_dir)
        tx2.append_records(
            [
                ("LINE", "m200000000000001", make_line_payload(net_name="USB_DP", layer_id=LAYER_TOP, start_x=700, start_y=890, end_x=1150, end_y=890, width=4.0)),
                ("LINE", "m200000000000002", make_line_payload(net_name="USB_DM", layer_id=LAYER_TOP, start_x=700, start_y=874, end_x=1150, end_y=874, width=4.0)),
            ]
        )
        spec2 = PowerSpec(net_name="GND", loads=[])
        res2 = run_healing_loop(m2_dir, tmp / "mut2_out", spec2, stackup_code="JLC04161H-7628", validate_v3_format=False)
        det2 = len(res2.before.impedance.findings) >= 1
        heal2 = len(res2.after.impedance.findings) == 0 and res2.after.dfm.clearance_violations == 0
        checks.append(
            SelfTestCheck(
                check_id="MUT_02",
                category="MUTATION_PROOF",
                name="变异注入 2：USB 4mil 严重失配差分对检出与自洽调宽",
                passed=det2 and heal2,
                measured=f"偏差 {res2.before.summary_metrics()['impedance_max_err_pct']:.1f}% → {res2.after.summary_metrics()['impedance_max_err_pct']:.1f}%",
                expected="检出失配并收敛至 ±10% 且 0 间距违例",
                residual=f"clearance={res2.after.dfm.clearance_violations}",
            )
        )

        # Mutation 3: Foreign via collision -> CLEARANCE_VIOLATION + 45-deg A* detour to 0 collision
        m3_dir = tmp / "mut3_clr"
        tx3 = HardwareTransactionManager.create_sandbox(src_base, m3_dir)
        tx3.append_records(
            [
                ("VIA", "m300000000000001", make_via_payload(net_name="GND", center_x=900, center_y=840, hole_diameter=12, via_diameter=26, locked=True)),
                ("LINE", "m300000000000002", make_line_payload(net_name="MUT_SIG", layer_id=LAYER_TOP, start_x=760, start_y=840, end_x=1040, end_y=840, width=8.0)),
            ]
        )
        res3 = run_healing_loop(m3_dir, tmp / "mut3_out", PowerSpec(net_name="GND", loads=[]), validate_v3_format=False)
        det3 = res3.before.dfm.clearance_violations >= 1
        heal3 = res3.after.dfm.clearance_violations == 0
        checks.append(
            SelfTestCheck(
                check_id="MUT_03",
                category="MUTATION_PROOF",
                name="变异注入 3：走线直穿异网过孔短路检出与 45° A* 绕避清零",
                passed=det3 and heal3,
                measured=f"碰撞 {res3.before.dfm.clearance_violations} → {res3.after.dfm.clearance_violations}",
                expected="检出碰撞并通过 A* 重布清零",
                residual="0 collisions" if heal3 else "FAILED",
            )
        )

        # Mutation 4: Silkscreen dragged onto pad -> SILKSCREEN_ON_PAD + shifted clear
        m4_dir = tmp / "mut4_silk"
        tx4 = HardwareTransactionManager.create_sandbox(src_base, m4_dir)
        tx4.append_records(
            [
                (
                    "STRING",
                    "m400000000000001",
                    {
                        "partitionId": "", "groupId": 0, "layerId": LAYER_TOP_SILK,
                        "x": 490.0, "y": 340.0, "text": "MUT_TP",
                        "fontFamily": "default", "fontSize": 50, "strokeWidth": 6,
                        "bold": False, "italic": False, "origin": "LEFT_BOTTOM",
                        "angle": 0, "reverse": False, "expansion": 0, "mirror": False,
                        "locked": False, "zIndex": -1,
                    },
                )
            ]
        )
        res4 = run_healing_loop(m4_dir, tmp / "mut4_out", PowerSpec(net_name="GND", loads=[]), validate_v3_format=False)
        det4 = res4.before.dfm.silk_on_pad_violations >= 1
        heal4 = res4.after.dfm.silk_on_pad_violations == 0
        checks.append(
            SelfTestCheck(
                check_id="MUT_04",
                category="MUTATION_PROOF",
                name="变异注入 4：丝印压覆焊盘检出与自动避让清零",
                passed=det4 and heal4,
                measured=f"压焊盘 {res4.before.dfm.silk_on_pad_violations} → {res4.after.dfm.silk_on_pad_violations}",
                expected="检出丝印压焊盘并清零",
                residual="0 silk overlaps" if heal4 else "FAILED",
            )
        )

        # Mutation 5: Impossible 25A on locked 8mil trace -> REJECTED_INFEASIBLE + 0-byte change
        spec5 = PowerSpec(net_name="MUT_PWR", source_xy=(150, 860), loads=[{"xy": (1050, 860), "current_a": 25.0}], max_drop_mv=30.0, max_temp_rise_c=20.0)
        res5 = run_healing_loop(
            m1_dir,
            tmp / "mut5_out",
            spec5,
            lock=ConstraintLock(forbid_trace_widening=True, forbid_layer_change=True),
            validate_v3_format=False,
        )
        ok5 = res5.status == "REJECTED_INFEASIBLE" and res5.sha256_before == res5.sha256_after
        checks.append(
            SelfTestCheck(
                check_id="MUT_05",
                category="MUTATION_PROOF",
                name="变异注入 5：25A 硬锁 8mil 无解需求红牌拒止与零字节保护",
                passed=ok5,
                measured=f"status={res5.status}, sha_equal={res5.sha256_before == res5.sha256_after}",
                expected="REJECTED_INFEASIBLE 且 SHA-256 零变动",
                residual="0 bytes mutated" if ok5 else "MUTATED",
            )
        )

        # Mutation 6: Slotted 2D copper pour neck crowding -> opposite-layer bridge_pour_neck relieves peak J > 40%
        case1_proj = src_base.parent.parent.parent / "cases" / "case1_power_pour_neck" / "project"
        if case1_proj.exists():
            m6_out = tmp / "mut6_pour_bridge"
            spec6 = PowerSpec(net_name="VBUS_PWR", source_xy=(150.0, 860.0), loads=[{"xy": (1050.0, 860.0), "current_a": 3.5}], max_drop_mv=60.0, max_temp_rise_c=30.0)
            res6 = run_healing_loop(
                case1_proj,
                m6_out,
                spec6,
                pour_net="PWR_PLANE",
                pour_source_xy=(150.0, 860.0),
                pour_loads=[{"xy": (1040.0, 860.0), "current_a": 5.0, "heat_w": 0.8}],
                validate_v3_format=False,
            )
            jb = res6.before.pour_fdm.peak_current_density_a_mm2 if res6.before.pour_fdm else 0.0
            ja = res6.after.pour_fdm.peak_current_density_a_mm2 if res6.after.pour_fdm else 0.0
            drop_j_pct = (jb - ja) / max(jb, 1e-6) * 100.0
            ok6 = jb > 80.0 and drop_j_pct >= 40.0 and any(s.operator == "bridge_pour_neck" and s.status == "COMMITTED" for s in res6.timeline)
            checks.append(
                SelfTestCheck(
                    check_id="MUT_06",
                    category="MUTATION_PROOF",
                    name="变异注入 6：2D 挖空覆铜缩颈拥挤检出与异层跨桥自愈闭环",
                    passed=ok6,
                    measured=f"峰值 J {jb:.1f} → {ja:.1f} A/mm²",
                    expected="触发 bridge_pour_neck 且 2D FDM 峰值电流密度降幅 ≥ 40%",
                    residual=f"-{drop_j_pct:.1f}%",
                )
            )

        # Mutation 7: Parallel high-speed crosstalk -> PNS 45-deg push-and-shove separation clears NEXT < -24 dB & 0 DRC
        m7_dir = tmp / "mut7_xtalk"
        tx7 = HardwareTransactionManager.create_sandbox(src_base, m7_dir)
        tx7.append_records(
            [
                ("LINE", "m700000000000001", make_line_payload(net_name="SPI_CLK", layer_id=LAYER_TOP, start_x=700, start_y=850, end_x=1120, end_y=850, width=8.0)),
                ("LINE", "m700000000000002", make_line_payload(net_name="SPI_MISO", layer_id=LAYER_TOP, start_x=700, start_y=863, end_x=1120, end_y=863, width=8.0)),
            ]
        )
        xt_before = analyze_crosstalk_si(tx7.project, stackup_code="JLC04161H-7628")
        shove_xt = op_push_shove_corridor(
            tx7,
            target_track_id="m700000000000001",
            required_width_mil=None,
            min_edge_gap_mil=22.0,
            blocker_track_ids=["m700000000000002"],
        )
        xt_after = analyze_crosstalk_si(tx7.project, stackup_code="JLC04161H-7628")
        dfm7 = analyze_dfm_geometry(tx7.project)
        ok7 = (
            len(xt_before.findings) >= 1
            and shove_xt.ok
            and len(xt_after.findings) == 0
            and xt_after.worst_next_db < -24.0
            and dfm7.clearance_violations == 0
        )
        checks.append(
            SelfTestCheck(
                check_id="MUT_07",
                category="MUTATION_PROOF",
                name="变异注入 7：平行高速串扰检出与 PNS 45° 局部推挤降噪闭环",
                passed=ok7,
                measured=f"NEXT {xt_before.worst_next_db:.1f} → {xt_after.worst_next_db:.1f} dB, clr={dfm7.clearance_violations}",
                expected="检出 CROSSTALK_EXCEEDED 并推挤至 NEXT < -24 dB 且 0 碰撞",
                residual=f"{xt_after.worst_next_db - xt_before.worst_next_db:+.1f} dB",
            )
        )

        # Mutation 8: Single-layer power widening blocked by unlocked neighbor -> PNS shove frees corridor without layer change
        m8_dir = tmp / "mut8_pns_widen"
        tx8 = HardwareTransactionManager.create_sandbox(src_base, m8_dir)
        tx8.append_records(
            [
                ("LINE", "m800000000000001", make_line_payload(net_name="PNS_PWR", layer_id=LAYER_TOP, start_x=240, start_y=850, end_x=760, end_y=850, width=10.0)),
                ("LINE", "m800000000000002", make_line_payload(net_name="PNS_SIG", layer_id=LAYER_TOP, start_x=160, start_y=870, end_x=840, end_y=870, width=8.0)),
            ]
        )
        spec8 = PowerSpec(net_name="PNS_PWR", source_xy=(240, 850), loads=[{"xy": (760, 850), "current_a": 3.2}], max_drop_mv=60.0, max_temp_rise_c=30.0)
        res8 = run_healing_loop(
            m8_dir,
            tmp / "mut8_out",
            spec8,
            lock=ConstraintLock(forbid_layer_change=True),
            validate_v3_format=False,
        )
        drop8_b = res8.before.ir_drop.max_drop_mv
        drop8_a = res8.after.ir_drop.max_drop_mv
        drop8_pct = (drop8_b - drop8_a) / max(drop8_b, 1e-6) * 100.0
        ok8 = (
            drop8_pct >= 60.0
            and res8.after.dfm.clearance_violations == 0
            and any(s.operator == "push_shove_corridor" and s.status == "COMMITTED" for s in res8.timeline)
        )
        checks.append(
            SelfTestCheck(
                check_id="MUT_08",
                category="MUTATION_PROOF",
                name="变异注入 8：单层约束下 PNS 45° 推挤未锁定邻线并加宽功率干路",
                passed=ok8,
                measured=f"压降 {drop8_b:.1f} → {drop8_a:.1f} mV, clr={res8.after.dfm.clearance_violations}",
                expected="触发 push_shove_corridor、压降降幅 ≥ 60% 且 0 碰撞",
                residual=f"-{drop8_pct:.1f}%",
            )
        )

        # Mutation 9: Onion-skin surgical diff minimal-perturbation proof on MUT_08 (widened + PNS shoved)
        od9 = build_onion_skin_diff(m8_dir, tmp / "mut8_out")
        ok9 = (
            od9.untouched_pct >= 45.0
            and od9.widened_tracks >= 1
            and od9.added_tracks >= 3
            and od9.removed_tracks >= 1
            and "<svg" in od9.full_board_svg
            and "<svg" in od9.microscope_zoom_svg
        )
        checks.append(
            SelfTestCheck(
                check_id="MUT_09",
                category="MUTATION_PROOF",
                name="变异注入 9：洋葱皮微创差异最小扰动定量证明与高倍局部放大",
                passed=ok9,
                measured=f"原铜未动 {od9.untouched_pct:.1f}% (加宽 {od9.widened_tracks}, 推挤新增 {od9.added_tracks}, 替换 {od9.removed_tracks})",
                expected="精确区分未动/加宽/新增/替换铜段并生成局部显微放大 SVG",
                residual=f"{od9.untouched_pct:.1f}% untouched",
            )
        )

    return checks


def run_full_selftest(official_fixture_dir: str | Path | None = None) -> Dict[str, Any]:
    checks = run_analytical_checks()
    if official_fixture_dir and Path(official_fixture_dir).exists():
        checks.extend(run_mutation_self_proof(official_fixture_dir))
    passed_cnt = sum(1 for c in checks if c.passed)
    return {
        "ok": passed_cnt == len(checks),
        "passed": passed_cnt,
        "total": len(checks),
        "checks": [asdict(c) for c in checks],
    }
