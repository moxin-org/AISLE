"""Pick-and-place planner for the SO-101 built on the vendor node's own ``pick`` planner.

The spec-so101-planner node runs it when its graph sets
``AISLE_PLANNER_WAYPOINTS=so101_pick`` (graphs/pick_at_so101_pick.yaml): the same node,
manifest and ports, with a different source of waypoints: instead of AISLE's
``StagedPlan`` (ik-trajectory) they come from ``so_arm101_node.pick``, the planner the
real arm uses, so this graph checks that code in simulation. The stages are the same
(rise, staging, pregrasp, preclose, advance, close, lift, retract, transfer, lower,
release, clear, home), and so are the speeds and gripper openings, derived from the
embodiment's physics profile as the SPEC planner derives them.

Every waypoint is checked with ``plan_joint_state`` (the vendor node's dry run: limits,
TCP floor) before its ``move_to_joint_state``; a refused dry run, or one with blockers,
aborts the plan. So does any move (or the enable) that does not answer ok, whatever its
code: unlike spec-so101-planner, which continues past NOT_REACHED, the next step here
may close the gripper on an object the arm never reached, and its dry run checks limits
and the floor, not that the previous move arrived. A blocked gripper is expected
when holding an object, but a blocked release must stop the arm before it lifts away.

The vendor package must be importable: install it, or point ``AISLE_SO101_NODE_SRC`` at
a so-arm101-dora-node checkout (as for spec-so101).
"""

from __future__ import annotations

import math
import os
import sys

import numpy as np

from aisle.nodes.spec_so101_planner import EASE_PEAK, NS, RAD_S, Planner, Step, gripper_percent

PLAN_VERB = f"{NS}.plan_joint_state"
MOVE_VERB = f"{NS}.move_to_joint_state"
# Stage velocity scales of StagedPlan (ik_trajectory); the retract and transfer scales
# come from the physics profile.
STAGE_VEL = {
    "rise": 1.0,
    "staging": 1.0,
    "pregrasp": 1.0,
    "preclose": 1.0,
    "advance": 1.0,
    "close": 1.0,
    "lift": 0.5,
    "retract": None,  # trajectory_retract_vel_scale
    "transfer": None,  # trajectory_transfer_vel_scale
    "lower": 0.35,
    "release": 0.35,
    "clear": 1.0,
    "home": 1.0,
}


def import_pick():
    """The vendor package's ``pick``, ``aisle`` and ``motion`` modules."""
    src = os.environ.get("AISLE_SO101_NODE_SRC")
    if src and os.path.abspath(src) not in sys.path:
        sys.path.insert(0, os.path.abspath(src))
    from so_arm101_node import aisle, motion, pick

    return pick, aisle, motion


def stage_speeds(profile: dict, max_speed_deg_s: float) -> dict[str, float]:
    """Per-stage speeds (deg/s) as spec-so101-planner sends them for StagedPlan."""
    vel = dict(STAGE_VEL)
    vel["retract"] = float(profile.get("trajectory_retract_vel_scale", 0.5))
    vel["transfer"] = float(profile.get("trajectory_transfer_vel_scale", 0.35))
    return {
        stage: round(min(max_speed_deg_s, EASE_PEAK * RAD_S * float(v)), 2)
        for stage, v in vel.items()
    }


def quat_to_rotation(q) -> list[list[float]]:
    x, y, z, w = (float(v) for v in q)
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ]


