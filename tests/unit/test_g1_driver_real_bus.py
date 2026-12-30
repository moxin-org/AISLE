"""The G1 driver's real-bus path and the faults only a real robot produces
(HWP-5, HWP-6, HWP-7, HWP-8, G1H-3; ADR-g1-driver).

The loopback doubles cannot show a message that will not construct or a
state stream that stops. The SDK is not installable in CI, so `sdk` puts
stand-ins in `sys.modules` with the field lists of the pinned message
classes (unitree_sdk2_python@814556d1, `idl/unitree_hg/msg/dds_`): no
defaults, `temperature` a pair. Where the SDK is importable the same tests
run on its own classes instead."""

import dataclasses
import importlib.util
import signal
import sys
import types

import numpy as np
import pytest
from g1_operator import arm as operator_arm
from g1_operator import attended

from aisle.hardware.operated import stop_on_signals
from aisle.nodes import g1_driver
from aisle.nodes.g1_driver import (
    ARM_KP,
    BODY_HOLDS,
    DT_NS,
    G1_MOTOR_OFFSET,
    G1_WEIGHT_SLOT,
    MODE_MACHINE_REQUIRED,
    G1Driver,
    HardwarePending,
    LoopbackArmBus,
    LoopbackGripperBus,
    Sdk2ArmBus,
    make_buses,
)

pytestmark = pytest.mark.unit


def _stand_in_messages() -> tuple[types.ModuleType, types.ModuleType]:
    """The pinned message classes and their zero-valued factories."""

    def message(name: str, fields: str):
        return dataclasses.make_dataclass(name, fields.split())

    motor_cmd = message("MotorCmd_", "mode q dq tau kp kd reserve")
    motor_state = message(
        "MotorState_", "mode q dq ddq tau_est temperature vol sensor motorstate reserve"
    )
    low_cmd = message("LowCmd_", "mode_pr mode_machine motor_cmd reserve crc")
    low_state = message(
        "LowState_",
        "version mode_pr mode_machine tick imu_state motor_state wireless_remote reserve crc",
    )
    dds = types.ModuleType("unitree_sdk2py.idl.unitree_hg.msg.dds_")
    dds.LowCmd_, dds.LowState_ = low_cmd, low_state
    default = types.ModuleType("unitree_sdk2py.idl.default")
    default.unitree_hg_msg_dds__LowCmd_ = lambda: low_cmd(
        0, 0, [motor_cmd(0, 0.0, 0.0, 0.0, 0.0, 0.0, 0) for _ in range(35)], [0] * 4, 0
    )
    default.unitree_hg_msg_dds__LowState_ = lambda: low_state(
        [0, 0],
        0,
        0,
        0,
        None,
        [motor_state(0, 0.0, 0.0, 0.0, 0.0, [0, 0], 0.0, [0, 0], 0, [0] * 4) for _ in range(35)],
        [0] * 40,
        [0] * 4,
        0,
    )
    return dds, default


@pytest.fixture
def sdk(monkeypatch):
    """The SDK as the driver imports it, with the DDS transport replaced."""
    published: list = []

    class Publisher:
        def __init__(self, topic, _type):
            self.topic = topic

        def Init(self):
            pass

        def Write(self, sample):
            published.append((self.topic, sample))

    class Subscriber:
        def __init__(self, topic, _type):
            pass

        def Init(self, handler, _depth):
            pass

    channel = types.ModuleType("unitree_sdk2py.core.channel")
    channel.ChannelFactoryInitialize = lambda *_: None
    channel.ChannelPublisher, channel.ChannelSubscriber = Publisher, Subscriber
    monkeypatch.setitem(sys.modules, channel.__name__, channel)
    if importlib.util.find_spec("unitree_sdk2py") is None:
        dds, default = _stand_in_messages()
        crc = types.ModuleType("unitree_sdk2py.utils.crc")
        crc.CRC = type("CRC", (), {"Crc": lambda self, msg: 7})
        packages = ("", ".core", ".idl", ".idl.unitree_hg", ".idl.unitree_hg.msg", ".utils")
        for suffix in packages:
            name = f"unitree_sdk2py{suffix}"
            package = types.ModuleType(name)
            package.__path__ = []
            monkeypatch.setitem(sys.modules, name, package)
        for module in (dds, default, crc):
            monkeypatch.setitem(sys.modules, module.__name__, module)
    from unitree_sdk2py.idl.default import unitree_hg_msg_dds__LowState_

    return types.SimpleNamespace(published=published, low_state=unitree_hg_msg_dds__LowState_)


