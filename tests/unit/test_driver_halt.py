"""The halt contract on the G1 driver (SPEC 560 HLT-1, HLT-2; HWP-23; ADR-77).
Loopback and simulated arms: `hardware_dry_run` only, no time here is a stop
time of the robot (HWP-21)."""

import json

import numpy as np
import pyarrow as pa
import pytest
from g1_operator import arm as operator_arm
from g1_operator import attended

from aisle.hardware.halt import RestDetector, halt_id_of, halt_text, stop_credited
from aisle.hardware.sysid_rehearsal import SimulatedArm, random_truth
from aisle.nodes.budget_guard import load_limits
from aisle.nodes.g1_driver import (
    DT_NS,
    MAX_LEAD_RAD,
    MAX_STEP_RAD,
    G1Driver,
    LoopbackArmBus,
    LoopbackGripperBus,
)

pytestmark = pytest.mark.unit

HOME = np.array(load_limits("g1_right").fallback_qpos[:7], dtype=np.float32)
FAR = HOME + np.array([0.6, *[0.0] * 6], dtype=np.float32)


def request(halt_id="h1") -> str:
    return json.dumps({"halt_id": halt_id, "reason": "test", "goal_id": None, "stamp_ns": 1})


def operator_reset(halt_id="h1", operator="tester") -> str:
    body = {"halt_id": halt_id, "reason": "test", "operator": operator, "stamp_ns": 2}
    return json.dumps(body)


class Rig:
    def __init__(self, simulated=False, **options):
        self.now = 10**9
        clock = lambda: self.now  # noqa: E731
        if simulated:
            self.arm = SimulatedArm(random_truth(3), HOME, 3, clock)
        else:
            self.arm = LoopbackArmBus(now_ns=clock)
            self.arm.q = self.arm.target = HOME.copy()
        self.grip = LoopbackGripperBus()
        self.driver = attended(G1Driver(self.arm, self.grip, now_ns=clock, **options))
        self.answers = []

    def step(self, joints=None, grip=None):
        self.now += DT_NS
        if joints is not None:
            self.driver.on_joint_cmd(joints)
        if grip is not None:
            self.driver.on_gripper_cmd(grip)
        out = self.driver.tick()
        self.answers += out["halt_done"]
        return out

    def run(self, ticks, joints=None, grip=None):
        return [self.step(joints, grip) for _ in range(ticks)]

    def ramp(self, ticks, grip=None):
        """Toward FAR at the driver's top speed, as a planned path does."""
        for n in range(1, ticks + 1):
            self.goal = HOME.copy()
            self.goal[0] += n * MAX_STEP_RAD
            self.step(self.goal, grip)

    @property
    def outcomes(self):
        return [(a["halt_id"], a["outcome"]) for a in self.answers]


class Box(LoopbackGripperBus):
    """The fingers stop at a box and obey `lag` ticks late."""

    def __init__(self, lag):
        super().__init__()
        self.on_the_way = [0.0] * lag

    def write(self, grip):
        self.on_the_way.append(grip)
        super().write(self.on_the_way.pop(0))

    def read(self):
        self.q = min(super().read(), 0.7)
        return self.q


@pytest.fixture
def moving():
    """In full motion, at the driver's top speed."""
    rig = Rig()
    rig.run(60, HOME)
    rig.ramp(10)
    return rig


def test_a_halt_in_full_motion_stops_the_arm_and_holds_it(moving):
    """HLT-1, HLT-2, HWP-23: and the producer is dead afterwards."""
    asked = moving.now
    where = moving.driver.ref.copy()
    moving.driver.on_halt(request())
    outs = moving.run(400)  # 4 s of silence, twenty leases
    assert moving.outcomes == [("h1", "held")]
    answer = moving.answers[0]
    assert answer["t_received_ns"] == asked < answer["t_at_rest_ns"]
    assert len(answer["final_joint_state"]) == 9
    assert np.abs(moving.arm.q - where).max() < 1e-6
    assert all(out["weight"] == 1.0 for out in outs) and moving.arm.last_weight == 1.0
    assert "halted" in moving.driver.reason


def test_nothing_moves_a_halted_arm_or_gripper_before_a_reset(moving):
    """HLT-1: commands are ignored, also from a producer that goes on."""
    moving.run(40, moving.goal, 0.6)
    moving.driver.on_halt(request())
    where, grip = moving.driver.ref.copy(), moving.grip.target
    moving.run(100, HOME, 0.0)
    assert np.abs(moving.arm.q - where).max() < 1e-6
    assert moving.grip.target == grip == pytest.approx(0.6)


