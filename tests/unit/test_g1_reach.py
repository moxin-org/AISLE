"""23-DOF G1 reach study (ADR-71 work order 5): a simulated reachability report."""

import importlib.util
import math
from pathlib import Path

import numpy as np
import pytest

from aisle.kinematics import g1_right_chain

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("g1_reach", ROOT / "tools" / "g1_reach.py")
reach = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reach)


def test_arm_is_the_29dof_arm_without_its_last_two_wrist_joints():
    """ADR-71: same joints, same order, up to the wrist roll."""
    assert reach.arm(0.14).joint_names == g1_right_chain().joint_names[:5]


def test_forward_matches_the_29dof_arm_with_a_straight_wrist():
    """With wrist pitch and yaw at zero both arms put the tool on the same line."""
    q = np.array([[0.3, -0.6, -0.4, 0.2, 0.7]])
    long = reach.WRIST_ROLL_TO_YAW_M + 0.1393
    pos, axis = reach.forward(np.zeros(1), q[:, :4], long)
    want, rotation = g1_right_chain().forward(np.concatenate([q[0], [0.0, 0.0]]))
    assert np.allclose(pos[0], want, atol=1e-9)
    assert np.allclose(axis[0], rotation[:, 2], atol=1e-7)


def test_wrist_roll_does_not_move_the_tool_point():
    """So five joints give a tool point and one more choice, not a full pose."""
    arm = reach.arm(0.14)
    base = np.array([0.1, -0.4, 0.2, 0.5, 0.0])
    a, _ = arm.forward(base)
    b, _ = arm.forward(base + [0, 0, 0, 0, 1.0])
    assert np.allclose(a, b, atol=1e-9)


@pytest.mark.parametrize("waist", [False, True])
def test_a_reported_solution_really_reaches_the_target(waist):
    """CON-5 and honesty: every pose counted as reachable is checked by FK."""
    q0 = np.array([[-0.4, -0.3, 0.2, 0.4]])
    pos, axis = reach.forward(np.array([0.2 if waist else 0.0]), q0, 0.14)
    down = math.degrees(math.asin(-axis[0, 2]))
    heading = math.degrees(math.atan2(axis[0, 1], axis[0, 0]))
    got = reach.solve(pos, np.array([down]), np.array([heading]), 0.14, waist=waist, seed=0)
    assert got.ok[0]
    p, a = reach.forward(got.q[:, 0], got.q[:, 1:], 0.14)
    assert np.linalg.norm(p[0] - pos[0]) < reach.POS_TOL_M
    assert abs(math.degrees(math.asin(-a[0, 2])) - down) < reach.ANGLE_TOL_DEG


def test_a_point_out_of_reach_is_refused():
    got = reach.solve(
        np.array([[2.0, 0.0, 1.0]]), np.array([0.0]), np.array([0.0]), 0.14, waist=True, seed=0
    )
    assert not got.ok[0]


def test_same_seed_same_answer():
    """CON-5."""
    args = (np.array([[0.3, -0.2, 0.95]]), np.array([20.0]), np.array([0.0]), 0.14)
    a, b = (reach.solve(*args, waist=True, seed=3) for _ in range(2))
    assert np.array_equal(a.q, b.q) and np.array_equal(a.ok, b.ok)


def test_a_free_waist_never_loses_a_target():
    """The waist may stay at zero, so it can only add poses."""
    point = np.repeat([[0.24, -0.175, 0.87]], 4, axis=0)
    down, heading = np.array([15.0, 30.0, 45.0, 60.0]), np.zeros(4)
    still = reach.solve(point, down, heading, 0.14, waist=False, seed=0)
    free = reach.solve(point, down, heading, 0.14, waist=True, seed=0)
    assert still.ok.all() and free.ok.all()
    off = [reach.heading_error(s, heading, down) for s in (still, free)]
    assert (off[1] <= off[0] + 1.0).all()