def _state(sdk, tick: int):
    msg = sdk.low_state()
    msg.mode_machine = MODE_MACHINE_REQUIRED
    msg.tick = tick
    return msg


def test_real_bus_publishes_a_complete_command(sdk):
    """HWP-5: the pinned `LowCmd_` has no defaults, so the command comes from
    the SDK's factory; the arm slots, the weight slot and the CRC are set."""
    bus = Sdk2ArmBus("eth0", "left_arm")
    bus.write_arm(np.arange(7, dtype=np.float32) / 10, 0.5, np.full(7, 2.0))
    topic, msg = sdk.published[-1]
    assert topic == "rt/arm_sdk"
    q = [msg.motor_cmd[G1_MOTOR_OFFSET + i].q for i in range(7)]
    assert q == pytest.approx([i / 10 for i in range(7)])
    assert [msg.motor_cmd[G1_MOTOR_OFFSET + i].tau for i in range(7)] == [2.0] * 7
    assert msg.motor_cmd[G1_WEIGHT_SLOT].q == pytest.approx(0.5)
    assert msg.crc != 0


def test_real_bus_reports_torque_as_torque_and_the_hottest_sensor(sdk):
    """HWP-6: `tau_est` is newton metres, never published as a current; the
    current the SDK does not report is absent, not zero. `temperature` is a
    pair per motor and the hottest arm sensor is reported."""
    bus = Sdk2ArmBus("eth0", "left_arm")
    msg = _state(sdk, 1)
    msg.motor_state[G1_MOTOR_OFFSET].tau_est = -3.5
    msg.motor_state[G1_MOTOR_OFFSET + 3].temperature = [41, 57]
    bus._on_low_state(msg)
    state = bus.read_state()
    assert state["tau_est_nm"][0] == pytest.approx(-3.5) and len(state["tau_est_nm"]) == 7
    assert state["temperature_c"] == 57.0
    assert "current_a" not in state


def test_real_bus_has_no_pose_before_the_first_state(sdk):
    """HWP-6: before any `rt/lowstate` the pose is absent, never zeros, and
    the driver neither commands the arm nor publishes a joint_state."""
    bus = Sdk2ArmBus("eth0", "left_arm")
    assert bus.read_state()["q"] is None
    driver = attended(G1Driver(bus, LoopbackGripperBus(), now_ns=lambda: 0))
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    out = driver.tick()
    assert out["joint_state"] is None and "awaiting_state" in out["reason"]
    assert sdk.published == []


def test_real_bus_state_age_grows_until_the_robot_tick_moves(sdk):
    """HWP-7: the age counts from the last message whose robot tick moved, so
    a stopped stream and a repeated message both look old."""
    clock = [0]
    bus = Sdk2ArmBus("eth0", "left_arm", now_ns=lambda: clock[0])
    bus._on_low_state(_state(sdk, 1))
    clock[0] = 50
    first = bus.read_state()
    assert first["age_ns"] == 50
    bus._on_low_state(_state(sdk, 1))  # same robot tick again
    again = bus.read_state()
    assert (again["age_ns"], again["t_ns"]) == (50, first["t_ns"])
    bus._on_low_state(_state(sdk, 2))
    assert bus.read_state()["age_ns"] == 0


def _following(clock, **kwargs):
    arm, grip = LoopbackArmBus(), LoopbackGripperBus()
    driver = attended(G1Driver(arm, grip, takeover_s=0.5, now_ns=lambda: clock[0], **kwargs))
    while driver.weight < 1.0:
        driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
        clock[0] += DT_NS
        driver.tick()
    return driver, arm, grip


