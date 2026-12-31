"""The halt contract on the SO-101 driver (SPEC 560 HLT-1, HLT-2, HLT-4 to HLT-6;
HWP-23; ADR-77). Loopback arm and a fake motor bus: `hardware_dry_run` only, no
time here is a stop time of the robot (HWP-21)."""

import json
import termios

import numpy as np
import pytest
from g1_operator import HERE, arm_request, attended, leave
from g1_operator import arm as operator_arm

from aisle.nodes.so101_driver import (
    DT_NS,
    GRIP_CLOSE_RAD,
    GRIP_OPEN_RAD,
    MAX_STEP_RAD,
    LerobotBus,
    LoopbackBus,
    SO101Driver,
    grip_to_rad,
)

pytestmark = pytest.mark.unit

HOME = np.array([0, 0, 0, 0, 0, GRIP_OPEN_RAD], dtype=np.float32)
FAR = np.array([1.5, 0, 0, 0, 0, 0], dtype=np.float32)


def request(halt_id="h1") -> str:
    return json.dumps({"halt_id": halt_id, "reason": "test", "goal_id": None, "stamp_ns": 1})


def operator_reset(halt_id="h1", operator="tester") -> str:
    body = {"halt_id": halt_id, "reason": "test", "operator": operator, "stamp_ns": 2}
    return json.dumps(body)


class Rig:
    def __init__(self, bus=None, present=True, **options):
        self.now = 10**9
        self.bus = bus or LoopbackBus(HOME)
        self.driver = SO101Driver(self.bus, now_ns=lambda: self.now, **options)
        self.answers, self.infos = [], []
        self.step()
        if present:
            attended(self.driver)

    def step(self, joints=None, grip=None):
        self.now += DT_NS
        if joints is not None:
            self.driver.on_joint_cmd(joints)
        if grip is not None:
            self.driver.on_gripper_cmd([grip])
        out = self.driver.tick()
        self.answers += out["halt_done"]
        if "bridge_info" in out:
            self.infos.append(out["bridge_info"])
        return out

    def run(self, ticks, joints=None, grip=None):
        return [self.step(joints, grip) for _ in range(ticks)]

    @property
    def outcomes(self):
        return [(a["halt_id"], a["outcome"]) for a in self.answers]


@pytest.fixture
def moving():
    rig = Rig()
    rig.run(10, FAR)
    assert rig.bus.torque and 0.1 < rig.bus.q[0] < 1.0
    return rig


class Dead(LoopbackBus):
    """A bus whose cable can be pulled."""

    def __init__(self, home=HOME):
        super().__init__(home)
        self.broken: set[str] = set()

    def _try(self, name, *args):
        if name in self.broken or "all" in self.broken:
            raise ConnectionError(f"no status packet: {name}")
        return getattr(super(), name)(*args)

    def read_positions(self):
        return self._try("read_positions")

    def write_positions(self, q_cmd):
        self._try("write_positions", q_cmd)

    def take(self, q):
        self._try("take", q)

    def let_go(self):
        self._try("let_go")


# -- HLT-1, HLT-2: stop and hold ------------------------------------------
def test_a_halt_in_full_motion_stops_the_arm_and_holds_it(moving):
    """HLT-1, HLT-2: within one step of where it was, torque on, rest measured."""
    at = moving.bus.q[0]
    moving.driver.on_halt(request())
    moving.run(40, FAR)
    assert moving.outcomes == [("h1", "held")]
    answer = moving.answers[0]
    assert answer["t_at_rest_ns"] > answer["t_received_ns"]
    assert len(answer["final_joint_state"]) == 6
    assert abs(moving.bus.q[0] - at) <= MAX_STEP_RAD + 1e-6
    assert moving.bus.torque


def test_nothing_moves_a_halted_arm_or_gripper_before_an_operator_reset(moving):
    """HLT-1, HLT-4: commands are ignored, and a plain reset is refused."""
    moving.driver.on_halt(request())
    moving.run(30)
    held = moving.bus.q.copy()
    payload, meta = moving.driver.on_reset("r1")
    assert "HLT-4" in payload["reason"] and meta["request_id"] == "r1"
    moving.run(50, FAR, 1.0)
    assert np.allclose(moving.bus.q, held)
    assert moving.driver.halted


