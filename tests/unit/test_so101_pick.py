"""tools/so101_pick.py: paths for a contact grasp with the SO-101 (issue #718)."""

import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from aisle.kinematics import so101_chain

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL = REPO_ROOT / "tools/so101_pick.py"


def _load():
    spec = importlib.util.spec_from_file_location("so101_pick", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pick = _load()


@pytest.fixture(scope="module")
def paths():
    return {name: (size, pick.plan(size)) for name, size in pick.boxes()}


def test_every_box_has_a_path_within_the_joint_limits(paths):
    """SCN-3 in spirit: nothing is placed where the arm cannot pick it."""
    chain = so101_chain()
    assert len(paths) == 5
    for name, (_, path) in paths.items():
        assert path is not None, name
        for q in path.values():
            assert (q >= np.array(chain.q_min) - 1e-9).all(), name
            assert (q <= np.array(chain.q_max) + 1e-9).all(), name


def test_the_hand_goes_to_the_box_itself(paths):
    """#718: the frozen profile stops 12 cm above the box; here the tool point is
    inside it, beside the box centre by half its width when the finger touches."""
    chain = so101_chain()
    for size, path in paths.values():
        point, frame = chain.forward(path["meet"][0])
        centre = np.array([pick.PAN_X_M + pick.RADIUS_M, 0.0])
        assert abs(point[2] - (size[2] - pick.DROP_M - pick.REACH_IN_M)) < 2e-3
        assert np.linalg.norm(point[:2] - centre - frame[:2, 0] * size[1] / 2) < 2e-3
        assert abs(frame[2, 0]) < 0.01  # the jaw axis is level


def test_the_box_is_turned_to_the_jaws(paths):
    """A box that stands askew between the jaws would slip for that reason alone."""
    chain = so101_chain()
    for _, path in paths.values():
        yaw, jaw = pick.facing(path), chain.forward(path["meet"][0])[1][:, 0]
        side = np.array([-math.sin(yaw), math.cos(yaw)])
        assert abs(side @ jaw[:2]) == pytest.approx(1.0, abs=1e-3)
        assert abs(yaw) < math.radians(10)


def test_the_lift_clears_the_tallest_neighbour(paths):
    chain = so101_chain()
    tallest = max(size[2] for size, _ in paths.values())
    for _, path in paths.values():
        rise = chain.forward(path["lift"][-1])[0][2] - chain.forward(path["meet"][0])[0][2]
        assert rise > tallest


@pytest.mark.parametrize("deg", [-60.0, 30.0, 95.0])
def test_turning_moves_the_hand_along_the_arc(paths, deg):
    """Counted the wrong way round, the hand goes to the mirrored slot."""
    chain = so101_chain()
    _, path = paths["amoxicillin"]
    q = path["meet"][0]
    before, after = chain.forward(q)[0], chain.forward(pick.turned(q, math.radians(deg)))[0]
    centre = np.array([pick.PAN_X_M, 0.0])
    a, b = before[:2] - centre, after[:2] - centre
    angle = math.degrees(math.atan2(a[0] * b[1] - a[1] * b[0], a @ b))
    assert angle == pytest.approx(deg, abs=0.01)
    assert np.linalg.norm(a) == pytest.approx(np.linalg.norm(b), abs=1e-5)
    assert after[2] == pytest.approx(before[2], abs=1e-6)


def test_the_plan_command_reports_json():
    """CON-8: JSON on stdout, exit 0."""
    run = subprocess.run(
        [sys.executable, str(TOOL), "plan"], capture_output=True, text=True, check=True
    )
    report = json.loads(run.stdout)
    assert report["ok"] is True and all(row["path"] for row in report["rows"])