def test_a_stopped_state_stream_releases_the_arm_and_latches():
    """HWP-8/G1H-3: when the robot state goes stale the driver stops
    following on old positions, releases over the takeover window, publishes
    no joint_state, and needs the operator after the stream returns (HLT-6)."""
    clock = [0]
    driver, arm, _ = _following(clock, state_timeout_s=0.1)
    arm.age_ns = int(0.2e9)
    weights = []
    for _ in range(60):
        driver.on_joint_cmd(np.full(7, 0.5, dtype=np.float32))
        clock[0] += DT_NS
        out = driver.tick()
        weights.append(arm.last_weight)
    assert "state_stale" in out["reason"] and out["joint_state"] is None
    assert weights[0] == pytest.approx(1.0 - DT_NS / 0.5e9) and weights[-1] == 0.0
    arm.age_ns = 0
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    clock[0] += DT_NS
    assert driver.tick()["weight"] == 0.0 and driver.armed is False
    assert operator_arm(driver)
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    clock[0] += DT_NS
    assert driver.tick()["weight"] > 0.0


def test_gripper_traffic_does_not_keep_a_silent_arm_stream_alive():
    """HWP-6: the lease belongs to joint_cmd. Gripper commands alone must not
    hold the arm on its last target after the arm's producer died."""
    clock = [0]
    driver, _, _ = _following(clock, lease_s=0.2)
    for _ in range(30):
        driver.on_gripper_cmd(0.5)
        clock[0] += DT_NS
        out = driver.tick()
    assert "lease_expired" in out["reason"] and driver.armed is False


def test_shutdown_releases_the_arm_gradually():
    """G1H-3: a node that stops while holding the arm ramps the weight to
    zero first; it never leaves the bus at full weight."""
    clock = [0]
    driver, arm, _ = _following(clock)
    start = len(arm.weight_log)

    def sleep(seconds: float) -> None:
        clock[0] += int(seconds * 1e9)

    driver.shutdown(sleep)
    released = arm.weight_log[start:]
    beat = DT_NS / 0.5e9
    assert released[-1] == 0.0
    steps = zip([1.0, *released], released, strict=False)
    assert all(0.0 <= w1 - w2 <= beat + 1e-9 for w1, w2 in steps)


def test_shutdown_of_an_idle_driver_returns_at_once():
    """G1H-3: with nothing to release there is nothing to wait for."""
    driver = attended(G1Driver(LoopbackArmBus(), LoopbackGripperBus(), now_ns=lambda: 0))
    driver.shutdown(lambda _: pytest.fail("must not wait"))


def test_a_real_arm_is_refused_until_the_other_joints_are_settled():
    """G1H-4: the arm_sdk weight also covers the left arm and the waist, which
    this driver does not command. It must not take a real arm like that."""
    with pytest.raises(HardwarePending, match="17 joints"):
        make_buses("eth0", "loopback")


@pytest.mark.parametrize("bad", [[np.nan] + [0.0] * 6, [0.3], [0.1] * 5, []])
def test_a_malformed_command_is_refused_and_does_not_renew_the_lease(bad):
    """HWP-5: a NaN, or one value broadcast to seven joints, never becomes a
    target, and a producer sending only that is as good as silent."""
    clock = [0]
    driver, arm, _ = _following(clock, lease_s=0.2)
    for _ in range(30):
        driver.on_joint_cmd(np.array(bad, dtype=np.float32))
        clock[0] += DT_NS
        out = driver.tick()
    assert np.all(np.isfinite(arm.target)) and np.allclose(arm.target, 0.0)
    assert driver.rejected == 30 and "lease_expired" in out["reason"]


def test_a_non_finite_gripper_command_is_refused():
    """HWP-5: the gripper keeps its last valid target."""
    clock = [0]
    driver, _, grip = _following(clock)
    driver.on_gripper_cmd(0.4)
    for bad in (float("nan"), [1.0, 0.0], [], "x"):
        driver.on_gripper_cmd(bad)
    driver.tick()
    assert grip.target == pytest.approx(0.4)


def test_a_late_command_cannot_renew_a_lease_that_already_ran_out():
    """HWP-6: the loop stalls past the lease and the queued command is handled
    before the next tick. It must not take the arm back."""
    clock = [0]
    driver, _, _ = _following(clock, lease_s=0.2)
    clock[0] += int(1e9)
    driver.on_joint_cmd(np.full(7, 0.5, dtype=np.float32))
    out = driver.tick()
    assert driver.armed is False and "lease_expired" in out["reason"]