class PickAtPlanner(Planner):
    def __init__(
        self, send, *, stride_deg: float, max_speed_deg_s: float, embodiment: str = "so101"
    ):
        from aisle.scenes.pharmacy import load_physics

        super().__init__(
            send, stride_deg=stride_deg, max_speed_deg_s=max_speed_deg_s, embodiment=embodiment
        )
        self.pick, vendor_aisle, motion = import_pick()
        profile = load_physics()["embodiment"][embodiment]
        limits = {
            joint: (math.degrees(lo), math.degrees(hi))
            for joint, (lo, hi) in vendor_aisle.URDF_LIMITS_RAD.items()
        }
        self.bounds = self.pick.usable_bounds(limits, motion.Limits().joint_margin_deg)
        self.free_yaw = bool(profile.get("ik_free_yaw", False))
        self.profile_args = {
            "lift_m": float(profile["trajectory_lift_m"]),
            "staging_z": float(profile["trajectory_staging_z"]),
            "transfer_z": float(profile["trajectory_transfer_z"]),
            "pregrasp_pct": gripper_percent(float(profile.get("gripper_pregrasp_cmd", 0.0))),
            "grasp_pct": gripper_percent(float(profile.get("gripper_grasp_cmd", 1.0))),
            "speeds": stage_speeds(profile, max_speed_deg_s),
        }
        self.home_deg = {
            joint: math.degrees(float(v))
            for joint, v in zip(self.pick.BODY_JOINTS, self.home, strict=False)
        }

    def plan(self, pose: np.ndarray, metadata: dict) -> list:
        """pick + place waypoints for one grasp_pose; raises the vendor's PlanError."""
        from aisle.nodes.ik_trajectory import PLACE_TCP_Z

        pick = self.pick
        r = quat_to_rotation(pose[3:7])
        grasp = pick.Grasp(
            tuple(float(v) for v in pose[:3]),
            approach=(r[0][2], r[1][2], r[2][2]),
            jaw=(r[0][0], r[1][0], r[2][0]),
            free_yaw=self.free_yaw,
        )
        profile = pick.Profile(
            approach_m=float(metadata.get("approach_m", 0.15)), **self.profile_args
        )
        dest = metadata.get("place_xy") or self.tray_xy
        place = (float(dest[0]), float(dest[1]), float(metadata.get("place_tcp_z", PLACE_TCP_Z)))
        picked = pick.plan_pick(grasp, self.home_deg, self.bounds, profile)
        placed = pick.plan_place(
            place, picked[-1].joints, grasp, self.bounds, profile, self.home_deg
        )
        return pick.thin(picked + placed, self.stride_deg)

    def on_grasp_pose(self, pose: np.ndarray, metadata: dict) -> str:
        if self.busy:
            return "ignored: a plan is executing"
        try:
            waypoints = self.plan(np.asarray(pose, dtype=np.float64).reshape(7), metadata)
        except self.pick.PlanError as e:
            return f"plan failed: {e}"
        steps: list[Step] = []
        for w in waypoints:
            joints = {
                j: round(float(v), 2 if j == self.pick.GRIPPER else 3) for j, v in w.joints.items()
            }
            params = {"joints": joints, "speed_deg_s": round(float(w.speed_deg_s), 2)}
            steps.append(Step(w.stage, PLAN_VERB, params))
            steps.append(Step(w.stage, MOVE_VERB, params))
        if not self.enabled:
            steps.insert(0, Step("enable", f"{NS}.enable_torque", {}))
        self.queue = steps
        stages = len({w.stage for w in waypoints})
        return f"plan ready: {stages} stages, {len(waypoints)} waypoints, {len(steps)} requests"

    def on_response(self, response: dict, sim_s: float) -> str | None:
        if self.pending is None or response.get("request_id") != self.pending:
            return None
        step = self.queue[0]
        data = response.get("data") or {}
        code = str(response.get("code"))
        if not response.get("ok"):
            reason = code
        elif step.verb == PLAN_VERB and data.get("blockers"):
            reason = f"blockers {data['blockers']}"
        elif step.verb == MOVE_VERB and step.stage == "release" and data.get("gripper_blocked"):
            # The controller can report ok after the arm settles but the jaw times out.
            reason = "gripper blocked"
        else:
            return super().on_response(response, sim_s)

        self.pending, self.queue = None, []
        entry = {"stage": step.stage, "code": code, "sim_s": round(sim_s, 2)}
        if step.verb == PLAN_VERB:
            entry["dry_run"] = True
            reason = f"the dry run was refused: {reason}"
        elif data.get("gripper_blocked"):
            entry["gripper_blocked"] = True
        self.log.append(entry)
        msg = (response.get("msg") or "")[:120]
        return f"plan aborted at {step.stage}: {reason} {msg}".rstrip()