@pytest.mark.parametrize("raw", [None, "", "{", "[]", '{"halt_id": 3}', b"\xff"])
def test_a_halt_that_cannot_be_parsed_stops_the_arm(moving, raw):
    """HLT-1, HLT-2: answered with a null id, which the operator can name."""
    moving.driver.on_halt(raw)
    moving.run(40, FAR)
    assert moving.outcomes == [(None, "held")]
    assert moving.driver.on_operator_reset(operator_reset(None))


def test_a_second_halt_does_not_start_the_motion_again(moving):
    """HLT-1: both are answered, and the arm stays where the first one stopped it."""
    moving.driver.on_halt(request("a"))
    moving.run(5)
    goal = moving.driver.goal.copy()
    moving.driver.on_halt(request("b"))
    moving.run(30)
    assert moving.outcomes == [("a", "held"), ("b", "held")]
    assert np.array_equal(moving.driver.goal, goal)


def test_a_halted_arm_that_sags_is_not_followed_down():
    """HLT-1: the goal is written again as it was, not from the measured arm: a
    loaded arm would sink a little further each tick."""

    class Sagging(LoopbackBus):
        def read_positions(self):
            q = super().read_positions()
            q[1] -= 0.04
            return q

    rig = Rig(Sagging(HOME))
    rig.run(20, HOME)
    rig.driver.on_halt(request())
    goal = rig.driver.goal.copy()
    rig.run(200)
    assert np.array_equal(rig.driver.goal, goal)
    assert rig.outcomes == [("h1", "held")]


def test_a_moving_gripper_stops_and_a_standing_one_keeps_its_grip():
    """HLT-1: keep the gripper where it is, and what it holds."""
    rig = Rig()
    rig.run(10, HOME, 1.0)
    at = rig.bus.q[5]
    assert GRIP_CLOSE_RAD < at < GRIP_OPEN_RAD
    rig.driver.on_halt(request())
    rig.run(40)
    assert abs(rig.bus.q[5] - at) <= MAX_STEP_RAD + 1e-6

    class Box(LoopbackBus):
        def read_positions(self):
            super().read_positions()
            self.q[5] = max(self.q[5], 0.6)
            return self.q.copy()

    rig = Rig(Box(HOME))
    rig.run(60, HOME, 1.0)
    pressing = rig.driver.goal[5]
    assert pressing < 0.6
    rig.driver.on_halt(request())
    rig.run(40)
    assert rig.driver.goal[5] == pressing


def test_an_opening_that_does_not_show_yet_is_taken_back():
    """HLT-1: or the load would drop after the halt."""

    class Late(LoopbackBus):
        def read_positions(self):
            super().read_positions()
            self.q[5] = 0.6
            return self.q.copy()

    rig = Rig(Late(HOME))
    rig.run(30, HOME, 1.0)
    pressing = rig.driver.goal[5]
    rig.run(3, HOME, 0.0)
    assert rig.driver.goal[5] > 0.6
    rig.driver.on_halt(request())
    rig.step()
    assert rig.driver.goal[5] == pressing


def test_an_arm_that_does_not_come_to_rest_is_not_stopped():
    """HLT-2: `not_stopped`, no time of rest, and still held."""

    class Shaking(LoopbackBus):
        n = 0

        def read_positions(self):
            self.n += 1
            q = super().read_positions()
            q[2] += 0.02 * (self.n % 2)
            return q

    rig = Rig(Shaking(HOME), halt_timeout_s=0.5)
    rig.run(10, HOME)
    rig.driver.on_halt(request())
    rig.run(60)
    assert rig.outcomes == [("h1", "not_stopped")]
    assert rig.answers[0]["t_at_rest_ns"] is None
    assert rig.bus.torque


