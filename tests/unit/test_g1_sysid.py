"""System identification of the G1 arm, rehearsed on a simulated one (HWP-8;
ADR-g1-driver amendment on system identification). The tolerances on the
dynamics were set before the first run; the one on `torque_ratio` after it."""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from aisle.hardware.sysid import REPEATS, RecordingArmBus, _joint_profile, excitation, fit
from aisle.hardware.sysid_rehearsal import arm_limits, random_truth, record
from aisle.nodes.g1_driver import ARM_KD, ARM_KP

pytestmark = pytest.mark.unit

TOOL = Path(__file__).resolve().parents[2] / "tools" / "g1_sysid.py"
HOME = np.array([-1.2, -0.1, 0.0, 0.3, 0.0, 1.5, 0.0])
LATENCY_S = 0.003
RELATIVE = {"inertia_kg_m2": 0.15, "coulomb_nm": 0.15, "gravity_scale": 0.05}


@pytest.fixture(scope="module")
def rehearsal():
    truth = random_truth(1)
    records = record(truth, HOME, 0.1, seed=1)
    return truth, records, fit(records, ARM_KP, ARM_KD)


def test_fit_recovers_the_dynamics_it_was_not_told(rehearsal):
    """HWP-8: every joint, within tolerances fixed in advance."""
    truth, _, joints = rehearsal
    wrong = []
    for i, found in enumerate(joints):
        if abs(found["latency_s"] - truth.latency_s) > LATENCY_S:
            wrong.append((i, "latency_s", found["latency_s"], truth.latency_s))
        real = {
            "inertia_kg_m2": truth.inertia[i],
            "coulomb_nm": truth.coulomb[i],
            "gravity_scale": truth.gravity_scale,
        }
        for name, tolerance in RELATIVE.items():
            if found[name] is not None and abs(found[name] / real[name] - 1) > tolerance:
                wrong.append((i, name, found[name], float(real[name])))
    assert not wrong


def test_gravity_scale_is_withheld_where_the_pose_cannot_show_it(rehearsal):
    """HWP-8: no number is better than a made-up one."""
    _, _, joints = rehearsal
    assert joints[0]["gravity_scale"] is not None  # shoulder pitch carries the arm
    assert any(joint["gravity_scale"] is None for joint in joints)


def test_a_joint_that_does_not_follow_is_refused(rehearsal):
    """HWP-8: a stuck joint yields an error, not parameters."""
    _, records, _ = rehearsal
    stuck = [{**r, "q": [HOME[0], *r["q"][1:]]} for r in records]
    with pytest.raises(ValueError, match="joint 0"):
        fit(stuck, ARM_KP, ARM_KD)


def test_a_noisy_encoder_is_refused(rehearsal):
    """HWP-8: at 1e-3 rad the fit is off by a fifth and its repeats agree."""
    _, records, _ = rehearsal
    rng = np.random.default_rng(0)
    noisy = [{**r, "q": list(np.array(r["q"]) + rng.normal(0, 1e-3, 7))} for r in records]
    with pytest.raises(ValueError, match="encoder noise"):
        fit(noisy, ARM_KP, ARM_KD)


def test_a_drive_that_delivers_less_torque_shows(rehearsal):
    """HWP-8: the dynamics alone cannot tell weak gains from a heavy arm. The
    ratio is a coarse check, about 10 %, worst on the light wrist joints."""
    _, records, joints = rehearsal
    assert all(j["torque_ratio"] == pytest.approx(1.0, abs=0.1) for j in joints)
    weak = [{**r, "tau_est": [0.8 * v for v in r["tau_est"]]} for r in records]
    found = fit(weak, ARM_KP, ARM_KD)
    assert all(j["torque_ratio"] == pytest.approx(0.8, abs=0.08) for j in found)


def test_a_log_with_a_gap_is_refused(rehearsal):
    """HWP-7: missing time is not interpolated over."""
    _, records, _ = rehearsal
    with pytest.raises(ValueError, match="gap"):
        fit(records[:2000] + records[2100:], ARM_KP, ARM_KD)


def test_excitation_moves_one_joint_at_a_time_inside_the_limits():
    lower, upper = arm_limits()
    targets = excitation(HOME, 0.1, lower, upper)
    assert ((np.abs(targets - HOME) > 1e-9).sum(axis=1) <= 1).all()
    assert (targets >= lower).all() and (targets <= upper).all()
    assert np.abs(targets - HOME).max(axis=0) == pytest.approx(np.full(7, 0.1))
    assert len(targets) == 100 + 7 * REPEATS * len(_joint_profile(0.1))


def test_excitation_refuses_a_pose_too_close_to_a_limit():
    lower, upper = arm_limits()
    with pytest.raises(ValueError, match="limits"):
        excitation(upper - 0.05, 0.1, lower, upper)


def test_recorder_keeps_what_was_sent_and_passes_everything_on():
    class Arm:
        sent = None

        def read_state(self):
            return {"q": np.zeros(7), "mode_machine": 15}

        def write_arm(self, *args):
            self.sent = args

        def disconnect(self):
            return "done"

    arm = Arm()
    bus = RecordingArmBus(arm, lambda: 5)
    bus.read_state()
    bus.write_arm(np.ones(7), 0.5, np.full(7, 2.0))
    assert arm.sent[1] == 0.5
    assert bus.records[0]["ref"] == [1.0] * 7 and bus.records[0]["tau_ff"] == [2.0] * 7
    assert bus.disconnect() == "done"


def test_cli_fits_a_log_and_keeps_its_source(rehearsal, tmp_path):
    """CON-8, HWP-8: a simulated log stays labelled simulated."""
    _, records, joints = rehearsal
    log = tmp_path / "log.jsonl"
    header = {"source": "simulated", "kp": ARM_KP, "kd": ARM_KD}
    log.write_text("".join(json.dumps(row) + "\n" for row in [header, *records]))
    run = subprocess.run([sys.executable, TOOL, "fit", log], capture_output=True, text=True)
    result = json.loads(run.stdout)
    assert run.returncode == 0 and result["source"] == "simulated"
    assert list(result["joints"].values()) == joints


def test_cli_reports_a_bad_log_as_json(tmp_path):
    """CON-8: exit 1 and a reason."""
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps({"source": "simulated", "kp": 60, "kd": 1.5}) + "\n")
    run = subprocess.run([sys.executable, TOOL, "fit", log], capture_output=True, text=True)
    assert run.returncode == 1 and not json.loads(run.stdout)["ok"]
