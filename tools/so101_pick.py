"""so101_pick: can the SO-101 pick the boxes by contact? (issue #718)

  plan     joint paths for each box, no simulator
  contact  the same paths in Genesis: grasp by contact, no carry latch

Boxes stand on an arc around the arm's first joint, each turned to face it, and the tray is on
the same arc, so carrying a box is a turn of the first joint. The arm stands above
the board (`--drop`) and reaches down at a steep angle: its jaws form a V at these
box widths and push a box away from the palm, so the board has to be behind it.

A development check in simulation, not hardware evidence, and not the frozen scene.

CON-8: JSON stdout, logs stderr, exit 0 iff ok."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import sys
import tomllib
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "src")]

from aisle.kinematics import so101_chain  # noqa: E402

#: the first joint's axis in the base frame; radii are measured from it
PAN_X_M = 0.0388353
RADIUS_M, DROP_M, DOWN_DEG = 0.22, 0.10, 75.0
#: how far the tool point goes below the top of the box
REACH_IN_M = 0.045
CLEAR_TOP_M, LIFT_M = 0.015, 0.125
#: the fixed finger's tip lies on the tool axis; the open hand keeps this distance
FINGER_CLEAR_M = 0.008
SLOTS_DEG = (-60.0, -30.0, 0.0, 30.0, 60.0)
TRAY_DEG = 95.0
MAX_JOINT_STEP = 0.35
JAW_OPEN, JAW_CLOSED = 0.9, -0.17
#: official MJCF of the pinned source commit (assets/so101/PROVENANCE.toml), class sts3215
MOTOR = {"kp": 998.22, "kv": 2.731, "damping": 0.60, "armature": 0.028, "frictionloss": 0.052}
MOTOR_NM = 2.94
#: the scene's single 10 ms step is too coarse for these motors; 10 and 25 agree
SUBSTEPS = 10
#: Genesis takes the higher friction of two surfaces, so the box decides (#721)
ROBOT_FRICTION = 0.30
STAGES = ("approach", "meet", "lift")


def boxes() -> list[tuple[str, list[float]]]:
    meds = tomllib.loads((REPO_ROOT / "src/aisle/scenes/meds.toml").read_text())
    return [(k, v["size"]) for k, v in meds.items() if isinstance(v, dict) and "size" in v]


def _error(q: np.ndarray, points: np.ndarray, down: float) -> np.ndarray:
    pos, frame = so101_chain().forward_batch(q)
    # tool point, approach angle, jaw axis level
    return np.column_stack([(pos - points) * 5.0, frame[:, 2, 2] + math.sin(down), frame[:, 2, 0]])


def solve(q, points, down: float, iterations: int = 40) -> tuple[np.ndarray, np.ndarray]:
    chain, eps = so101_chain(), 1e-6
    low, high = np.array(chain.q_min), np.array(chain.q_max)
    for _ in range(iterations):
        err = _error(q, points, down)
        if np.abs(err).max() < 1e-4:
            break
        jac = np.stack([(_error(q + eps * d, points, down) - err) / eps for d in np.eye(5)], 2)
        jt = jac.transpose(0, 2, 1)
        step = np.linalg.solve(jt @ jac + 1e-6 * np.eye(5), jt @ err[:, :, None])[:, :, 0]
        size = np.abs(step).max(axis=1, keepdims=True)
        q = np.clip(q - step * np.minimum(1, 0.3 / np.maximum(size, 1e-9)), low, high)
    return q, np.abs(_error(q, points, down)).max(axis=1) < 5e-3


def plan(
    size, radius=RADIUS_M, drop=DROP_M, down_deg=DOWN_DEG, reach_in=REACH_IN_M, starts=48
) -> dict | None:
    """Joint waypoints for a box at azimuth zero, or None if there is no path."""
    chain, down = so101_chain(), math.radians(down_deg)
    low, high = np.array(chain.q_min), np.array(chain.q_max)
    top = np.array([PAN_X_M + radius, 0.0, size[2] - drop - reach_in])
    q = np.random.default_rng(0).uniform(low, high, (starts, 5))
    q[:, 0] = 0.0

    def beside(q, clear):
        # the box centre lies this far along the jaw axis from the fixed finger
        return top + chain.forward_batch(q)[1][:, :, 0] * (clear + size[1] / 2)

    good = np.ones(starts, dtype=bool)
    q, _ = solve(q, np.tile(top, (starts, 1)), down)
    for _ in range(3):
        q, good = solve(q, beside(q, FINGER_CLEAR_M), down)

    def line(q, step, count):
        ok, out = good.copy(), []
        origin = chain.forward_batch(q)[0]
        for i in range(1, count + 1):
            moved, fine = solve(q, origin + step * i / count, down, 12)
            ok &= fine & (np.abs(moved - q).max(axis=1) < MAX_JOINT_STEP)
            q = moved
            out.append(q)
        return ok, out

    back = (reach_in + CLEAR_TOP_M) / math.sin(down)
    axis = chain.forward_batch(q)[1][:, :, 2]
    ok_in, approach = line(q, -axis * back, 8)
    meet, ok_meet = solve(q, beside(q, 0.0), down, 12)
    ok_up, lift = line(meet, np.array([0.0, 0.0, LIFT_M]), 10)
    good &= ok_in & ok_meet & ok_up
    if not good.any():
        return None
    best = np.where(good)[0][np.argmin(np.abs(q[good]).max(axis=1))]
    return {
        "approach": np.stack([*approach[::-1], q])[:, best],
        "meet": meet[best][None],
        "lift": np.stack(lift)[:, best],
    }


def facing(path: dict) -> float:
    """The turn of a box whose sides are parallel to the jaws. The hand sits beside the
    first joint's axis, so this is a few degrees off the slot's own direction."""
    jaw = so101_chain().forward(path["meet"][0])[1][:, 0]
    return math.remainder(math.atan2(-jaw[0], jaw[1]), math.pi)


def turned(q: np.ndarray, angle) -> np.ndarray:
    """The same posture turned about the vertical; the first joint counts clockwise."""
    out = q.copy()
    out[..., 0] -= angle
    return out


def contact(args) -> list[dict]:
    """Five environments, one target slot each; every box takes every slot over
    `--rotate` 0 to 4. The neighbours stand in place, so a collision shows."""
    import genesis as gs

    physics = tomllib.loads((REPO_ROOT / "src/aisle/scenes/physics.toml").read_text())
    joints = physics["embodiment"]["so101"]["arm_joint_names"]
    materials, dt = physics["materials"], physics["sim"]["dt"]
    items = boxes()
    items = items[args.rotate :] + items[: args.rotate]
    paths = [plan(size, args.radius, args.drop, args.down, args.reach_in) for _, size in items]
    missing = [name for (name, _), path in zip(items, paths, strict=True) if path is None]
    if missing:
        raise ValueError(f"no path for {missing}")
    n, azimuth = len(items), np.radians(SLOTS_DEG)
    stages = {k: turned(np.stack([p[k] for p in paths], axis=1), azimuth) for k in STAGES}

    def yaw_quat(h):
        return (math.cos(h / 2), 0.0, 0.0, math.sin(h / 2))

    def spot(angle, z):
        return (args.radius * math.cos(angle), args.radius * math.sin(angle), z)

    gs.init(backend=gs.cpu, logging_level="error", seed=0)
    scene = gs.Scene(
        sim_options=gs.options.SimOptions(dt=dt, substeps=args.substeps),
        rigid_options=gs.options.RigidOptions(enable_neutral_collision=True),
        show_viewer=False,
    )
    # one flat board: shelf and tray area; the arm's base stands `drop` above it
    scene.add_entity(
        gs.morphs.Box(size=(1.0, 1.0, 0.02), pos=(0, 0, -args.drop - 0.01), fixed=True),
        material=gs.materials.Rigid(friction=materials["shelf"]["friction"]),
    )
    robot = scene.add_entity(
        gs.morphs.URDF(
            file=str(REPO_ROOT / "assets/so101/so101.urdf"),
            pos=(-PAN_X_M, 0, 0), fixed=True, convexify=True, decompose_robot_error_threshold=0.0,
        ),
        material=gs.materials.Rigid(friction=ROBOT_FRICTION),
    )  # fmt: skip
    bodies = [
        scene.add_entity(
            gs.morphs.Box(size=tuple(size), pos=spot(angle, 1.0)),
            material=gs.materials.Rigid(
                friction=args.grip_friction, rho=materials["box"]["density_kg_m3"]
            ),
        )
        for angle, (_, size) in zip(azimuth, items, strict=True)
    ]
    scene.build(n_envs=n)
    arm = [robot.get_joint(name).dofs_idx_local[0] for name in joints]
    jaw = [robot.get_joint("gripper").dofs_idx_local[0]]
    for name, value in MOTOR.items():
        getattr(robot, f"set_dofs_{name}")(np.full(6, value), arm + jaw)
    robot.set_dofs_force_range(np.full(6, -MOTOR_NM), np.full(6, MOTOR_NM), arm + jaw)

    current, opening = stages["approach"][0].copy(), JAW_OPEN
    full = np.zeros((n, robot.n_dofs))
    full[:, arm], full[:, jaw] = current, opening
    robot.set_dofs_position(full)
    rng = np.random.default_rng(args.seed)
    for j, body in enumerate(bodies):
        at = np.tile(spot(azimuth[j], items[j][1][2] / 2 + 0.0005 - args.drop), (n, 1))
        at[:, :2] += rng.uniform(-args.offset, args.offset, (n, 2))
        turn = azimuth[j] + facing(paths[j]) + np.radians(rng.uniform(-args.turn, args.turn, n))
        body.set_pos(at)
        body.set_quat(np.array([yaw_quat(h) for h in turn]))
    peak = np.zeros((n, 6))

    def go(q, target, speed=0.6, hold=0):
        """Straight in joint space; the jaw moves at most 1 rad/s."""
        nonlocal current, opening, peak
        time = max(np.abs(q - current).max() / speed, abs(target - opening) / 1.0)
        steps = max(1, math.ceil(time / dt))
        for i in range(1, steps + hold + 1):
            part = min(1.0, i / steps)
            robot.control_dofs_position(current + (q - current) * part, arm)
            robot.control_dofs_position(np.full((n, 1), opening + (target - opening) * part), jaw)
            scene.step()
            force = robot.get_dofs_control_force(arm + jaw).cpu().numpy()
            peak = np.maximum(peak, np.abs(force))
        current, opening = q.copy(), target

    def state():
        pos = np.stack([b.get_pos().cpu().numpy() for b in bodies], axis=1)
        q = np.stack([b.get_quat().cpu().numpy() for b in bodies], axis=1)
        up = 1 - 2 * (q[..., 1] ** 2 + q[..., 2] ** 2)
        return pos, np.degrees(np.arccos(np.clip(up, -1, 1)))

    own = np.arange(n)
    go(current, JAW_OPEN, hold=50)
    before, _ = state()
    for q in stages["approach"][1:]:
        go(q, JAW_OPEN)
    go(stages["meet"][0], JAW_OPEN, speed=0.2, hold=20)
    go(current, JAW_CLOSED, hold=80)
    closed, _ = state()
    for q in stages["lift"]:
        go(q, JAW_CLOSED)
    go(current, JAW_CLOSED, hold=30)
    lifted, tilt = state()
    to_tray = math.radians(TRAY_DEG) - azimuth
    go(turned(current, to_tray), JAW_CLOSED, hold=40)
    for q in stages["lift"][::-1]:
        go(turned(q, to_tray), JAW_CLOSED)
    go(current, JAW_CLOSED, hold=20)
    go(current, JAW_OPEN, hold=40)
    for q in stages["approach"][::-1]:
        go(turned(q, to_tray), JAW_OPEN, speed=0.3)
    go(current, JAW_OPEN, hold=40)
    after, end_tilt = state()
    moved = np.linalg.norm(after - before, axis=2)
    moved[own, own] = 0.0
    goal = np.array(spot(math.radians(TRAY_DEG), 0.0)[:2])
    rows = []
    for k in range(n):
        off = float(np.linalg.norm(after[k, k, :2] - goal))
        rows.append(
            {
                "slot_deg": SLOTS_DEG[k],
                "box": items[k][0],
                "delivered": bool(
                    off < 0.05 and after[k, k, 2] > -args.drop and end_tilt[k, k] < 10
                ),
                "from_goal_mm": round(off * 1000, 1),
                "pushed_mm": round(float(np.linalg.norm(closed[k, k] - before[k, k])) * 1000, 1),
                "lift_mm": round(float(lifted[k, k, 2] - before[k, k, 2]) * 1000, 1),
                "tilt_carried_deg": round(float(tilt[k, k]), 1),
                "neighbour_moved_mm": round(float(moved[k].max()) * 1000, 1),
                "peak_torque_nm": [round(float(t), 1) for t in peak[k]],
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "contact"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--radius", type=float, default=RADIUS_M)
        cmd.add_argument("--drop", type=float, default=DROP_M, help="arm base above the board")
        cmd.add_argument("--down", type=float, default=DOWN_DEG, help="approach, deg below level")
        cmd.add_argument("--reach-in", type=float, default=REACH_IN_M, help="below the box top")
        if name == "contact":
            cmd.add_argument("--grip-friction", type=float, default=0.80)
            cmd.add_argument("--substeps", type=int, default=SUBSTEPS)
            cmd.add_argument("--rotate", type=int, choices=range(5), default=0)
            cmd.add_argument("--seed", type=int, default=0)
            cmd.add_argument("--offset", type=float, default=0.0, help="box offset, +- metres")
            cmd.add_argument("--turn", type=float, default=0.0, help="box turn, +- degrees")
    args = parser.parse_args(argv)
    if args.command == "plan":
        rows = [
            {
                "box": name,
                "path": plan(size, args.radius, args.drop, args.down, args.reach_in) is not None,
            }
            for name, size in boxes()
        ]
    else:
        # the engine prints to stdout
        with contextlib.redirect_stdout(sys.stderr):
            rows = contact(args)
    print(json.dumps({"ok": True, "evidence": "simulation, not hardware evidence", "rows": rows}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
