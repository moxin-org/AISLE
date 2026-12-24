"""g1-driver behind the actuation-gateway (THR-5..8, G1H-3; ADR-g1-driver
amendment on the gated driver). Loopback arm: `hardware_dry_run` only."""

import json

import numpy as np
import pytest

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
        self.driver = GatedG1Driver(
            self.arm,
            LoopbackGripperBus(),
            gateway=LiveGateway(capability, LIMITS, self.audit),
            verifier=DriverVerifier(capability, LIMITS),
            receipts=self.receipts,
            now_ns=lambda: self.now,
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
    assert any("lease_expired" in r["reason"] for r in rig.rows(1))


@pytest.mark.parametrize("stream", ["audit", "receipts"])
def test_a_lost_record_ends_all_motion(rig, stream):
    """THR-7, THR-8: and a reset does not bring it back."""
    for _ in range(60):
        rig.step(HOME)
    getattr(rig, stream).close()
    goal = HOME + np.array([0.1, *[0.0] * 8], dtype=np.float32)
    for _ in range(LEASE_TICKS + 60):
        rig.step(goal)
    rig.driver.on_reset("r1")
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
