"""The G1 calibration motion as a node, and the driver's bus log (HWP-7,
HWP-8, BG-3; ADR-g1-driver amendment on the calibration graph)."""

import itertools
import json

import numpy as np
import pyarrow as pa
import pytest

from aisle.hardware.sysid import LogFile, RecordingArmBus, _load
from aisle.hardware.sysid_node import Excitation
from aisle.hardware.sysid_rehearsal import SimulatedArm, random_truth
from aisle.nodes.budget_guard import clamp_joint_cmd, load_limits
from aisle.nodes.g1_driver import MAX_STEP_RAD, LoopbackArmBus

pytestmark = pytest.mark.unit

LIMITS = load_limits("g1_right")
HOME = LIMITS.fallback_qpos[:7]


def _started(**kwargs) -> Excitation:
    motion = Excitation(LIMITS, **kwargs)
    motion.on_reason(None)
    motion.on_joint_state(np.array(HOME))
    return motion


def test_the_guard_passes_the_whole_motion_unchanged():
    """BG-1..3: no clamp, so the log holds the motion that was meant."""
    motion = _started()
    last = np.array(LIMITS.fallback_qpos, dtype=np.float32)
    reached = []
    while (command := motion.next_command()) is not None:
        motion.on_joint_state(command)
        safe, violations = clamp_joint_cmd(command, last, LIMITS, timed_out=False)
        assert violations == [] and np.array_equal(safe, command)
        assert np.abs(safe - last)[:7].max() <= MAX_STEP_RAD
        last = safe
        reached.append(command[:7] - np.array(HOME))
    assert np.abs(reached).max(axis=0) == pytest.approx(np.full(7, 0.1), abs=1e-6)
    assert motion.result == {"ok": True, "reason": None}


def test_nothing_is_sent_before_the_robot_answers():
    """HWP-6: neither a pose alone nor a driver alone is enough."""
    motion = Excitation(LIMITS)
    assert motion.next_command() is None
    motion.on_joint_state(np.array(HOME))
    assert motion.next_command() is None
    motion.on_reason("awaiting_state: no rt/lowstate yet")
    assert motion.next_command() is None and motion.result is None
    motion.on_reason(None)
    assert motion.next_command() is not None


def test_a_driver_that_already_refused_is_not_waited_for():
    """G1H-3: a latched refusal needs a reset, which is the operator's."""
    motion = Excitation(LIMITS)
    motion.on_reason("mode_mismatch: mode_machine=4")
    assert not motion.result["ok"] and "mode_mismatch" in motion.result["reason"]


def test_the_simulated_arm_reports_states_whatever_its_clock_started_at():
    """HWP-7: a wall clock is not a multiple of the state period."""
    clock = [1_234_567]
    arm = SimulatedArm(random_truth(0), np.array(HOME), 0, lambda: clock[0])
    clock[0] += 500_000_000
    assert arm.read_state()["age_ns"] < 3_000_000


def test_an_arm_away_from_home_is_refused():
    """BG-2, #712: the guard assumes home, so the way there is unchecked."""
    motion = Excitation(LIMITS)
    motion.on_reason(None)
    motion.on_joint_state(np.zeros(7))
    assert motion.next_command() is None
    assert not motion.result["ok"] and "home" in motion.result["reason"]


@pytest.mark.parametrize(
    "stop",
    [
        lambda m: m.on_input("bridge_info", pa.array(['{"reason": "lease_expired"}'])),
        lambda m: m.on_input("violation", pa.array(['{"reason": "velocity"}'])),
        lambda m: m.on_input_closed("joint_state"),
    ],
)
def test_the_motion_ends_for_good_when_something_is_wrong(stop):
    """BG-3, G1H-3: it does not resume, even when the fault clears."""
    motion = _started()
    assert motion.next_command() is not None
    stop(motion)
    motion.on_reason(None)
    assert motion.next_command() is None and not motion.result["ok"]


def test_a_joint_that_stays_behind_ends_the_motion():
    """HWP-8: commands that never arrive, or a blocked joint, are not a pass."""
    motion = _started()  # and the pose never changes again
    sent = 0
    while motion.next_command() is not None:
        sent += 1
    assert "joint 0 does not follow" in motion.result["reason"] and sent < 200


def test_a_released_arm_adds_nothing_to_the_log():
    """G1H-3: the driver keeps writing weight 0 for as long as it runs."""
    bus = RecordingArmBus(LoopbackArmBus(), lambda: 5)
    for weight in (1.0, 0.0, 0.0):
        bus.read_state()
        bus.write_arm(np.ones(7), weight, np.zeros(7))
    assert [r["weight"] for r in bus.records] == [1.0]


def test_the_log_is_written_as_it_happens_and_never_over_another(tmp_path):
    """HWP-7: a killed driver leaves its log; a second run does not erase it."""
    path = tmp_path / "bus.jsonl"
    bus = RecordingArmBus(LoopbackArmBus(), lambda: 5, LogFile(path, {"source": "loopback"}))
    bus.read_state()
    bus.write_arm(np.ones(7), 0.5, np.zeros(7))
    header, row = [json.loads(line) for line in path.read_text().splitlines()]
    assert header == {"source": "loopback"} and row["ref"] == [1.0] * 7
    with pytest.raises(FileExistsError):
        LogFile(path, {})


def test_a_full_disk_does_not_stop_the_arm(tmp_path, capsys):
    """G1H-3: the release must run even when the log cannot be written."""

    class Full:
        def write(self, _text):
            raise OSError("no space left")

        def close(self):
            pass

    log = LogFile(tmp_path / "bus.jsonl", {})
    log._file = Full()
    arm = LoopbackArmBus()
    bus = RecordingArmBus(arm, lambda: 5, log)
    for weight in (1.0, 0.5):
        bus.read_state()
        bus.write_arm(np.ones(7), weight, np.zeros(7))
    assert arm.weight_log == [1.0, 0.5]
    assert capsys.readouterr().err.count("no space left") == 1


def test_a_log_may_end_with_the_release_but_not_resume_after_it():
    """G1H-3: every driver log ends with the weight going to 0."""

    def row(i, weight):
        values = {k: [0.0] * 7 for k in ("q", "ref", "tau_ff", "tau_est")}
        return {"t_ns": i * 10**7, "sent_ns": i * 10**7 + 1, "weight": weight, **values}

    weights = [0.5, 1.0, 1.0, 1.0, 0.5, 0.0]
    log = _load([row(i, w) for i, w in enumerate(weights)])
    assert len(log["sent"]) == 3
    with pytest.raises(ValueError, match="weight dropped"):
        _load([row(i, w) for i, w in enumerate([*weights, 1.0])])


def test_a_state_read_twice_has_one_time():
    """HWP-7: a late tick is followed at once by the next, and the clock moves
    between any two readings of it."""
    clock = itertools.count(10**9, 7_000)
    arm = SimulatedArm(random_truth(0), np.array(HOME), 0, lambda: next(clock))
    bus = RecordingArmBus(arm, lambda: next(clock))
    for _ in range(5):
        bus.read_state()
        bus.write_arm(np.array(HOME), 1.0, np.zeros(7))
    assert len({r["t_ns"] for r in bus.records}) == 1
