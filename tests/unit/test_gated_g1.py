"""g1-driver behind the actuation-gateway (THR-5..8, G1H-3; ADR-g1-driver
amendment on the gated driver). Loopback arm: `hardware_dry_run` only."""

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
from aisle.nodes.g1_driver import DT_NS, LoopbackArmBus, LoopbackGripperBus
from aisle.nodes.gated_g1 import GatedG1Driver

pytestmark = pytest.mark.unit

LIMITS = load_limits("g1_right")
HOME = np.array(LIMITS.fallback_qpos, dtype=np.float32)
LEASE_TICKS = 25  # a little over the 0.2 s lease


class Rig:
    def __init__(self, tmp_path):
        self.now = 10**9
        self.paths = tmp_path / "audit.jsonl", tmp_path / "receipts.jsonl"
        self.audit, self.receipts = (FileAuditStream(path) for path in self.paths)
        capability = mint_capability("test")
        self.arm = LoopbackArmBus(now_ns=lambda: self.now)
        self.arm.q = self.arm.target = HOME[:7].copy()
        self.driver = attended(
            GatedG1Driver(
                self.arm,
                LoopbackGripperBus(),
                gateway=LiveGateway(capability, LIMITS, self.audit),
                verifier=DriverVerifier(capability, LIMITS),
                receipts=self.receipts,
                now_ns=lambda: self.now,
            )
        )

    def step(self, joints=None, grip=None, age_ns=0, stamped=True):
        self.now += DT_NS
        stamp = self.now - age_ns if stamped else None
        if joints is not None:
            self.driver.on_joint_cmd(np.asarray(joints, dtype=np.float32), stamp)
        if grip is not None:
            self.driver.on_gripper_cmd(grip, stamp)
        return self.driver.tick()

    def rows(self, which):
        return [json.loads(line) for line in self.paths[which].read_text().splitlines()]


def operator_reset(halt_id: str) -> str:
    return json.dumps({"halt_id": halt_id, "reason": "test", "operator": "tester", "stamp_ns": 2})


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_a_good_stream_moves_the_arm_and_every_command_has_a_receipt(rig):
    """THR-5, THR-8."""
    goal = HOME + np.array([0.1, *[0.0] * 8], dtype=np.float32)
    for _ in range(80):
        rig.step(goal)
    assert rig.arm.q == pytest.approx(goal[:7], abs=1e-3)
    receipts = [r for r in rig.rows(1) if r["decision"] == "receipt"]
    released = [r for r in rig.rows(0) if r["decision"] == "released"]
    assert [r["arrival"] for r in receipts] == list(range(1, 81))
    assert {"arm_taken"} <= {r["decision"] for r in rig.rows(1)}
    assert [r["payload_hash"] for r in receipts] == [r["payload_hash"] for r in released]


def test_the_gateway_limits_a_jump_by_itself(rig):
    """THR-5: no guard in front, one command, one allowance."""
    rig.step(HOME + 0.5)
    assert np.abs(rig.driver.target - HOME[:7]).max() <= LIMITS.max_step_arr[:7].max() * 1.001


@pytest.mark.parametrize(
    "bad",
    [
        {"age_ns": 300_000_000},
        {"stamped": False},
        {"joints": np.full(9, np.nan)},
        {"joints": HOME[:7]},
    ],
)
def test_a_refused_stream_releases_the_arm(rig, bad):
    """THR-7, G1H-3: a refused command does not renew the lease."""
    for _ in range(60):
        rig.step(HOME)
    assert rig.arm.last_weight == 1.0
    for _ in range(LEASE_TICKS + 60):
        rig.step(**{"joints": HOME, **bad})
    assert "lease_expired" in rig.driver.reason and rig.arm.last_weight == 0.0
    released = [r for r in rig.rows(1) if r["decision"] == "arm_released"]
    assert len(released) == 1 and "lease_expired" in released[0]["reason"]


@pytest.mark.parametrize("stream", ["audit", "receipts"])
def test_a_lost_record_ends_all_motion(rig, stream):
    """THR-7, THR-8: and the operator's reset does not bring it back."""
    for _ in range(60):
        rig.step(HOME)
    getattr(rig, stream).close()
    goal = HOME + np.array([0.1, *[0.0] * 8], dtype=np.float32)
    answers = [a for _ in range(LEASE_TICKS + 60) for a in rig.step(goal)["halt_done"]]
    assert rig.driver.on_operator_reset(operator_reset(answers[0]["halt_id"]))
    for _ in range(60):
        rig.step(goal)
    assert rig.arm.last_weight == 0.0
    assert rig.arm.q == pytest.approx(HOME[:7], abs=1e-6)
    if stream == "receipts":
        assert "receipt_sink_failure" in [r["reason"] for r in rig.rows(0)]


