"""so101-driver behind the actuation-gateway (THR-5..8, HLT-3; ADR-77 amendment
on the gated SO-101 driver). Loopback arm: `hardware_dry_run` only."""

import json

import numpy as np
import pytest
from g1_operator import arm as operator_arm
from g1_operator import attended, leave

from aisle.harness.gateway_wire import (
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    mint_capability,
)
from aisle.nodes.budget_guard import load_limits
from aisle.nodes.gated_so101 import GatedSO101Driver
from aisle.nodes.so101_driver import DT_NS, MAX_STEP_RAD, LoopbackBus

pytestmark = pytest.mark.unit

LIMITS = load_limits("so101")
HOME = np.array(LIMITS.fallback_qpos, dtype=np.float32)
AWAY = HOME + np.array([0.5, 0, 0, 0, 0, 0], dtype=np.float32)
LEASE_TICKS = 25  # a little over 0.2 s


class Bus(LoopbackBus):
    """`cut` pulls the cable; `stuck` only refuses to switch the motors on."""

    cut = stuck = False

    def read_positions(self):
        if self.cut:
            raise ConnectionError("no status packet")
        return super().read_positions()

    def take(self, q):
        if self.stuck:
            raise ConnectionError("no status packet")
        super().take(q)


class Rig:
    def __init__(self, tmp_path, pose=HOME):
        self.now = 10**9
        self.paths = tmp_path / "audit.jsonl", tmp_path / "receipts.jsonl"
        self.audit, self.receipts = (FileAuditStream(path) for path in self.paths)
        capability = mint_capability("test")
        self.bus = Bus(pose)
        self.driver = GatedSO101Driver(
            self.bus,
            gateway=LiveGateway(capability, LIMITS, self.audit),
            verifier=DriverVerifier(capability, LIMITS),
            receipts=self.receipts,
            now_ns=lambda: self.now,
        )
        self.answers = []
        self.step()
        attended(self.driver)

    def step(self, joints=None, grip=None, age_ns=0, stamped=True):
        self.now += DT_NS
        stamp = self.now - age_ns if stamped else None
        if joints is not None:
            self.driver.on_joint_cmd(np.asarray(joints, dtype=np.float32), stamp)
        if grip is not None:
            self.driver.on_gripper_cmd(grip, stamp)
        out = self.driver.tick()
        self.answers += out["halt_done"]
        return out

    def run(self, ticks, *args, **kwargs):
        for _ in range(ticks):
            self.step(*args, **kwargs)

    def rows(self, which):
        return [json.loads(line) for line in self.paths[which].read_text().splitlines()]

    def reasons(self, decision):
        return [r["reason"] for r in self.rows(1) if r["decision"] == decision]

    def halt_and_reset(self, joints=None):
        self.driver.on_halt('{"halt_id": "h1"}')
        self.run(30, joints)
        body = {"halt_id": "h1", "reason": "test", "operator": "tester", "stamp_ns": 2}
        assert self.driver.on_operator_reset(json.dumps(body))
        self.step(joints)
        assert not self.bus.torque


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# -- what every gated driver does -----------------------------------------
def test_a_good_stream_moves_the_arm_and_every_command_has_a_receipt(rig):
    """THR-5, THR-8."""
    rig.run(80, AWAY, grip=1.0)
    assert rig.bus.q[:5] == pytest.approx(AWAY[:5], abs=1e-3)
    assert rig.bus.q[5] == pytest.approx(LIMITS.q_min[5], abs=1e-3)
    receipts = [r for r in rig.rows(1) if r["decision"] == "receipt"]
    released = [r for r in rig.rows(0) if r["decision"] == "released"]
    assert [r["arrival"] for r in receipts] == list(range(1, 161))
    assert rig.reasons("arm_taken") == ["ok"]
    assert [r["payload_hash"] for r in receipts] == [r["payload_hash"] for r in released]


def test_the_gateway_limits_a_jump_by_itself(rig):
    """THR-5: no guard in front, one command, one allowance."""
    rig.step(AWAY)
    assert np.abs(rig.driver.target - HOME[:5]).max() == pytest.approx(0.1, abs=1e-6)


def test_the_gateway_keeps_the_arm_out_of_the_table(rig):
    """THR-5, BG-2: the workspace of this arm, by its own kinematics."""
    from aisle.nodes.budget_guard import fk_ee_pos

    down = np.array([0, 1.7, 0.5, 0, 0, HOME[5]], dtype=np.float32)
    assert fk_ee_pos(down[:5], LIMITS)[2] < LIMITS.workspace_min[2]
    rig.run(150, down)
    assert rig.bus.q[1] > 0.1  # it went as far as it may
    assert fk_ee_pos(rig.bus.q[:5], LIMITS)[2] >= LIMITS.workspace_min[2] - 1e-3