def test_a_standing_gripper_keeps_its_grip_and_a_moving_one_stops():
    """HLT-1: writing back the measured position would let a load go."""

    rig = Rig()
    rig.driver.gripper = rig.grip = Box(0)
    rig.run(60, HOME, 1.0)
    rig.driver.on_halt(request())
    rig.run(20)
    assert rig.grip.q == pytest.approx(0.7) and rig.grip.target == 1.0

    rig = Rig()
    rig.run(60, HOME)
    rig.run(4, HOME, 1.0)
    at = rig.driver._grip_seen[-1]
    rig.driver.on_halt(request())
    rig.run(50)
    assert 0.0 < at < 1.0 and rig.grip.q == pytest.approx(at)


@pytest.mark.parametrize(
    "raw", [None, "", "{", "[]", "7", "{}", '{"halt_id": 3}', b"\xff", "[" * 100_000, 5]
)
def test_a_halt_that_cannot_be_parsed_stops_the_arm(moving, raw):
    """HLT-1, HLT-2: and is answered, without an id."""
    moving.driver.on_halt(raw)
    moving.run(60, FAR)
    assert moving.outcomes == [(None, "held")]


def test_an_opening_that_was_not_applied_yet_does_not_happen_after_the_halt():
    """HLT-1: the last command before a halt must not drop the box."""
    for lag in (0, 3):
        rig = Rig()
        rig.driver.gripper = rig.grip = Box(lag)
        rig.run(80, HOME, 1.0)
        for _ in range(lag):  # sent, and the fingers do not show it yet
            rig.step(HOME, 0.0)
        rig.driver.on_gripper_cmd(0.0)
        rig.driver.on_halt(request())
        rig.run(60)
        assert rig.grip.q == pytest.approx(0.7) and rig.grip.target == 1.0, lag


def test_a_halt_on_a_released_arm_does_not_open_the_gripper():
    """HLT-1: the driver took this command but never passed it on."""
    rig = Rig()
    rig.driver.gripper = rig.grip = Box(0)
    rig.run(80, HOME, 1.0)
    rig.run(80)  # the arm's producer is silent: the lease ends
    for _ in range(20):
        rig.step(grip=0.0)
    assert not rig.driver.armed
    rig.driver.on_halt(request())
    rig.run(60)
    assert rig.grip.q == pytest.approx(0.7)


def test_a_broken_arrow_message_is_still_a_halt():
    """HLT-1: reading the payload never raises."""
    assert halt_text(pa.array([request()])) == request()
    assert halt_id_of(halt_text(pa.array([request("x")]))) == "x"
    for broken in (pa.array([], pa.string()), pa.array([None], pa.string()), None, 3):
        assert halt_id_of(halt_text(broken)) is None


def test_two_halts_in_one_tick_are_one_stop_with_two_answers(moving):
    """HLT-1, HWP-23: the second neither restarts the motion nor the bound."""
    moving.driver.on_halt(request("a"))
    moving.driver.on_halt(request("b"))
    moving.run(60)
    first, second = moving.answers
    assert moving.outcomes == [("a", "held"), ("b", "held")]
    assert first["t_at_rest_ns"] == second["t_at_rest_ns"]
    moving.driver.on_halt(request("late"))
    before = moving.arm.q.copy()
    moving.step()
    assert moving.outcomes[2:] == [("late", "held")]
    late = moving.answers[2]
    assert late["t_at_rest_ns"] >= late["t_received_ns"] > first["t_at_rest_ns"]
    assert (moving.arm.q == before).all()


def test_a_halt_during_the_takeover_ramp_ends_in_a_full_hold():
    """HWP-23, G1H-3: half a weight would leave the arm to two controllers."""
    rig = Rig()
    rig.run(20, HOME)
    assert 0.0 < rig.driver.weight < 1.0
    rig.driver.on_halt(request())
    weights = [out["weight"] for out in rig.run(100)]
    assert rig.outcomes == [("h1", "held")] and weights[-1] == 1.0
    assert max(np.diff(weights)) <= DT_NS / rig.driver.takeover_ns + 1e-9
    assert rig.answers[0]["final_joint_state"][:7] == pytest.approx(HOME.tolist(), abs=1e-6)