def test_an_arm_the_driver_does_not_have_is_not_reported_as_held():
    """HLT-2: armed, but no command had taken it; the halt does not take it either."""
    rig = Rig()
    rig.driver.on_halt(request())
    rig.run(20, FAR)
    assert rig.outcomes == [("h1", "released")]
    assert not rig.bus.torque and not rig.driver.armed


# -- faults of the bus ----------------------------------------------------
@pytest.mark.parametrize("broken", ["read_positions", "write_positions"])
def test_a_bus_that_stays_silent_ends_a_hold_and_says_so(broken):
    """HLT-2: robot state stale: `released` with the reason, also after `held`."""
    bus = Dead()
    rig = Rig(bus)
    rig.run(10, FAR)
    rig.driver.on_halt(request())
    rig.run(30)
    bus.broken = {broken}
    rig.run(35)
    assert rig.outcomes == [("h1", "held"), ("h1", "released")]
    assert "state_stale" in rig.answers[-1]["reason"]
    assert not bus.torque and not rig.driver.armed


def test_one_lost_packet_changes_nothing(moving):
    bus = Dead()
    rig = Rig(bus)
    rig.run(5, FAR)
    bus.broken = {"all"}
    out = rig.step(FAR)
    assert out["joint_state"] is None and out["gripper_state"] is None  # HWP-6
    bus.broken = set()
    rig.run(5, FAR)
    assert rig.driver.armed and bus.torque


def test_motors_that_do_not_confirm_the_release_are_reported_and_tried_again():
    """HLT-2: servos keep holding by themselves when the cable is out."""
    bus = Dead()
    rig = Rig(bus)
    rig.run(10, FAR)
    rig.driver.on_halt(request())
    bus.broken = {"all"}
    rig.run(35)
    assert rig.outcomes == [("h1", "released")]
    assert "may still hold" in rig.answers[0]["reason"]
    assert "may still hold" in rig.infos[-1]["reason"]
    bus.broken = set()
    rig.step()
    assert not bus.torque and "may still hold" not in rig.infos[-1]["reason"]


def test_a_release_that_is_not_confirmed_keeps_the_driver_disarmed():
    """HLT-6: the motors may still hold an old goal."""
    bus = Dead()
    rig = Rig(bus)
    rig.run(10, FAR)
    bus.broken = {"all"}
    rig.run(35)
    bus.broken = {"let_go"}  # the arm answers again, the release does not
    rig.run(3)
    assert not rig.driver.halted and not operator_arm(rig.driver)
    bus.broken = set()
    rig.step()
    assert operator_arm(rig.driver)


def test_a_takeover_that_fails_half_way_is_started_again_from_the_measured_arm():
    """HLT-6: never torque on a goal that was not confirmed."""
    bus = Dead()
    rig = Rig(bus)
    bus.broken = {"take"}
    rig.run(3, FAR)
    assert rig.driver.armed and not bus.torque
    bus.broken = set()
    rig.step(FAR)
    assert bus.torque and bus.q[0] <= MAX_STEP_RAD + 1e-6


def test_motors_that_a_failed_takeover_left_on_are_switched_off():
    """HLT-6: some may be on although the takeover reported a failure."""

    class Half(LoopbackBus):
        def take(self, q):
            super().take(q)
            raise ConnectionError("no status packet")

    rig = Rig(Half(HOME))
    rig.run(35, FAR)
    assert not rig.driver.armed and not rig.bus.torque


# -- HLT-4 to HLT-6: the operator -----------------------------------------
def test_without_an_operator_the_motors_stay_off():
    """HLT-5, HLT-6: neither commands nor a plain reset nor presence alone."""
    rig = Rig(present=False)
    rig.run(20, FAR, 1.0)
    payload, _ = rig.driver.on_reset()
    assert "HLT-6" in payload["reason"]
    rig.run(20, FAR, 1.0)
    rig.driver.on_operator_present(HERE)
    rig.run(20, FAR, 1.0)
    assert not rig.bus.torque and rig.bus.takes == 0
    assert np.array_equal(rig.bus.q, HOME)


