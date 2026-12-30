"""No operator, no motion: who lets the G1 driver take the arm (SPEC 560 HLT-5,
HLT-6; ADR-77). Loopback arm: `hardware_dry_run` only."""

import json

import numpy as np
import pytest
from g1_operator import HERE, arm, arm_request, attended, leave

from aisle.hardware.arming import PRESENT_NS
from aisle.nodes.budget_guard import load_limits
from aisle.nodes.g1_driver import (
    DT_NS,
    MODE_MACHINE_REQUIRED,
    G1Driver,
    LoopbackArmBus,
    LoopbackGripperBus,
)

pytestmark = pytest.mark.unit

HOME = np.array(load_limits("g1_right").fallback_qpos[:7], dtype=np.float32)
GONE_TICKS = PRESENT_NS // DT_NS + 2


class Rig:
    def __init__(self):
        self.now = 10**9
        self.arm = LoopbackArmBus(now_ns=lambda: self.now)
        self.arm.q = self.arm.target = HOME.copy()
        self.driver = G1Driver(self.arm, LoopbackGripperBus(), now_ns=lambda: self.now)
        self.answers, self.infos = [], []

    def run(self, ticks, joints=HOME, here=False):
        for _ in range(ticks):
            self.now += DT_NS
            if here:
                self.driver.on_operator_present(HERE)
            if joints is not None:
                self.driver.on_joint_cmd(joints)
            out = self.driver.tick()
            self.answers += out["halt_done"]
            self.infos += [out["bridge_info"]] if "bridge_info" in out else []
        return self


@pytest.fixture
def rig():
    return Rig()


@pytest.fixture
def held(rig):
    """Armed, and the arm taken."""
    rig.driver.on_operator_present(HERE)
    assert arm(rig.driver)
    return rig.run(80, here=True)


def test_without_an_operator_the_arm_is_never_taken(rig):
    """HLT-5, HLT-6: whatever is sent, and a plain reset does not help."""
    rig.run(100)
    rig.driver.on_reset("r1")
    rig.run(100)
    assert rig.arm.weight_log == [] and rig.driver.rejected == 200
    assert "operator_arm" in rig.infos[-1]["reason"] and not rig.infos[-1]["armed"]


def test_an_operator_who_is_there_but_has_not_armed_moves_nothing(rig):
    """HLT-6."""
    rig.run(100, here=True)
    assert rig.arm.weight_log == []


def test_arming_alone_does_not_move_the_arm(rig):
    """HLT-6: a command sent before does not count, one sent after does."""
    rig.run(5, HOME + 0.1, here=True)
    assert arm(rig.driver)
    rig.run(50, None, here=True)
    assert rig.arm.weight_log == [] and rig.driver.armed
    rig.run(80, here=True)
    assert rig.driver.weight == 1.0


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "{broken",
        "[]",
        "{}",
        '{"operator": "tester"}',
        '{"operator": "tester", "disarm_id": null}',
    ],
)
def test_a_message_that_names_no_release_arms_nothing(rig, raw):
    """HLT-6."""
    rig.driver.on_operator_present(HERE)
    assert not rig.driver.on_operator_arm(raw) and not rig.driver.armed


@pytest.mark.parametrize("changes", [{"operator": " "}, {"operator": None}, {"disarm_id": "other"}])
def test_it_needs_a_name_and_the_newest_release(rig, changes):
    """HLT-6."""
    rig.driver.on_operator_present(HERE)
    assert not rig.driver.on_operator_arm(arm_request(rig.driver, **changes))


def test_an_absent_operator_cannot_arm(rig):
    """HLT-5, HLT-6: also when they were there a moment ago."""
    assert not rig.driver.on_operator_arm(arm_request(rig.driver))
    rig.driver.on_operator_present(HERE)
    rig.now += PRESENT_NS + 1
    assert not rig.driver.on_operator_arm(arm_request(rig.driver))


@pytest.mark.parametrize("raw", [None, "{broken", "{}", '{"operator": ""}'])
def test_a_broken_presence_is_none(rig, raw):
    """HLT-5."""
    rig.driver.on_operator_present(raw)
    assert not rig.driver.on_operator_arm(arm_request(rig.driver))


@pytest.mark.parametrize(
    "fault",
    [{"mode_machine": MODE_MACHINE_REQUIRED - 1}, {"mode_machine": None}, {"age_ns": 10**9}],
)
def test_a_driver_that_sees_a_fault_is_not_armed(rig, fault):
    """HLT-6: and it can be once the fault is gone."""
    healthy = {name: getattr(rig.arm, name) for name in fault}
    for name, value in fault.items():
        setattr(rig.arm, name, value)
    rig.run(3, here=True)
    assert not arm(rig.driver)
    for name, value in healthy.items():
        setattr(rig.arm, name, value)
    rig.run(3, here=True)
    assert arm(rig.driver)


def test_a_console_that_vanishes_halts_and_holds_the_arm(held):
    """HLT-5: while the commands go on, within one second and a tick."""
    left = held.now
    held.run(GONE_TICKS + 100, HOME + 0.05)
    (answer,) = held.answers
    assert answer["outcome"] == "held" and answer["halt_id"].startswith("operator-absent-")
    assert PRESENT_NS < answer["t_received_ns"] - left <= PRESENT_NS + 2 * DT_NS
    assert held.driver.weight == 1.0 and "operator_absent" in held.infos[-1]["reason"]


