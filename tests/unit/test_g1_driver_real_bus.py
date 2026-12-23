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
import sys
import types

import numpy as np
import pytest

from aisle.nodes.g1_driver import (
    DT_NS,
    G1_MOTOR_OFFSET,
    G1_WEIGHT_SLOT,
    MODE_MACHINE_REQUIRED,
    G1Driver,
    LoopbackArmBus,
    LoopbackGripperBus,
    Sdk2ArmBus,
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
    bus = Sdk2ArmBus("eth0")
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
    bus = Sdk2ArmBus("eth0")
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
    bus = Sdk2ArmBus("eth0")
    assert bus.read_state()["q"] is None
    driver = G1Driver(bus, LoopbackGripperBus(), now_ns=lambda: 0)
    driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
    out = driver.tick()
    assert out["joint_state"] is None and "awaiting_state" in out["reason"]
    assert sdk.published == []


def test_real_bus_state_age_grows_until_the_robot_tick_moves(sdk):
    """HWP-7: the age counts from the last message whose robot tick moved, so
    a stopped stream and a repeated message both look old."""
    clock = [0]
    bus = Sdk2ArmBus("eth0", now_ns=lambda: clock[0])
    bus._on_low_state(_state(sdk, 1))
    clock[0] = 50
    assert bus.read_state()["age_ns"] == 50
    bus._on_low_state(_state(sdk, 1))  # same robot tick again
    assert bus.read_state()["age_ns"] == 50
    bus._on_low_state(_state(sdk, 2))
    assert bus.read_state()["age_ns"] == 0


def _following(clock, **kwargs):
    arm, grip = LoopbackArmBus(), LoopbackGripperBus()
    driver = G1Driver(arm, grip, takeover_s=0.5, now_ns=lambda: clock[0], **kwargs)
    while driver.weight < 1.0:
        driver.on_joint_cmd(np.zeros(7, dtype=np.float32))
        clock[0] += DT_NS
        driver.tick()
    return driver, arm, grip


def test_a_stopped_state_stream_releases_the_arm_and_latches():
    """HWP-8/G1H-3: when the robot state goes stale the driver stops
    following on old positions, releases over the takeover window, publishes
    no joint_state, and needs an explicit reset after the stream returns."""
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
    driver.on_reset()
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
    driver = G1Driver(LoopbackArmBus(), LoopbackGripperBus(), now_ns=lambda: 0)
    driver.shutdown(lambda _: pytest.fail("must not wait"))