def test_commands_before_the_first_state_are_not_kept_for_later():
    """HWP-6, HLT-6: the robot's first state does not arm, and nobody could before."""
    clock = [0]
    arm = LoopbackArmBus()
    arm.mode_machine = None
    driver = attended(G1Driver(arm, LoopbackGripperBus(), lease_s=0.2, now_ns=lambda: clock[0]))
    for _ in range(30):
        clock[0] += DT_NS
        driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
        driver.tick()
    arm.mode_machine = MODE_MACHINE_REQUIRED
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    assert driver.tick()["weight"] == 0.0 and not driver.armed and driver.target is None


def test_an_idle_driver_leaves_the_bus_alone():
    """G1H-3: until it is commanded the driver publishes nothing, so it cannot
    write weight 0 over another arm_sdk client."""
    arm = LoopbackArmBus()
    driver = attended(G1Driver(arm, LoopbackGripperBus(), now_ns=lambda: 0))
    for _ in range(5):
        driver.tick()
    assert arm.weight_log == []


def test_a_takeover_window_under_one_tick_is_refused():
    """G1H-3: it would move the weight from 0 to 1 in one beat."""
    with pytest.raises(ValueError, match="takeover_s"):
        attended(G1Driver(LoopbackArmBus(), LoopbackGripperBus(), takeover_s=0.0))


def test_every_change_of_reason_is_published():
    """HWP-6: the operator sees why the arm was released, not only the driver."""
    clock = [0]
    driver, _, _ = _following(clock, lease_s=0.2)
    infos = []
    for _ in range(40):
        clock[0] += DT_NS
        out = driver.tick()
        if "bridge_info" in out:
            infos.append(out["bridge_info"]["reason"])
    assert len(infos) == 1 and "lease_expired" in infos[0]


def test_a_reset_forgets_the_gripper_command():
    """TC-6: a gripper command from before the reset does not move the gripper
    after it; the next arm command alone leaves it where it is."""
    clock = [0]
    driver, _, grip = _following(clock)
    driver.on_gripper_cmd(1.0)
    driver.on_reset()
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    clock[0] += DT_NS
    driver.tick()
    assert grip.target != 1.0


def test_the_first_stop_signal_unwinds_and_later_ones_are_ignored():
    """G1H-3: SIGTERM skips `finally` by default, and a second signal would cut
    the release short."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    before = {each: signal.getsignal(each) for each in signals}
    try:
        stop_on_signals()
        with pytest.raises(SystemExit):
            signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)
    finally:
        for each, handler in before.items():
            signal.signal(each, handler)


@pytest.mark.parametrize("policy", sorted(BODY_HOLDS))
def test_held_joints_keep_the_pose_they_had_at_takeover(sdk, policy):
    """G1H-3/G1H-4: each option of issue #706. The held joints are sent their
    pose at takeover with gains until the weight is back at 0, then the next
    takeover reads them again. Legs are never commanded, and the waist only
    under the option that says so."""
    bus = Sdk2ArmBus("eth0", policy)

    def robot_at(q: float, tick: int) -> None:
        msg = _state(sdk, tick)
        for motor in msg.motor_state:
            motor.q = q
        bus._on_low_state(msg)

    def sent(weight: float):
        bus.write_arm(np.zeros(7, dtype=np.float32), weight, np.zeros(7))
        return sdk.published[-1][1].motor_cmd

    robot_at(0.3, 1)
    first = sent(0.02)
    robot_at(0.5, 2)
    later = sent(1.0)
    right_arm = range(G1_MOTOR_OFFSET, G1_MOTOR_OFFSET + 7)
    commanded = {i for i, slot in enumerate(later) if slot.kp}
    assert commanded == set(BODY_HOLDS[policy]) | set(right_arm)
    assert all(slots[i].q == 0.3 for slots in (first, later) for i in BODY_HOLDS[policy])
    assert all(later[i].kp == ARM_KP for i in BODY_HOLDS[policy])
    sent(0.0)
    assert all(sent(0.02)[i].q == 0.5 for i in BODY_HOLDS[policy])


def test_a_real_arm_opens_only_with_the_owners_choice(sdk, monkeypatch):
    """G1H-4/CON-13: the shipped choice is none; naming one opens the bus."""
    assert g1_driver.BODY_HOLD is None
    monkeypatch.setattr(g1_driver, "BODY_HOLD", "left_arm")
    arm, _ = make_buses("eth0", "loopback")
    assert isinstance(arm, Sdk2ArmBus)