def test_a_console_that_is_only_slow_changes_nothing(held):
    """HLT-5."""
    for _ in range(4):
        held.run(PRESENT_NS // DT_NS - 2)
        held.driver.on_operator_present(HERE)
    assert not held.driver.halted and held.driver.weight == 1.0


def test_the_operators_return_does_not_end_the_hold(held):
    """HLT-4, HLT-5: also when the message comes before the gap was noticed."""
    held.now += PRESENT_NS + 1
    held.driver.last_cmd_ns = held.now  # the lease is another matter
    held.driver.on_operator_present(HERE)
    held.run(100, HOME + 0.05, here=True)
    assert held.driver.halted and held.driver.weight == 1.0
    halt_id = held.answers[0]["halt_id"]
    reset = {"halt_id": halt_id, "operator": "tester"}
    assert held.driver.on_operator_reset(json.dumps(reset))
    held.run(100, HOME + 0.05, here=True)
    assert held.driver.weight == 0.0 and not held.driver.armed


def test_a_driver_that_only_waits_is_disarmed_when_the_operator_leaves(rig):
    """HLT-5: whoever comes back arms again; there was nothing to hold."""
    rig.driver.on_operator_present(HERE)
    assert arm(rig.driver)
    rig.run(GONE_TICKS, None)
    assert not rig.driver.armed and not rig.driver.halted and rig.answers == []
    rig.run(50, here=True)
    assert rig.arm.weight_log == []


def test_a_command_that_comes_first_after_the_gap_does_not_count(rig):
    """HLT-5: before the next tick has noticed it."""
    rig.driver.on_operator_present(HERE)
    assert arm(rig.driver)
    rig.now += PRESENT_NS + 1
    rig.driver.on_joint_cmd(HOME)
    assert rig.driver.target is None and rig.driver.rejected == 1


def test_an_arming_that_was_typed_before_a_release_does_not_end_it(held):
    """HLT-6: neither the lease's release nor a fault found during it."""
    early = arm_request(held.driver)
    held.run(30, None, here=True)
    assert "lease_expired" in held.driver.reason
    assert not held.driver.on_operator_arm(early)
    seen = arm_request(held.driver)
    held.arm.mode_machine = MODE_MACHINE_REQUIRED - 1
    held.run(3, None, here=True)
    held.arm.mode_machine = MODE_MACHINE_REQUIRED
    assert not held.driver.on_operator_arm(seen)
    assert arm(held.driver)


def test_arming_does_not_end_a_halt(held):
    """HLT-4, HLT-6."""
    held.driver.on_halt('{"halt_id": "h1"}')
    held.run(60, here=True)
    assert not arm(held.driver) and held.driver.halted


def test_a_plain_reset_between_episodes_keeps_the_driver_armed(held):
    """HLT-6, TC-6: it lets the arm go, and the next command takes it."""
    held.driver.on_reset("r1")
    held.run(60, None, here=True)
    assert held.driver.weight == 0.0 and held.driver.armed
    held.run(80, here=True)
    assert held.driver.weight == 1.0


def test_a_plain_reset_does_not_hide_a_lease_that_ended(held):
    """HLT-6: also when no tick has seen it yet."""
    held.now += held.driver.lease_ns + 1
    held.driver.on_operator_present(HERE)
    payload, _ = held.driver.on_reset("r1")
    assert "lease_expired" in payload["reason"] and not held.driver.armed


def test_bridge_info_names_the_release_and_greets_a_console(held):
    """HLT-5, HLT-6: a console that joins late learns the state."""
    held.run(30, None, here=True)
    ids = [(info["armed"], info["disarm_id"]) for info in held.infos]
    assert ids[-1] == (False, held.driver.arming.disarm_id)
    count = len(held.infos)
    held.run(GONE_TICKS, None)
    assert len(held.infos) == count
    held.run(5, None, here=True)
    assert len(held.infos) == count + 1 and held.infos[-1] == held.infos[-2]


def test_the_test_operator_can_leave(rig):
    """HLT-5: the helper of the other driver tests does not hide the rule."""
    attended(rig.driver)
    rig.run(80)
    leave(rig.driver)
    rig.run(GONE_TICKS)
    assert rig.driver.halted


@pytest.mark.parametrize("gone", [False, True])
def test_a_halt_after_arming_does_not_take_back_an_arm_that_is_being_let_go(held, gone):
    """HLT-6, ADR-77: arming alone takes nothing, so before a command a halt or an
    operator who leaves finds nothing to hold. The release goes on."""
    held.run(22, None, here=True)
    assert "lease_expired" in held.driver.reason and 0.5 < held.driver.weight < 1.0
    assert arm(held.driver)
    if gone:
        held.now += PRESENT_NS + 1
    else:
        held.driver.on_halt('{"halt_id": "h1"}')
    before = held.driver.weight
    held.run(1, None)
    assert held.driver.weight < before and not held.driver.armed
    held.run(80, None)
    assert held.driver.weight == 0.0
    assert [a["outcome"] for a in held.answers] == ([] if gone else ["released"])


def test_a_gripper_command_after_the_gap_does_not_count(held):
    """HLT-5: before the next tick has noticed it."""
    held.now += PRESENT_NS + 1
    held.driver.last_cmd_ns = held.now
    rejected = held.driver.rejected
    held.driver.on_gripper_cmd(1.0)
    assert held.driver.rejected == rejected + 1 and held.driver.halted