def test_a_halt_during_a_reset_takes_the_arm_back_into_a_hold(moving):
    """HWP-23: a reset lets the arm go over half a second."""
    moving.driver.on_reset("r1")
    moving.run(10)
    assert 0.0 < moving.driver.weight < 1.0
    moving.driver.on_halt(request())
    moving.run(100)
    assert moving.outcomes == [("h1", "held")] and moving.driver.weight == 1.0


def test_a_halt_during_a_reset_does_not_pull_the_arm_back():
    """HLT-1: the robot's own controller has moved it meanwhile."""
    rig = Rig()
    rig.run(60, HOME)
    rig.driver.on_reset("r1")
    rig.run(25)
    rig.arm.q = rig.arm.target = HOME + np.float32(0.1)
    rig.driver.on_halt(request())
    rig.run(100)
    assert rig.outcomes == [("h1", "held")]
    assert rig.arm.q == pytest.approx(HOME + 0.1, abs=1e-5)


def test_the_operators_reset_lets_go_and_no_command_takes_the_arm_back(moving):
    """HLT-1, HLT-4: whatever the halt was for may still be sending. The `held`
    that was reported before is not taken back."""
    moving.driver.on_halt(request())
    moving.run(60)
    where = moving.arm.q.copy()
    assert moving.driver.on_operator_reset(operator_reset())
    moving.run(100, HOME, 0.0)
    assert moving.outcomes == [("h1", "held")] and not moving.driver.halted
    assert moving.driver.weight == 0.0 and moving.arm.q == pytest.approx(where, abs=1e-6)
    moving.driver.on_reset("r1")
    moving.run(80, moving.arm.q.copy())
    assert moving.driver.weight == 0.0  # HLT-6: a plain reset arms nothing
    assert operator_arm(moving.driver)
    moving.run(80, moving.arm.q.copy())
    assert moving.driver.weight == 1.0


def test_a_halt_while_the_operators_reset_lets_go_holds_again(moving):
    """HLT-1: the operator sees the arm drop and presses a key."""
    moving.driver.on_halt(request())
    moving.run(60)
    moving.driver.on_operator_reset(operator_reset())
    moving.run(10)
    assert 0.0 < moving.driver.weight < 1.0
    moving.driver.on_halt(request("h2"))
    moving.run(100)
    assert moving.outcomes[-1] == ("h2", "held") and moving.driver.weight == 1.0


def test_a_halt_after_the_arm_was_let_go_does_not_take_it(moving):
    """HLT-2: there is nothing to hold, and it says so."""
    moving.driver.on_halt(request())
    moving.run(60)
    moving.driver.on_operator_reset(operator_reset())
    moving.run(100, HOME)
    moving.driver.on_halt(request("h2"))
    moving.run(60, HOME)
    assert moving.outcomes[-1] == ("h2", "released") and moving.driver.weight == 0.0
    assert moving.driver.on_operator_reset(operator_reset("h2"))
    moving.run(60, HOME)
    assert moving.driver.weight == 0.0


def test_a_reset_does_not_end_a_newer_halt(moving):
    """HLT-4: neither before its answer nor after, when it names the older one."""
    moving.driver.on_halt(request())
    moving.run(60)
    moving.driver.on_halt(request("h2"))
    assert not moving.driver.on_operator_reset(operator_reset())
    assert not moving.driver.on_operator_reset(operator_reset("h2"))
    moving.run(60)
    assert not moving.driver.on_operator_reset(operator_reset())
    assert moving.driver.on_operator_reset(operator_reset("h2"))


def test_a_stale_robot_state_is_a_release_and_says_so(moving):
    """HLT-2, HWP-23: before the halt, and as a hold that is lost later."""
    moving.arm.age_ns = 300_000_000
    moving.driver.on_halt(request())
    moving.run(60)
    assert moving.outcomes == [("h1", "released")] and "state_stale" in moving.answers[0]["reason"]
    assert moving.answers[0]["t_at_rest_ns"] is None
    assert moving.answers[0]["final_joint_state"] is None

    rig = Rig()
    rig.run(60, HOME)
    rig.driver.on_halt(request())
    rig.run(60)
    rig.arm.age_ns = 300_000_000
    rig.run(60)
    assert rig.outcomes == [("h1", "held"), ("h1", "released")]
    assert rig.driver.weight == 0.0


