"""Check copper and dielectric losses, directionality and supplied part curves."""
from __future__ import annotations

import math

import numpy as np
import pytest

from physpcb.physics.pdn_coupling import _mutual, coupled_response
from physpcb.physics.pdn_materials import validate_pdn_model
from physpcb.physics.pdn_revision import _assemble, compare_pdn
from test_pdn_revision import _board


def test_parallel_filament_mutual_sign_and_magnitude():
    length, distance = 8e-3, 6e-4
    a = np.array([[0., 0, 0], [0., distance, 0], [0., distance, length], [distance, 0, 0]])
    b = a + np.array([[0,0,length], [0,0,length], [0,0,-length], [length,0,0]])
    m = _mutual(a, b, np.full(4, 1e-4))
    # Neumann integral of two ideal parallel wire segments.
    exact = 2e-7 * (length * math.asinh(length/distance) - math.hypot(distance, length) + distance)
    assert m[0,1] == pytest.approx(exact, rel=1e-10, abs=0)
    assert m[0,2] == pytest.approx(-exact, rel=1e-10, abs=0)
    np.testing.assert_array_equal(m, m.T)
    np.testing.assert_array_equal(m[3], 0)


def _conductor_pair(**settings):
    series = [(0.002, 4e-9, 0)] * 2
    geometry = {i: dict(kind="VIA", start_m=(i*0.0006, 0, i*0.002),
                        end_m=(i*0.0006, 0, (1-i)*0.002),
                        thickness_m=20e-6, width_m=1e-3, radius_m=1.6e-4) for i in range(2)}
    return coupled_response(np.array([[1.,0],[-1,1]]), np.array([[1.],[0]]),
                            series, geometry, [], {}, settings)


def test_loop_mutual_cancels_and_ac_dissipation_rises():
    hz = 100e6
    lossless, em = _conductor_pair(skin=False, proximity=False)
    independent, _ = _conductor_pair(skin=False, proximity=False, mutual=False)
    assert em["mutual_pair_count"] == 1
    m = em["mutual_pairs"][0][2]
    assert m < 0
    reactance = 2 * np.pi * hz * (8e-9 + 2*m)
    assert lossless(hz)[0] == pytest.approx(1e3 * abs(0.004 + 1j*reactance), rel=1e-9)
    assert lossless(hz)[0] < independent(hz)[0]
    skin, _ = _conductor_pair(proximity=False)
    full, _ = _conductor_pair()
    assert lossless(hz)[0] < skin(hz)[0] < full(hz)[0]
    assert full(1e2)[0] == pytest.approx(lossless(1e2)[0], rel=1e-8)


def test_dielectric_loss_is_positive_shunt_conductance():
    c, hz = 400e-12, 50e6
    response, _ = coupled_response(np.array([[1.,1.]]), np.array([[1.]]),
                                    [(0,0,c), (100,0,0)], {}, [0], {}, {"loss_tangent": .04})
    y = 1/100 + 2*np.pi*hz*c*(1j+.04)
    assert response(hz)[0] == pytest.approx(1e3 / abs(y), rel=1e-10)


def test_bias_temperature_and_interpolated_esr_match_analytical():
    board, spec = _board()
    spec.pdn_model = dict(mutual=False, skin=False, proximity=False, loss_tangent=0,
                          capacitors={"C1": dict(part_number="test-fixture", capacitance_f=1e-6, esl_nh=.3,
                                                 bias_curve=[[0,1],[10,.5]], temperature_c=55,
                                                 temperature_curve=[[25,1],[85,.8]],
                                                 esr_curve=[[1e5,.03],[1e7,.01],[1e8,.04]])})
    solve, data = _assemble(board, spec)
    info = data["capacitor_models"]["C1"]
    assert info["estimated"] == info["uncharacterized"] == []
    assert info["effective_f"] == pytest.approx(0.675e-6)
    # Closed-form impedance reduction at the geometric ESR interpolation midpoint.
    from physpcb.physics.ir_drop import track_resistance_ohm
    from physpcb.physics.pdn_peec import grover_trace_inductance_nh

    jw = 2j*np.pi*1e6
    def legs(length):
        return 2 * (track_resistance_ohm(length, 8, 1) + jw*grover_trace_inductance_nh(length, 8)*1e-9)

    feed = 0.015 + jw*250e-9 + legs(50)
    capacitor = .020 + jw*.3e-9 + 1/(jw*.675e-6)
    assert solve(1e6)[0] == pytest.approx(1e3*abs(legs(150)+feed*capacitor/(feed+capacitor)), rel=1e-9)
    spec.pdn_model["temperature_c"] = 85
    hotter, detail = _assemble(board, spec)
    assert hotter(1e5)[0] != solve(1e5)[0]
    assert detail["electromagnetics"]["branches"][0]["r_dc_ohm"] > data["electromagnetics"]["branches"][0]["r_dc_ohm"]


@pytest.mark.parametrize("config", [
    {"mutual":1}, {"loss_tangent":-1}, {"capacitors":{"U1": {"esl_nh":1}}},
    {"capacitors":{"C1":{"esl_nh":-0.1}}},
    {"capacitors":{"C1":{"bias_curve":[[0,1],[1,.9]]}}},
    {"capacitors":{"C1":{"temperature_curve":[[25,1],[25,.9]]}}},
    {"capacitors":{"C1":{"esr_ohm":.001,"esr_curve":[[1e5,.002],[1e8,.01]]}}},
    {"capacitors":{"C1":{"esr_curve":[[1e6,.03],[1e8,.02]]}}},
])
def test_incomplete_or_invalid_characterization_fails_closed(config):
    board, spec = _board()
    spec.pdn_model = config
    check = compare_pdn(board, board, spec, reparse=False)
    assert not check["verified"] and check["reason"]
    assert check["before_peak_mohm"] is check["meets_target"] is None


def test_explicit_rating_is_distinct_from_package_estimate():
    board, spec = _board()
    _, data = _assemble(board, spec)
    assert data["capacitor_models"]["C1"]["estimated"] == ["esr_ohm", "esl_nh"]
    assert validate_pdn_model({"capacitors": {"c1": {"esl_nh":1}}})["capacitors"]["C1"]["esl_nh"] == 1
