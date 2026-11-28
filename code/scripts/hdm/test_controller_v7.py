"""The fifteen protocol-lock regression tests for controller v7."""

import math

import numpy as np

from controller_v7 import (
    ControllerConfig,
    ControllerV7,
    ResponseDetector,
    SafetyResult,
    VehicleState,
)
from msg_lifecycle import Message


def make_controller(*, eligible=(1, 2)):
    controller = ControllerV7(eligible, ControllerConfig(dt=0.1, prediction_horizon=2.0))
    controller.register_vehicle(VehicleState(1, x_v=0.0, v_v=20.0, a_hdm=-1.0))
    controller.register_vehicle(VehicleState(2, x_v=-45.0, v_v=20.0, a_hdm=-1.0))
    return controller


def make_message(message_id=1, **updates):
    values = dict(
        event_id=7,
        message_id=message_id,
        kind="RISK",
        t_evt=0.0,
        t_gen=0.0,
        t_send=0.0,
        t_recv=0.1,
        x_src=100.0,
        v_src=20.0,
    )
    values.update(updates)
    return Message(**values)


def test_payload_reject():
    cases = [
        make_message(t_evt=2.0, t_gen=1.0),
        make_message(v_src=0.0),
        make_message(v_src=61.0),
        make_message(t_recv=math.nan),
    ]
    for message in cases:
        controller = make_controller()
        assert controller.adopt(message, 1, t_adopt=0.1).reject_code == "R_PAYLOAD"


def test_eligible_reject():
    controller = make_controller(eligible=(1,))
    controller.register_vehicle(VehicleState(99, x_v=0.0, v_v=20.0))
    assert controller.adopt(make_message(), 99, t_adopt=0.1).reject_code == "R_ELIGIBLE"


def test_behind_reject():
    controller = make_controller()
    message = make_message(x_src=0.5)
    assert controller.adopt(message, 1, t_adopt=0.1).reject_code == "R_BEHIND"


def test_stale_reject():
    controller = make_controller()
    network = make_message(t_gen=0.0, t_recv=2.1)
    info = make_message(message_id=2, t_evt=-30.1, t_recv=0.1)
    assert controller.adopt(network, 1, t_adopt=0.1).reject_code == "R_STALE"
    assert controller.adopt(info, 1, t_adopt=0.1).reject_code == "R_STALE"


def test_base_locked_once():
    controller = make_controller()
    for message_id in (1, 2, 3):
        controller.adopt(make_message(message_id=message_id), 1, t_adopt=0.1 + message_id * 0.1)
    state = controller.vehicles[1]
    assert state.v_base == 20.0
    assert state.v_tgt == controller.config.factor * state.v_base
    assert state.v_tgt != controller.config.factor**3 * state.v_base


def test_below_target_can_accelerate():
    controller = make_controller()
    controller.adopt(make_message(), 1, t_adopt=0.1)
    controller.vehicles[1].v_v = 10.0
    result = controller.request_control(1, 0.2)
    assert result.u_cmd == controller.vehicles[1].a_hdm


def test_pass_src_releases():
    controller = make_controller()
    controller.adopt(make_message(x_src=10.0), 1, t_adopt=0.1)
    state = controller.vehicles[1]
    assert controller.request_control(1, 0.2).active
    state.x_v = 61.0
    result = controller.request_control(1, 0.3)
    assert result.u_cmd == state.a_hdm
    assert result.exit_reason == "PASSED_SRC"


def test_safe_layer_bounds():
    controller = make_controller()
    state = controller.vehicles[1]
    for request in (-100.0, -2.0, 0.5, 100.0):
        result = controller.safety_layer.project(state, request)
        assert result.u_safe is not None
        assert controller.config.a_min <= result.u_safe <= controller.config.a_max
        state.u_safe_previous = result.u_safe


def test_infeasible_flagged():
    controller = make_controller()
    follower = controller.vehicles[1]
    follower.v_v = 30.0
    lead = VehicleState(3, x_v=2.0, v_v=0.0, a_exec=0.0)
    result = controller.safety_layer.project(follower, 0.0, lead=lead)
    assert result.status == "INFEASIBLE"
    assert result.avoidable is False
    assert result.u_safe is None


def test_suppressed_vs_override():
    suppressed = make_controller()
    suppressed.adopt(make_message(), 1, t_adopt=0.1)
    control = suppressed.request_control(1, 0.2)
    result = suppressed.apply_safety(1, control)
    assert result.u_safe > control.u_cmd
    assert control.record.suppress_code == "SUPPRESSED"

    override = make_controller()
    override.adopt(make_message(), 1, t_adopt=0.1)
    control = override.request_control(1, 0.2)
    lead = VehicleState(3, x_v=40.0, v_v=0.0, a_exec=0.0)
    result = override.apply_safety(1, control, lead=lead)
    assert result.u_safe < control.u_cmd
    assert control.record.suppress_code == "SAFETY_OVERRIDE"


def test_placebo_zeroside():
    baseline = make_controller()
    placebo = make_controller()
    message = make_message(kind="PLACEBO")
    baseline_trace, placebo_trace = [], []
    for step in range(8):
        baseline_trace.append(baseline.step(1, step * 0.1).x_v)
        placebo_trace.append(placebo.step(1, step * 0.1, message=message if step == 0 else None).x_v)
    assert np.array_equal(np.asarray(baseline_trace), np.asarray(placebo_trace))
    assert placebo.records[0].t_adopt == 0.1


def test_no_msg_zeroside():
    first = make_controller()
    second = make_controller()
    first_trace, second_trace = [], []
    for step in range(8):
        first_trace.append(first.step(1, step * 0.1).v_v)
        second_trace.append(second.step(1, step * 0.1).v_v)
    assert np.array_equal(np.asarray(first_trace), np.asarray(second_trace))


def test_executor_lag_all_vehicles():
    controller = make_controller(eligible=(1,))
    controller.register_vehicle(VehicleState(0, x_v=45.0, v_v=20.0))
    requested = SafetyResult(-3.0, "OK", True, None)
    target_values = [controller.execute(1, requested) for _ in range(4)]
    baseline_values = [controller.execute(0, requested) for _ in range(4)]
    assert target_values[0] == baseline_values[0] == 0.0
    assert target_values[1] == baseline_values[1] == 0.0
    assert target_values[2] < 0.0 and baseline_values[2] < 0.0


def test_follow_spillover_not_response():
    times = np.arange(0.0, 1.0, 0.1)
    treated = np.zeros_like(times)
    paired = np.zeros_like(times)
    treated[3:] = -1.0
    message = np.zeros_like(times)
    hdm = np.zeros_like(times)
    response = ResponseDetector.first_response(
        times,
        treated,
        paired,
        t_adopt=0.0,
        tau_act=0.2,
        message_acceleration=message,
        hdm_acceleration=hdm,
        K=3,
    )
    assert response is None


def test_censored_not_inf():
    controller = make_controller()
    record = controller.adopt(make_message(), 1, t_adopt=0.1)
    controller.finish_responses()
    assert record.t_resp is None
    assert record.censored is True
    assert not any(value == math.inf for value in record.as_dict().values())