@pytest.mark.parametrize("why", ["lease_expired", "mode_mismatch", "never_taken"])
def test_an_arm_the_driver_does_not_have_is_not_reported_as_held(why):
    """HLT-2: and a command after the halt does not take it."""
    rig = Rig()
    if why != "never_taken":
        rig.run(60, HOME)
    if why == "lease_expired":
        rig.now += 10**9
    if why == "mode_mismatch":
        rig.arm.mode_machine = 4
    rig.driver.on_halt(request())
    rig.run(80, FAR)
    assert rig.outcomes == [("h1", "released")] and rig.driver.weight == 0.0
    assert ("did not have" if why == "never_taken" else why) in rig.answers[0]["reason"]
    assert np.abs(rig.arm.q - HOME).max() < 1e-6


def test_an_arm_that_does_not_come_to_rest_is_not_stopped():
    """HLT-2: rest is measured. A commanded standstill is no evidence."""

    class Swinging(LoopbackArmBus):
        def read_state(self):
            state = super().read_state()
            swing = 0.02 * np.sin(self._now_ns() / 1e9 * 20)
            return {**state, "q": state["q"] + np.float32(swing)}

    rig = Rig(halt_timeout_s=1.0)
    rig.driver.arm = rig.arm = Swinging(now_ns=lambda: rig.now)
    rig.arm.q = rig.arm.target = HOME.copy()
    rig.run(60, HOME)
    asked = rig.now
    rig.driver.on_halt(request("a"))
    rig.run(50)
    rig.driver.on_halt(request("b"))  # does not restart the bound
    rig.run(49)
    assert rig.answers == []
    rig.run(2)
    assert rig.outcomes == [("a", "not_stopped"), ("b", "not_stopped")]
    assert rig.now - asked <= 1.02e9
    assert rig.answers[0]["t_at_rest_ns"] is None and rig.driver.weight == 1.0


def test_a_pushed_arm_yields_and_does_not_spring_back(moving):
    """HLT-1: a halt never starts a motion; the torque limit stays."""
    moving.driver.on_halt(request())
    moving.run(60)
    held = moving.driver.ref.copy()
    pushed = held + np.array([0.0, 0.5, *[0.0] * 5], dtype=np.float32)
    moving.arm.STEP_RAD = 0.0  # someone holds the arm there
    moving.arm.q = pushed.copy()
    moving.run(20)
    assert np.abs(moving.driver.ref - pushed).max() <= MAX_LEAD_RAD + 1e-6
    moving.arm.STEP_RAD = 0.05
    moving.run(100)
    assert np.abs(moving.arm.q - held).max() >= 0.5 - MAX_LEAD_RAD - 1e-6
    assert moving.driver.weight == 1.0


def test_a_held_arm_that_is_carried_away_is_no_longer_reported_held(moving):
    """HLT-2: a load above the torque limit moves it, with the drive still on."""
    moving.driver.on_halt(request())
    moving.run(60)
    moving.arm.STEP_RAD = 0.0
    for _ in range(50):
        moving.arm.q[1] += 0.004
        moving.step()
    assert moving.outcomes == [("h1", "held"), ("h1", "not_stopped")]
    assert moving.driver.weight == 1.0 and moving.answers[1]["t_at_rest_ns"] is None
    assert not stop_credited(moving.answers, "h1", 1000.0)
    moving.driver.on_halt(request("while-moving"))
    moving.arm.q[1] += 0.004
    moving.step()
    assert len(moving.answers) == 2  # not answered from the old rest


def test_a_plain_reset_does_not_end_a_halt(moving):
    """HLT-4, TC-6: it is refused, and the hold goes on under commands."""
    moving.driver.on_halt(request())
    moving.run(60)
    where = moving.arm.q.copy()
    payload, meta = moving.driver.on_reset("r1")
    assert payload["refused"] and "operator_reset" in payload["reason"]
    assert meta["request_id"] == "r1"
    moving.run(100, HOME)
    assert moving.driver.halted and moving.driver.weight == 1.0
    assert moving.arm.q == pytest.approx(where, abs=1e-6)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "{broken",
        "[]",
        '{"operator": "tester"}',
        '{"halt_id": "h1"}',
        '{"halt_id": "h1", "operator": " "}',
        '{"halt_id": ["h1"], "operator": "tester"}',
        operator_reset("another"),
        operator_reset(None),
    ],
)
def test_an_operator_reset_that_names_no_answered_halt_is_ignored(moving, raw):
    """HLT-4."""
    moving.driver.on_halt(request())
    moving.run(60)
    assert not moving.driver.on_operator_reset(raw)
    moving.run(60)
    assert moving.driver.halted and moving.driver.weight == 1.0