@pytest.mark.parametrize("stream", ["audit", "receipts"])
def test_the_gateway_halts_the_arm_when_it_can_no_longer_record(rig, stream):
    """HLT-1, HLT-3, THR-7: held where it is, with the motors on; and after the
    reset that ends it nothing can be armed any more."""
    rig.run(5, AWAY)
    getattr(rig, stream).close()
    rig.step(AWAY)
    stopped = rig.driver.goal.copy()
    rig.run(60, AWAY)
    assert [a["outcome"] for a in rig.answers] == ["held"]
    halt_id = rig.answers[0]["halt_id"]
    assert halt_id.startswith("gateway-") and rig.bus.torque
    assert rig.bus.q == pytest.approx(stopped, abs=1e-6) and rig.bus.q[0] < 0.4
    body = {"halt_id": halt_id, "reason": "test", "operator": "tester", "stamp_ns": 2}
    assert rig.driver.on_operator_reset(json.dumps(body))
    rig.run(60, AWAY)
    assert not rig.bus.torque and not rig.driver.halted
    assert not operator_arm(rig.driver)


def test_a_halt_drops_what_was_waiting(rig):
    """HLT-1, THR-8."""
    rig.run(5, AWAY)
    rig.driver.on_joint_cmd(AWAY, rig.now)
    rig.driver.on_halt('{"halt_id": "h1"}')
    goal = rig.driver.goal.copy()
    rig.run(40, AWAY)
    assert [a["outcome"] for a in rig.answers] == ["held"]
    assert rig.bus.q == pytest.approx(goal, abs=1e-6)
    assert set(rig.reasons("not_forwarded")) == {"driver_halted"}
    done = [r for r in rig.rows(1) if r["decision"] == "halt_done"]
    assert [(r["halt_id"], r["outcome"]) for r in done] == [("h1", "held")]


def test_an_operator_who_vanishes_halts_the_arm_on_record(rig):
    """HLT-5, THR-8."""
    rig.run(20, AWAY)
    leave(rig.driver)
    rig.run(200, AWAY)
    assert [a["outcome"] for a in rig.answers] == ["held"] and rig.bus.torque
    halts = [r["halt_id"] for r in rig.rows(1) if r["decision"] == "halt"]
    assert halts == [rig.answers[0]["halt_id"]] and halts[0].startswith("operator-absent-")


def test_shutdown_switches_the_motors_off_and_applies_nothing_more(rig):
    """THR-8."""
    rig.run(5, AWAY)
    rig.driver.on_joint_cmd(AWAY, rig.now)
    rig.driver.shutdown()
    seen = [r["decision"] for r in rig.rows(1)]
    assert seen[seen.index("not_forwarded") :][:2] == ["not_forwarded", "shutdown"]
    assert "arm_released" in seen and "receipt" not in seen[seen.index("shutdown") :]
    assert not rig.bus.torque


# -- what is particular to this arm ---------------------------------------
@pytest.mark.parametrize(
    "bad",
    [
        {"age_ns": 300_000_000},
        {"stamped": False},
        {"joints": np.full(6, np.nan)},
        {"joints": AWAY[:5]},
        {"joints": None},
    ],
)
def test_without_good_commands_the_arm_stops_and_is_held(tmp_path, bad):
    """THR-7: within 0.2 s, short of the last target, and with the motors on: to
    let go would drop it. The next good command moves it on."""
    rig = Rig(tmp_path)
    slow = LoopbackBus.write_positions

    def lagging(q):  # an arm that needs far longer than the lease for the way
        slow(rig.bus, rig.bus.q + np.clip(q - rig.bus.q, -0.002, 0.002))

    rig.bus.write_positions = lagging
    rig.run(20, AWAY)
    rig.run(LEASE_TICKS, **{"joints": AWAY, **bad})
    stopped = rig.driver.goal[:5].copy()
    rig.run(200, **{"joints": AWAY, **bad})
    assert rig.bus.torque and rig.driver.armed
    assert stopped[0] < AWAY[0] - 0.2
    assert rig.driver.goal[:5] == pytest.approx(stopped, abs=1e-6)
    assert len(rig.reasons("arm_stopped")) == 1
    rig.run(LEASE_TICKS, AWAY)
    assert rig.bus.q[0] > stopped[0] + 0.01


@pytest.mark.parametrize("command", [{"joints": HOME}, {"grip": 1.0}])
def test_an_arm_that_is_not_at_home_is_not_taken(tmp_path, command):
    """BG-6, issue #712: the gateway computes from home. Once it has been
    brought there the same stream takes it."""
    pose = HOME + np.array([0, 0.06, 0, 0, 0, 0], dtype=np.float32)
    rig = Rig(tmp_path, pose)
    rig.run(30, **command)
    assert rig.bus.takes == 0 and rig.driver.rejected == 0
    assert set(rig.reasons("not_forwarded")) == {"arm_not_at_home"}
    rig.bus.q = HOME + np.array([0, 0.04, 0, 0, 0, 0], dtype=np.float32)
    rig.run(5, **command)
    assert rig.bus.torque