def test_arming_alone_moves_nothing_and_the_takeover_starts_where_the_arm_is():
    """HLT-6."""
    away = HOME + np.float32(0.3)
    rig = Rig(LoopbackBus(away))
    rig.run(20)
    assert rig.driver.armed and rig.bus.takes == 0
    rig.step(away)
    assert rig.bus.torque and np.allclose(rig.bus.q, away)


def test_a_gripper_command_alone_does_not_let_the_arm_sag():
    """The arm's goal stays where it was taken."""

    class Loaded(LoopbackBus):
        def read_positions(self):
            q = super().read_positions()
            q[1] -= 0.01 * self.torque  # it gives a little once it is held
            return q

    rig = Rig(Loaded(HOME))
    rig.run(50, grip=0.5)
    assert np.allclose(rig.driver.goal[:5], 0.0)


def test_a_console_that_vanishes_halts_and_holds_the_arm(moving):
    """HLT-5."""
    leave(moving.driver)
    moving.run(150, FAR)
    [(halt_id, outcome)] = moving.outcomes
    assert halt_id.startswith("operator-absent-") and outcome == "held"
    assert moving.bus.torque
    moving.driver.on_operator_present(HERE)
    assert moving.driver.halted


def test_a_driver_that_only_waits_is_disarmed_when_the_operator_leaves():
    """HLT-5, HLT-6."""
    rig = Rig()
    leave(rig.driver)
    rig.run(110)
    assert not rig.driver.armed and not rig.driver.halted and rig.answers == []


def test_only_the_operators_reset_lets_go_and_no_command_takes_the_arm_back(moving):
    """HLT-4, HLT-6: torque off, disarmed, and armed again by a new `operator_arm`."""
    moving.driver.on_halt(request())
    assert not moving.driver.on_operator_reset(operator_reset())  # not answered yet
    moving.run(30)
    old = arm_request(moving.driver)
    assert not moving.driver.on_operator_reset(operator_reset("other"))
    assert moving.driver.on_operator_reset(operator_reset())
    moving.run(20, FAR)
    assert not moving.bus.torque and not moving.driver.armed
    assert not moving.driver.on_operator_arm(old)
    assert operator_arm(moving.driver)
    moving.run(20, FAR)
    assert moving.bus.torque


def test_arming_needs_a_fresh_arm():
    """HLT-6: the driver sees no fault."""
    bus = Dead()
    rig = Rig(bus, present=False)
    bus.broken = {"read_positions"}
    rig.run(35)
    assert not operator_arm(rig.driver)
    bus.broken = set()
    rig.step()
    assert operator_arm(rig.driver)


def test_a_plain_reset_while_armed_changes_nothing_else(moving):
    """HLT-6, TC-6: refused, as before."""
    payload, _ = moving.driver.on_reset("r")
    assert payload["refused"] and "teleport" in payload["reason"]
    before = moving.bus.q[0]
    moving.run(5)
    assert moving.driver.armed and moving.bus.q[0] > before


def test_bridge_info_carries_what_the_console_needs(moving):
    """HLT-5, HLT-6."""
    first, last = moving.infos[0], moving.infos[-1]
    assert (first["armed"], first["halted"]) == (False, False) and first["disarm_id"]
    assert (last["armed"], last["disarm_id"], last["reason"]) == (True, None, None)
    assert first["backend"] == "so101-hardware"


@pytest.mark.parametrize(
    "joints", [[0.1], [np.nan] * 5, "x", [np.inf, 0, 0, 0, 0]], ids=["short", "nan", "text", "inf"]
)
def test_a_broken_command_is_refused(joints):
    rig = Rig()
    rig.driver.on_joint_cmd(joints)
    rig.driver.on_gripper_cmd([np.nan])
    rig.step()
    assert rig.driver.rejected == 2 and rig.bus.takes == 0


