"""23-DOF G1 pick plan for boxes on an arc (ADR-71 work order 5)."""

import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import g1_arc_pick as arc  # noqa: E402
import g1_reach as reach  # noqa: E402


@pytest.fixture(scope="module")
def paths():
    return arc.plan()


def _frames(path):
    q = np.concatenate([path.stages[k] for k in arc.STAGES])
    return q, *reach.arm(reach.DEX1_MOUNT_M + arc.GRASP_DEPTH_M).forward_batch(q)


def test_every_slot_has_a_whole_path_inside_the_joint_limits(paths):
    chain = reach.arm(reach.DEX1_MOUNT_M)
    assert len(paths) == len(arc.LAYOUT)
    for path in paths:
        q, _, _ = _frames(path)
        assert (q >= np.array(chain.q_min) - 1e-6).all()
        assert (q <= np.array(chain.q_max) + 1e-6).all()


def test_the_box_stays_upright_from_shelf_to_tray(paths):
    """The jaw stays level and the approach angle constant, so nothing tips the box."""
    for path in paths:
        _, _, rotation = _frames(path)
        assert np.abs(rotation[:, 2, 1]).max() < 0.01
        down = np.degrees(np.arcsin(-rotation[:, 2, 0]))
        assert np.abs(down - arc.DOWN_DEG).max() < 1.0


def test_no_joint_jumps_along_the_path(paths):
    """A jump would be a change of arm branch, or the hand turning over."""
    for path in paths:
        q, _, _ = _frames(path)
        assert np.abs(np.diff(q, axis=0)).max() < arc.MAX_JOINT_STEP


def test_the_path_starts_at_the_slot_and_ends_over_the_tray(paths):
    mount = reach.DEX1_MOUNT_M + arc.GRASP_DEPTH_M
    for path in paths:
        grasp, _ = reach.forward(np.zeros(1), path.stages["grasp"][:, :4], mount)
        assert np.allclose(grasp[0], path.point, atol=2e-3)
        release, _ = reach.forward(np.zeros(1), path.stages["lower"][-1:, :4], mount)
        assert np.allclose(release[0, :2], arc.TRAY_XY, atol=2e-3)


def test_the_open_hand_clears_every_neighbour_on_the_way_in(paths):
    """0.064 m is the half width of the open Dex1 (mesh 0.039 plus travel 0.0245)."""
    for path in paths:
        ahead = np.array([math.cos(path.heading), math.sin(path.heading)])
        side = np.array([-ahead[1], ahead[0]])
        for other in paths:
            if other is path:
                continue
            gap = other.point[:2] - path.point[:2]
            if -0.40 < gap @ ahead < 0.09:
                assert abs(gap @ side) > 0.064 + 0.03


def test_a_slot_out_of_reach_is_refused():
    with pytest.raises(ValueError, match="no path for slot"):
        arc.plan(layout=((0.9, 0.0, 0),))


def test_the_derived_model_drops_only_the_two_wrist_joints():
    root = ET.fromstring(arc.urdf_23dof(reach.DEX1_MOUNT_M))
    moving = {j.get("name") for j in root.iter("joint") if j.get("type") != "fixed"}
    base = ET.parse(ROOT / "assets/g1/g1_29dof_mode_15_with_dex1_1.urdf").getroot()
    before = {j.get("name") for j in base.iter("joint") if j.get("type") != "fixed"}
    assert before - moving == {"right_wrist_pitch_joint", "right_wrist_yaw_joint"}


def test_a_miss_moves_the_hand_by_that_much_and_nothing_else(paths):
    """The gap test is only as good as the disturbance it applies."""
    mount = reach.DEX1_MOUNT_M + arc.GRASP_DEPTH_M
    q = np.concatenate([p.stages["grasp"] for p in paths])
    shift = np.array([0.012, -0.009, 0.005])
    moved = arc.missed(arc.Tracker(mount, arc.DOWN_DEG), q, np.tile(shift, (len(q), 1)))
    before, axis = reach.forward(np.zeros(len(q)), q[:, :4], mount)
    after, axis_moved = reach.forward(np.zeros(len(q)), moved[:, :4], mount)
    assert np.allclose(after - before, shift, atol=1e-3)
    assert np.allclose(axis_moved[:, 2], axis[:, 2], atol=0.01)
    assert np.array_equal(moved[:, 4], q[:, 4])
