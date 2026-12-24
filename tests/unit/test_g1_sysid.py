"""System identification of the G1 arm, rehearsed on a simulated one (HWP-8;
ADR-g1-driver amendment on system identification). What needs the simulated arm takes seconds and is
`accept`; the rest is `unit` (CON-12)."""

import dataclasses
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from aisle.hardware.g1_gravity import right_arm_gravity
from aisle.hardware.sysid import (
    REPEATS,
    RecordingArmBus,
    _joint_profile,
    estimate,
    excitation,
    fit,
)
from aisle.hardware.sysid_rehearsal import arm_limits, random_truth, record
from aisle.nodes.g1_driver import ARM_KD, ARM_KP

TOOL = Path(__file__).resolve().parents[2] / "tools" / "g1_sysid.py"
HOME = np.array([-1.2, -0.1, 0.0, 0.3, 0.0, 1.5, 0.0])
HEADER = {"source": "simulated", "kp": ARM_KP, "kd": ARM_KD}


@pytest.fixture(scope="module")
def truth():
    return random_truth(1)


@pytest.fixture(scope="module")
def records(truth):
    return record(truth, HOME, 0.1, seed=1)


@pytest.fixture(scope="module")
def joints(records):
    return fit(records, ARM_KP, ARM_KD)


def _with(records, name, change):
    return [{**r, name: change(np.array(r[name])).tolist()} for r in records]


def _refusal(records) -> str:
    with pytest.raises(ValueError) as refused:
        fit(records, ARM_KP, ARM_KD)
    return str(refused.value)


@pytest.mark.accept
def test_fit_recovers_the_dynamics_it_was_not_told(truth, joints):
    """HWP-8: every parameter of every joint."""
    offset = truth.offset + (truth.gravity_scale - 1) * right_arm_gravity(HOME)
    for name, real, tolerance in (
        ("latency_s", np.full(7, truth.round_trip_s), {"abs": 0.003}),
        ("inertia_kg_m2", truth.inertia, {"rel": 0.15}),
        ("coulomb_nm", truth.coulomb, {"rel": 0.15}),
        ("viscous_nm_s", truth.viscous, {"rel": 0.15}),
        ("static_offset_nm", offset, {"abs": 0.1}),
    ):
        assert [j[name] for j in joints] == pytest.approx(real.tolist(), **tolerance), name


@pytest.mark.accept
def test_a_weak_drive_is_refused(truth):
    """HWP-8: at 80 % torque the inertia is a quarter too large while the
    motion is still explained well, so only the torque check can tell."""
    weak = record(dataclasses.replace(truth, torque_ratio=0.8), HOME, 0.1, seed=1)
    found = estimate(weak, ARM_KP, ARM_KD)
    assert found[0]["inertia_kg_m2"] == pytest.approx(1.25 * truth.inertia[0], rel=0.05)
    assert found[0]["residual"] < 0.1
    assert _refusal(weak).count("did not deliver the commanded torque") == 7


@pytest.mark.accept
def test_a_joint_that_does_not_follow_is_refused(records):
    """HWP-8: a stuck joint yields an error, not parameters."""
    stuck = [{**r, "q": [HOME[0], *r["q"][1:]]} for r in records]
    assert "joint 0" in _refusal(stuck)


@pytest.mark.accept
def test_a_joint_that_hits_something_is_refused(records):
    """HWP-8: a stop inside the swing breaks the model, not the parameters."""
    wall = HOME + np.array([0.05, *[1.0] * 6])
    assert "joint 0" in _refusal(_with(records, "q", lambda q: np.minimum(q, wall)))


@pytest.mark.accept
def test_a_latency_beyond_the_search_is_refused(records):
    """HWP-8: the edge of the search is not a measurement."""
    late = [{**r, "t_ns": r["t_ns"] + 60_000_000} for r in records]
    assert "edge of the search" in _refusal(late)


@pytest.mark.accept
def test_a_noisy_encoder_is_refused(records):
    """HWP-8: at 1e-3 rad inertia is off by up to a quarter."""
    rng = np.random.default_rng(0)
    assert "encoder noise" in _refusal(_with(records, "q", lambda q: q + rng.normal(0, 1e-3, 7)))