def test_a_reset_leaves_the_rate_reference_where_the_arm_is(rig):
    """TC-6, BG-2: the hardware refuses the reset; the arm did not go home."""
    goal = HOME + np.array([0.3, *[0.0] * 8], dtype=np.float32)
    for _ in range(80):
        rig.step(goal)
    rig.driver.on_reset("r1")
    rig.step(goal)
    assert rig.driver.target == pytest.approx(goal[:7], abs=1e-6)


def test_the_gripper_closes_while_joint_commands_name_open_fingers(rig):
    """THR-5: the driver ignores the finger slots, so they must not pull the
    gripper's rate reference back to open between two slower gripper commands."""
    for tick in range(80):
        rig.step(HOME, grip=1.0 if tick % 4 == 0 else None)
    assert rig.driver.grip_target == 1.0


@pytest.mark.parametrize(
    "bad", [{"age_ns": 300_000_000}, {"grip": float("nan")}, {"grip": [1.0, 0.0]}, {"grip": "x"}]
)
def test_a_bad_gripper_command_is_refused_on_record(rig, bad):
    """THR-7, THR-8: whatever its shape, and without stopping the driver."""
    rig.step(HOME)
    rig.step(HOME, **{"grip": 1.0, **bad})
    assert rig.driver.grip_target is None and rig.driver.rejected >= 1
    assert "arrival" in [r["decision"] for r in rig.rows(0) if "gripper_cmd" in r["source"]]
    assert "gripper_cmd" not in [r["channel"] for r in rig.rows(1)]


def test_a_burst_gets_one_rate_step(rig):
    """THR-5: a producer cannot buy speed with more commands per tick."""
    rig.now += DT_NS
    for _ in range(10):
        rig.driver.on_joint_cmd(HOME, rig.now)
        rig.driver.on_gripper_cmd(1.0, rig.now)
    rig.driver.tick()
    step = LIMITS.gripper_rate_max * LIMITS.gripper_dt_s
    assert rig.driver.grip_target == pytest.approx(step, abs=1e-6)
    skipped = [r["arrival"] for r in rig.rows(1) if r["reason"] == "superseded"]
    assert skipped == list(range(1, 19))
    assert [r["channel"] for r in rig.rows(1) if r["decision"] == "receipt"] == [
        "joint_cmd",
        "gripper_cmd",
    ]


def test_the_reference_does_not_walk_while_the_arm_is_released(rig):
    """THR-7, G1H-3: after the reset the gripper does not jump to where a
    producer that never stopped had asked it to go."""
    for _ in range(60):
        rig.step(HOME, grip=1.0)
    for _ in range(LEASE_TICKS):
        rig.step(grip=1.0)  # the arm's producer is silent: the lease runs out
    assert not rig.driver.armed
    for _ in range(60):
        rig.step(HOME, grip=0.0)
    rig.driver.on_reset("r1")
    assert not rig.driver.armed
    rig.driver.on_joint_cmd(HOME + 0.05, rig.now)  # before the operator armed
    assert operator_arm(rig.driver) and rig.driver.target is None
    rig.driver.tick()
    assert rig.driver.target is None
    rig.step(HOME, grip=0.0)
    assert rig.driver.grip_target > 0.8
    rows = [r for r in rig.rows(1) if r["decision"] in ("reset", "operator_arm")]
    assert [r["reason"] for r in rows] == ["armed", "refused_disarmed", "armed"]
    assert "tester" in rows[-1]["request"]


@pytest.mark.parametrize("stream", ["audit", "receipts"])
def test_nothing_is_armed_without_a_record(rig, stream):
    """HLT-6, THR-7."""
    for _ in range(60):
        rig.step(HOME)
    for _ in range(LEASE_TICKS):
        rig.step()
    getattr(rig, stream).close()
    for _ in range(60):
        rig.step(HOME)
    assert not operator_arm(rig.driver)
    assert rig.arm.last_weight == 0.0


def test_an_operator_who_vanishes_halts_the_arm_on_record(rig):
    """HLT-5, THR-8."""
    for _ in range(60):
        rig.step(HOME)
    leave(rig.driver)
    answers = [a for _ in range(200) for a in rig.step(HOME + 0.01)["halt_done"]]
    assert [a["outcome"] for a in answers] == ["held"] and rig.arm.last_weight == 1.0
    halts = [r["halt_id"] for r in rig.rows(1) if r["decision"] == "halt"]
    assert halts == [answers[0]["halt_id"]] and halts[0].startswith("operator-absent-")