def test_a_reset_that_was_sent_before_the_answer_or_for_an_older_hold_is_ignored(moving):
    """HLT-4: the operator has not seen this hold yet."""
    moving.driver.on_halt(request())
    assert not moving.driver.on_operator_reset(operator_reset())
    moving.run(60)
    assert moving.driver.on_operator_reset(operator_reset())
    moving.run(60)
    assert operator_arm(moving.driver)
    moving.run(80, moving.arm.q.copy())
    moving.driver.on_halt(request("h2"))
    moving.run(60)
    assert not moving.driver.on_operator_reset(operator_reset("h1"))
    assert moving.driver.halted and moving.driver.weight == 1.0


def test_a_halt_that_could_not_be_parsed_is_ended_by_a_null_id(moving):
    """HLT-1, HLT-4: it was answered with one."""
    moving.driver.on_halt("{broken")
    moving.run(60)
    assert moving.driver.on_operator_reset(operator_reset(None))


def test_an_operator_reset_without_a_halt_changes_nothing(moving):
    """HLT-4."""
    before = (moving.driver.armed, moving.driver.weight, moving.driver.target.copy())
    assert not moving.driver.on_operator_reset(operator_reset())
    after = (moving.driver.armed, moving.driver.weight, moving.driver.target)
    assert before[:2] == after[:2] and np.array_equal(before[2], after[2])


def test_bridge_info_says_whether_the_driver_is_halted(moving):
    """HLT-4: how the operator sees that the reset worked."""
    moving.driver.on_halt(request())
    said = [o["bridge_info"]["halted"] for o in moving.run(60) if "bridge_info" in o]
    moving.driver.on_operator_reset(operator_reset())
    said += [o["bridge_info"]["halted"] for o in moving.run(60) if "bridge_info" in o]
    assert said == [True, False]


def test_a_shutdown_lets_go_and_does_not_call_it_a_hold(moving):
    """HLT-2, G1H-3."""

    def sleep(_seconds):
        moving.now += DT_NS

    moving.driver.on_halt(request())
    answers = moving.driver.shutdown(sleep)
    assert [(a["halt_id"], a["outcome"]) for a in answers] == [("h1", "released")]
    assert moving.driver.weight == 0.0


def test_an_arm_with_inertia_friction_and_noise_comes_to_rest():
    """HLT-2, HWP-23: at the driver's top speed, against the arm of the
    calibration rehearsal. Simulated: no stop time is taken from here."""
    rig = Rig(simulated=True)
    rig.run(100, HOME)
    rig.ramp(40)
    speed = np.abs(rig.arm._v).max()
    assert speed > 0.5 * MAX_STEP_RAD / (DT_NS / 1e9)
    rig.driver.on_halt(request())
    rig.run(190)
    assert rig.outcomes == [("h1", "held")]
    assert np.abs(rig.arm._v).max() < 0.02
    assert rig.answers[0]["t_at_rest_ns"] > rig.answers[0]["t_received_ns"]


def test_rest_needs_new_states_over_a_whole_window():
    """HLT-2: one state read ten times is one measurement."""
    detector, q = RestDetector(), np.zeros(7)
    assert detector.add(0, q) is False
    assert [detector.add(0, q) for _ in range(10)] == [None] * 10
    assert detector.add(200_000_000, q) is False  # two samples only
    seen = [detector.add(200_000_000 + n * DT_NS, q) for n in range(1, 20)]
    assert seen[-1] is True
    slow = RestDetector()
    drift = [slow.add(n * DT_NS, q + n * 0.05 * DT_NS / 1e9) for n in range(30)]
    assert not any(drift)  # 0.05 rad/s is motion


def test_a_stop_counts_only_if_the_driver_held_within_the_bound():
    """HWP-23, SEM-6: a request, a late rest, a missing answer or a hold that
    was lost is no stop, and without a pinned bound nothing is."""
    good = {"halt_id": "a", "outcome": "held", "t_received_ns": 0, "t_at_rest_ns": 200_000_000}
    assert stop_credited([good], "a", 250.0)
    assert not stop_credited([good], "a", 150.0)
    assert not stop_credited([good], "a", None)
    assert not stop_credited([good], "b", 250.0)
    assert not stop_credited([{**good, "t_received_ns": 300_000_000}], "a", 250.0)
    for lost in ("released", "not_stopped"):
        assert not stop_credited([good, {**good, "outcome": lost}], "a", 250.0)
    assert not stop_credited([{**good, "t_at_rest_ns": None}], "a", 250.0)