@pytest.mark.accept
def test_broken_logs_are_refused(records):
    """HWP-7: missing, repeated, reversed or malformed records."""
    assert "gap" in _refusal(records[:2000] + records[2100:])
    assert "backwards" in _refusal(records + records[100:])
    assert "incomplete" in _refusal(records[:-1000])
    assert "incomplete" in _refusal(records[:6000])
    assert "never reaches" in _refusal([])
    dropped = {**records[5000], "weight": 0.9}
    assert "weight dropped" in _refusal([*records[:5000], dropped, *records[5001:]])
    assert "tau_est" in _refusal([*records[:-1], {**records[-1], "tau_est": []}])
    assert "finite" in _refusal([*records[:-1], {**records[-1], "ref": [float("nan")] * 7}])
    frozen = [
        {**r, "t_ns": records[3000]["t_ns"]} if 3000 < i < 3010 else r
        for i, r in enumerate(records)
    ]
    assert "gap" in _refusal(frozen)  # commands went on, the robot's state did not


@pytest.mark.unit
def test_excitation_moves_one_joint_at_a_time_inside_the_limits():
    lower, upper = arm_limits()
    targets = excitation(HOME, 0.1, lower, upper)
    assert ((np.abs(targets - HOME) > 1e-9).sum(axis=1) <= 1).all()
    assert (targets >= lower).all() and (targets <= upper).all()
    assert np.abs(targets - HOME).max(axis=0) == pytest.approx(np.full(7, 0.1))
    assert len(targets) == 100 + 7 * REPEATS * len(_joint_profile(0.1))


@pytest.mark.unit
def test_excitation_refuses_a_pose_too_close_to_a_limit():
    lower, upper = arm_limits()
    with pytest.raises(ValueError, match="limits"):
        excitation(upper - 0.05, 0.1, lower, upper)


@pytest.mark.unit
def test_recorder_keeps_what_was_sent_and_the_time_the_bus_gives():
    """HWP-7: a state is as old as it is, not as fresh as the read."""

    class Arm:
        sent = None

        def read_state(self):
            return {
                "q": np.zeros(7),
                "mode_machine": 15,
                "age_ns": 3,
                "t_ns": 2,
                "tau_est_nm": [1.0] * 7,
            }

        def write_arm(self, *args):
            self.sent = args

        def disconnect(self):
            return "done"

    arm = Arm()
    bus = RecordingArmBus(arm, lambda: 5)
    bus.read_state()
    bus.write_arm(np.ones(7), 0.5, np.full(7, 2.0))
    row = bus.records[0]
    assert arm.sent[1] == 0.5
    assert (row["t_ns"], row["sent_ns"]) == (2, 5)
    assert row["ref"] == [1.0] * 7 and row["tau_ff"] == [2.0] * 7
    assert bus.disconnect() == "done"


def _cli_fit(path: Path, rows: list) -> tuple[int, dict]:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    run = subprocess.run([sys.executable, TOOL, "fit", path], capture_output=True, text=True)
    return run.returncode, json.loads(run.stdout)


@pytest.mark.accept
def test_cli_fits_a_log_and_labels_it_a_dry_run(records, joints, tmp_path):
    """CON-8, HWP-8: a simulated log never passes as hardware evidence."""
    code, result = _cli_fit(tmp_path / "log.jsonl", [HEADER, *records])
    assert code == 0 and list(result["joints"].values()) == joints
    assert (result["source"], result["evidence"]) == ("simulated", "hardware_dry_run")


@pytest.mark.unit
@pytest.mark.parametrize(
    "rows",
    [
        [HEADER],
        [{**HEADER, "source": "hardware"}],
        [{**HEADER, "kp": None}, {"weight": None}],
        [[1], [2]],
    ],
)
def test_cli_reports_a_bad_log_as_json(rows, tmp_path):
    """CON-8: exit 1 and a reason, never a traceback."""
    code, result = _cli_fit(tmp_path / "log.jsonl", rows)
    assert code == 1 and not result["ok"]