def test_a_shutdown_lets_go_and_does_not_call_it_a_hold(moving):
    """HLT-2: an open halt is answered `released`; an answered one keeps its answer."""
    moving.driver.on_halt(request())
    [answer] = moving.driver.shutdown()
    assert answer["outcome"] == "released" and "shutdown" in answer["reason"]
    assert not moving.bus.torque
    held = Rig()
    held.run(5, HOME)
    held.driver.on_halt(request())
    held.run(30)
    assert held.outcomes == [("h1", "held")]
    assert held.driver.shutdown() == [] and not held.bus.torque


# -- the real motor bus, faked at lerobot's surface -----------------------
class Port:
    is_using = False


class Motors:
    """The calls of lerobot 0.3.2's FeetechMotorsBus that the driver makes, with the
    SDK's habit of leaving its port busy after an exception."""

    def __init__(self, calibrated=True):
        self.is_calibrated = calibrated
        self.port_handler = Port()
        self.raises: dict[str, BaseException] = {}  # by motor or register, once
        self.dead: set[str] = set()  # motors that never answer
        self.on = dict.fromkeys((*ARM, "gripper"), 1)  # as a killed driver leaves them
        self.is_connected = False
        self.calls = []

    def _packet(self, *names):
        if self.port_handler.is_using:
            raise ConnectionError("[TxRxResult] Port is in use!")
        for name in names:
            if name in self.raises:
                self.port_handler.is_using = True
                raise self.raises.pop(name)
            if name in self.dead:
                raise ConnectionError(f"no status packet from {name}")

    def connect(self, handshake=True):
        self.is_connected = True
        self.calls.append(("connect", handshake))
        if handshake:
            self._packet(*self.on)

    def disconnect(self, disable_torque=True):
        assert self.is_connected
        self.is_connected = False
        self.calls.append(("disconnect", disable_torque))

    def configure_motors(self):
        self.calls.append(("configure",))

    def disable_torque(self, motors=None, num_retry=0):
        self._packet(motors)
        self.on[motors] = 0
        self.calls.append(("torque", False))

    def enable_torque(self, motors=None, num_retry=0):
        self._packet(*self.on)
        self.on = dict.fromkeys(self.on, 1)
        self.calls.append(("torque", True))

    def write(self, name, motor, value, *, normalize=True, num_retry=0):
        self._packet(name, motor)
        self.calls.append((name, motor, value))

    def sync_write(self, name, values, *, normalize=True, num_retry=0):
        self._packet(name)
        self.calls.append((name, values))

    def sync_read(self, name, motors=None, *, normalize=True, num_retry=0):
        self._packet(name, *self.on)
        if name == "Torque_Enable":
            return dict(self.on)
        return {**dict.fromkeys(ARM, 90.0), "gripper": 100.0}


ARM = ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll")


def test_the_real_bus_never_switches_the_motors_on_by_connecting():
    """HLT-6: lerobot's own connect() ends with torque on."""
    motors = Motors()
    LerobotBus(motors)
    assert motors.calls[:7] == [("connect", False)] + [("torque", False)] * 6
    assert ("torque", True) not in motors.calls and not any(motors.on.values())


def test_the_real_bus_refuses_an_arm_without_calibration():
    """lerobot would ask on a keyboard that a node does not have."""
    motors = Motors(calibrated=False)
    with pytest.raises(RuntimeError, match="calibrat"):
        LerobotBus(motors)
    assert not any(motors.on.values()) and not motors.is_connected


def test_the_real_takeover_confirms_every_goal_before_torque():
    """HLT-6: a motor that got no new goal would jump to its last one."""
    motors = Motors()
    bus = LerobotBus(motors)
    motors.calls.clear()
    q = bus.read_positions()
    assert q[:5] == pytest.approx(np.pi / 2) and q[5] == pytest.approx(grip_to_rad(0.0))
    bus.take(q)
    names = [call[:2] for call in motors.calls]
    assert names == [*(("Goal_Position", n) for n in (*ARM, "gripper")), ("torque", True)]
    bus.let_go()
    assert motors.calls[-1] == ("torque", False)