def test_shutdown_is_on_record_and_applies_nothing_more(rig):
    """THR-8, G1H-3."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_joint_cmd(HOME + 0.01, rig.now)

    def sleep(_seconds):
        rig.now += DT_NS

    rig.driver.shutdown(sleep)
    seen = [r["decision"] for r in rig.rows(1)]
    assert seen[seen.index("not_forwarded") :][:2] == ["not_forwarded", "shutdown"]
    assert seen[-1] == "arm_released" and "receipt" not in seen[seen.index("shutdown") :]
    assert rig.arm.last_weight == 0.0


def test_a_halt_goes_past_the_gateway_and_is_on_record(rig):
    """HLT-1, HLT-2, THR-8: commands that were waiting are dropped too."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_joint_cmd(HOME + 0.01, rig.now)
    rig.driver.on_halt('{"halt_id": "h1"}')
    answers = [a for _ in range(60) for a in rig.step(HOME + 0.01)["halt_done"]]
    assert [(a["halt_id"], a["outcome"]) for a in answers] == [("h1", "held")]
    assert rig.arm.last_weight == 1.0 and rig.arm.q == pytest.approx(HOME[:7], abs=1e-6)
    rows = rig.rows(1)
    decisions = [r["decision"] for r in rows]
    after = rows[decisions.index("halt") - 1 :]
    assert {r["reason"] for r in after if r["decision"] == "not_forwarded"} == {"driver_halted"}
    assert "receipt" not in [r["decision"] for r in after]
    done = [r for r in rows if r["decision"] == "halt_done"]
    assert [(r["halt_id"], r["outcome"]) for r in done] == [("h1", "held")]


@pytest.mark.parametrize("stream", ["audit", "receipts"])
def test_the_gateway_halts_the_arm_when_it_can_no_longer_record(rig, stream):
    """HLT-1, THR-7: a hold where the arm is, not a release when the lease ends;
    and no second one after the reset that ends it."""
    for _ in range(60):
        rig.step(HOME)
    getattr(rig, stream).close()
    answers = [a for _ in range(100) for a in rig.step(HOME)["halt_done"]]
    assert [a["outcome"] for a in answers] == ["held"]
    assert answers[0]["halt_id"].startswith("gateway-") and rig.arm.last_weight == 1.0
    rig.driver.on_reset("r1")
    assert rig.driver.halted  # HLT-4
    assert rig.driver.on_operator_reset(operator_reset(answers[0]["halt_id"]))
    assert not [a for _ in range(100) for a in rig.step(HOME)["halt_done"]]
    assert rig.arm.last_weight == 0.0


def test_a_reset_after_a_lost_record_lets_go_the_first_time(rig):
    """HLT-1: also when somebody else's halt came first."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_halt('{"halt_id": "h1"}')
    rig.receipts.close()
    for _ in range(60):
        rig.step(HOME)
    assert rig.driver.on_operator_reset(operator_reset("h1"))
    for _ in range(100):
        rig.step(HOME)
    assert rig.arm.last_weight == 0.0 and not rig.driver.halted


def test_resets_during_a_halt_are_on_record(rig):
    """HLT-4, THR-8: the refused one, the ignored one and the one that ends it."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_halt('{"halt_id": "h1"}')
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_reset("r1")
    assert not rig.driver.on_operator_reset(operator_reset("another"))
    assert rig.driver.on_operator_reset(operator_reset("h1"))
    rows = [r for r in rig.rows(1) if r["decision"] in ("reset", "operator_reset")]
    assert [r["reason"] for r in rows] == ["refused_halted", "ignored", "hold_ended"]
    before = rig.arm.q.copy()
    for _ in range(100):  # a producer that never stopped
        rig.step(HOME + 0.1)
    assert rig.arm.last_weight == 0.0 and rig.arm.q == pytest.approx(before, abs=1e-6)
    assert "tester" in rows[-1]["request"]


def test_a_command_that_came_during_a_halt_is_dropped_by_the_reset(rig):
    """HLT-1: also when it had not been looked at yet."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_halt('{"halt_id": "h1"}')
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_joint_cmd(HOME + 0.01, rig.now)
    assert rig.driver.on_operator_reset(operator_reset("h1"))
    rows = [r for r in rig.rows(1) if r["decision"] == "not_forwarded"]
    assert rows[-1]["reason"] == "driver_halted" and rig.driver.target is None


def test_a_record_that_fails_with_the_operators_reset_still_lets_go(rig):
    """HLT-4: the operator is supporting the arm; it is not taken back."""
    for _ in range(60):
        rig.step(HOME)
    rig.driver.on_halt('{"halt_id": "h1"}')
    for _ in range(60):
        rig.step(HOME)
    rig.receipts.close()
    assert rig.driver.on_operator_reset(operator_reset("h1"))
    for _ in range(100):
        rig.step(HOME)
    assert rig.arm.last_weight == 0.0 and not rig.driver.halted


def test_an_arming_that_does_not_count_drops_no_command(rig):
    """HLT-6: it changes nothing, but it is on record."""
    for _ in range(60):
        rig.step(HOME)
    rig.now += DT_NS
    rig.driver.on_joint_cmd(HOME + 0.01, rig.now)
    assert not operator_arm(rig.driver)
    rig.driver.tick()
    assert rig.driver.target == pytest.approx(HOME[:7] + 0.01, abs=1e-6)
    assert rig.rows(1)[-1]["channel"] == "joint_cmd"
    armings = [r["reason"] for r in rig.rows(1) if r["decision"] == "operator_arm"]
    assert armings == ["armed", "ignored"]