def test_an_arm_that_dropped_is_not_driven_back_by_a_producer_that_never_stopped(rig):
    """BG-6: the guard in front sees no silence and so does not ask again."""
    rig.run(30, AWAY)
    rig.halt_and_reset(AWAY)
    fallen = np.array([0.5, 1.2, 0.8, 0, 0, 0], dtype=np.float32)
    rig.bus.q = fallen.copy()
    rig.run(3, AWAY)
    assert operator_arm(rig.driver)
    rig.run(60, AWAY)
    assert not rig.bus.torque and rig.bus.q == pytest.approx(fallen)


def test_after_arming_the_gateway_starts_from_home_again(rig):
    """THR-5, THR-7: nothing held before counts, and the arm goes from home in
    steps, not to where it was."""
    rig.run(30, AWAY, grip=1.0)
    rig.halt_and_reset()
    rig.bus.q = HOME.copy()
    rig.step()
    assert operator_arm(rig.driver)
    rig.step(AWAY, grip=1.0)
    assert rig.driver.target == pytest.approx(HOME[:5] + [0.1, 0, 0, 0, 0], abs=1e-6)
    assert np.abs(rig.driver.goal - HOME).max() <= MAX_STEP_RAD + 1e-6


def test_a_lease_does_not_outlive_its_arming(rig):
    """THR-8: a stop on record is a stop that happened."""
    rig.run(5, AWAY)
    rig.halt_and_reset()
    rig.bus.q = HOME.copy()
    rig.step()
    assert operator_arm(rig.driver)
    rig.run(LEASE_TICKS, grip=1.0)
    assert rig.bus.torque and rig.reasons("arm_stopped") == []


def test_motors_that_do_not_come_on_are_switched_off_again(rig):
    """THR-7, HLT-2: some of them may be on. Silence must not hide that, and the
    operator can arm again."""
    rig.bus.stuck = True
    rig.step(HOME)
    assert rig.driver.torque is None
    rig.now += 210_000_000
    rig.bus.stuck = False  # they answer again just when it gives up
    rig.step()
    assert not rig.driver.armed and rig.driver.torque is False
    assert "not_taken" in rig.driver.reason
    rig.run(5, HOME)
    assert rig.bus.takes == 0
    assert operator_arm(rig.driver)
    rig.step(HOME)
    assert rig.bus.torque


def _reference(rig):
    return rig.driver._gateway.reference()[0][:5]


def test_the_gateway_does_not_run_ahead_while_the_motors_do_not_answer(rig):
    """THR-5: the way from here to there would be one that nobody checked."""
    rig.run(10, AWAY)
    before = _reference(rig)
    rig.bus.cut = True
    rig.step(-AWAY)
    rig.run(20, -AWAY)
    assert np.abs(_reference(rig) - before).max() <= 0.1 + 1e-6
    rig.bus.cut = False
    rig.run(60, -AWAY)
    assert rig.bus.torque and rig.bus.q[0] == pytest.approx(-AWAY[0], abs=1e-3)


def test_the_gateway_does_not_run_ahead_of_an_arm_that_is_stuck(rig):
    """THR-5, THR-7: nor does one late command after a stop send it far. Once the
    arm is free it goes on."""
    read = rig.bus.read_positions
    rig.bus.read_positions = lambda: HOME.copy()
    far = HOME + np.array([1.5, 0, 0, 0, 0, 0], dtype=np.float32)
    rig.run(50, far)
    assert 0.2 < _reference(rig)[0] <= 0.3 + 1e-6
    assert "arm_behind" in rig.reasons("held_back")
    rig.run(LEASE_TICKS)
    rig.step(far)
    assert rig.driver.target[0] <= 0.3 + 1e-6
    rig.step(far, age_ns=300_000_000)  # an old command is refused, held back or not
    assert rig.driver.rejected == 1
    rig.bus.read_positions = read
    rig.bus.q = HOME.copy()
    rig.run(60, far)
    assert rig.bus.q[0] == pytest.approx(1.5, abs=1e-3)


def test_a_pose_that_is_too_old_does_not_count_as_home(rig):
    """BG-6: the cable is out before the first command."""
    rig.bus.cut = True
    rig.run(3)
    rig.step(HOME)
    assert rig.bus.takes == 0 and rig.reasons("not_forwarded") == ["arm_not_at_home"]


def test_after_a_stall_the_last_pose_does_not_count_as_home(rig):
    """BG-6: the loop stood still for a second; the arm may be anywhere."""
    rig.now += 10**9
    rig.step(HOME)
    assert rig.reasons("not_forwarded") == ["arm_not_at_home"]
    rig.step(HOME)
    assert rig.bus.torque


def test_a_plain_reset_changes_nothing_and_is_on_record(rig):
    """TC-6, HLT-4, THR-8."""
    rig.run(5, AWAY)
    rig.now += DT_NS
    rig.driver.on_joint_cmd(AWAY, rig.now)
    assert rig.driver.on_reset("r1")[0]["refused"]
    before = rig.driver.target.copy()
    rig.driver.tick()
    assert rig.driver.target[0] > before[0] and rig.bus.torque
    rig.driver.on_halt('{"halt_id": "h1"}')
    rig.driver.on_reset("r2")
    assert rig.driver.halted
    assert rig.reasons("reset") == ["refused", "refused_halted"]