def test_one_dead_motor_does_not_keep_the_others_on():
    """HLT-2, HLT-6: at the start, on a release and at the end; and the release is
    not called confirmed."""
    motors = Motors()
    motors.dead = {"shoulder_pan"}
    with pytest.raises(ConnectionError, match="shoulder_pan"):
        LerobotBus(motors)
    assert [m for m, on in motors.on.items() if on] == ["shoulder_pan"]
    assert not motors.is_connected
    motors.dead = set()
    bus = LerobotBus(motors)
    for release in (bus.let_go, bus.disconnect):
        bus.take(bus.read_positions())
        motors.dead = {"elbow_flex"}
        with pytest.raises(ConnectionError, match="elbow_flex"):
            release()
        assert [m for m, on in motors.on.items() if on] == ["elbow_flex"]
        motors.dead = set()
    assert not motors.is_connected


@pytest.mark.parametrize(
    "error", [OSError("multiple access on port?"), termios.error(6, "not configured")]
)
def test_an_exception_inside_a_packet_does_not_block_the_port(error):
    """The SDK leaves its port busy, and the motors could not be switched off."""
    motors = Motors()
    rig = Rig(LerobotBus(motors))
    here = np.full(5, np.pi / 2)
    rig.run(5, here)
    motors.raises = {"Present_Position": error}
    rig.run(5, here)
    assert rig.driver.armed and all(motors.on.values())
    motors.raises = {"shoulder_lift": error}  # the unplugged moment, during a release
    rig.driver.on_halt(request())
    rig.run(20)
    assert rig.driver.shutdown() == [] and rig.outcomes == [("h1", "held")]
    assert not any(motors.on.values())


def test_a_stop_signal_inside_a_packet_does_not_block_the_port():
    """SystemExit from the signal handler can come at any point."""
    motors = Motors()
    rig = Rig(LerobotBus(motors))
    rig.run(5, np.full(5, np.pi / 2))
    motors.raises = {"Present_Position": SystemExit(143)}
    with pytest.raises(SystemExit):
        rig.step()
    rig.driver.shutdown()
    assert not any(motors.on.values())


@pytest.mark.parametrize("halted", [False, True])
def test_a_motor_that_switched_itself_off_is_not_a_hold(halted):
    """HLT-2: a position read does not show it, and the arm may even lie still."""
    motors = Motors()
    rig = Rig(LerobotBus(motors))
    rig.run(20, np.full(5, np.pi / 2))
    if halted:
        rig.driver.on_halt(request())
        rig.run(20)
        assert rig.outcomes == [("h1", "held")]
    motors.on["shoulder_lift"] = 0
    if not halted:
        rig.driver.on_halt(request())
    rig.run(20)
    assert rig.outcomes[-1] == ("h1", "released")
    assert "motor_off: shoulder_lift" in rig.answers[-1]["reason"]
    assert not any(motors.on.values())


def test_a_pulled_cable_takes_back_the_hold_and_says_what_the_motors_may_do():
    """HLT-2: termios.error on every call from then on."""
    motors = Motors()
    rig = Rig(LerobotBus(motors))
    rig.run(5, np.full(5, np.pi / 2))
    rig.driver.on_halt(request())
    rig.run(20)

    def gone(*_names):
        raise termios.error(6, "Device not configured")

    motors._packet = gone
    rig.run(35)
    assert rig.outcomes == [("h1", "held"), ("h1", "released")]
    assert "may still hold" in rig.answers[-1]["reason"]


def test_a_goal_that_was_not_sent_is_not_held(moving):
    """HLT-1: the halt would otherwise start one more step."""
    sent = moving.driver.goal.copy()
    write = moving.bus.write_positions
    moving.bus.write_positions = lambda _q: (_ for _ in ()).throw(ConnectionError("lost"))
    moving.step(FAR)
    moving.bus.write_positions = write
    moving.driver.on_halt(request())
    moving.run(5)
    assert np.array_equal(moving.driver.goal[:5], sent[:5])
