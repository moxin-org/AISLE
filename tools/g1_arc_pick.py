"""g1_arc_pick: can the 23-DOF G1 pick boxes that stand on an arc? (ADR-71 work order 5)

  plan     joint paths for the five slots, no simulator
  contact  the same paths in Genesis: grasp by contact, no carry latch

The arm (see tools/g1_reach.py) can hold one approach angle and keep the jaw level
along a whole path, but its heading follows from the position. So each box is
turned to face the heading the arm has there. LAYOUT is the result of a search
over positions whose approach does not sweep a neighbour.

The gripper on the robot is not known; this assumes a Dex1 at the wrist, as on the
29-DOF arm. The arm model is the vendored one with wrist pitch and yaw removed. A
development check in simulation, not hardware evidence, and not the frozen scene.

CON-8: JSON stdout, logs stderr, exit 0 iff ok."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO_ROOT / "src"), str(REPO_ROOT / "tools")]

import g1_reach as reach  # noqa: E402

DOWN_DEG = 15.0
BOARD_Z = 0.87
TCP_Z = BOARD_Z + 0.05
TRAY_XY = (0.05, -0.46)
TRAY_SIZE = (0.12, 0.16, 0.03)
#: x, y, heading (deg) of the arm there; the box is turned to it
LAYOUT = (
    (0.24, -0.40, -22),
    (0.30, -0.26, 10),
    (0.34, -0.02, 45),
    (0.26, 0.10, 70),
    (0.12, 0.12, 104),
)
#: the grasp point sits this far beyond the Dex1 centre, or the palm meets a deep box
GRASP_DEPTH_M = 0.012
APPROACH_M, LIFT_M, BACK_M, LOWER_M, LEAVE_M = 0.11, 0.05, 0.12, 0.035, 0.10
WRIST_ROLL_LIMIT = 1.972222054
MAX_JOINT_STEP = 0.35
#: Genesis takes the higher friction of two surfaces, so the box decides (#721)
ROBOT_FRICTION = 0.30
#: the left forearm points forward at zero, into the last slot. It hangs instead, and
#: far enough out not to press on the thigh, which would twist the waist
LEFT_ARM = {"left_elbow_joint": 1.5, "left_shoulder_roll_joint": 0.35}
#: the waist must stay where it is, or the plan aims at another place; the pelvis is fixed
HELD_LIMIT_RAD = 0.02
GRIP = 0.90  # profile gripper_grasp_cmd
UP = np.array([0.0, 0.0, 1.0])
STAGES = ("approach", "grasp", "lift", "back", "transfer", "lower", "leave")


@dataclass(frozen=True)
class Path5:
    """One slot: joint waypoints (N, 5) per stage, wrist roll included."""

    slot: tuple[float, float, float]
    point: np.ndarray
    heading: float
    stages: dict[str, np.ndarray]


def _wrap(angle):
    return (angle + np.pi) % (2 * np.pi) - np.pi


class Tracker:
    """Moves a batch of arms along straight lines at one approach angle."""

    def __init__(self, mount_m: float, down_deg: float):
        self.mount, self.down = mount_m, math.radians(down_deg)
        self.low, self.high = reach.bounds()

    def heading(self, q):
        axis = reach.forward(np.zeros(len(q)), q, self.mount)[1]
        return np.arctan2(axis[:, 1], axis[:, 0])

    def _error(self, q, points):
        pos, axis = reach.forward(np.zeros(len(q)), q, self.mount)
        return np.column_stack([(pos - points) * 5.0, axis[:, 2] + math.sin(self.down)])

    def solve(self, q, points, iterations):
        eps = 1e-6
        for _ in range(iterations):
            err = self._error(q, points)
            if np.abs(err).max() < 5e-4:
                break
            jac = np.stack(
                [(self._error(q + eps * np.eye(4)[j], points) - err) / eps for j in range(4)], 2
            )
            jt = jac.transpose(0, 2, 1)
            step = np.linalg.solve(jt @ jac + 1e-6 * np.eye(4), jt @ err[:, :, None])[:, :, 0]
            size = np.abs(step).max(axis=1, keepdims=True)
            q = np.clip(q - step * np.minimum(1, 0.3 / np.maximum(size, 1e-9)), self.low, self.high)
        return q, np.abs(self._error(q, points)).max(axis=1) < 5e-3

    def line(self, q, start, end, steps):
        ok, out = np.ones(len(q), dtype=bool), []
        for i in range(1, steps + 1):
            moved, good = self.solve(q, start + (end - start) * i / steps, 10)
            ok &= good & (np.abs(moved - q).max(axis=1) < MAX_JOINT_STEP)
            q = moved
            out.append(q)
        return q, ok, np.array(out)


def level_roll(q4: np.ndarray, mount_m: float) -> np.ndarray:
    """Wrist roll that keeps the jaw axis horizontal: one branch for the whole path.
    The level jaw has two solutions half a turn apart, and changing over mid-path
    would turn the box upside down."""
    frames = reach.arm(mount_m).forward_batch(np.column_stack([q4, np.zeros(len(q4))]))[1]
    base = np.unwrap(2 * np.arctan2(-frames[:, 2, 1], frames[:, 2, 2])) / 2
    return min((base + k * np.pi for k in range(-2, 3)), key=lambda r: np.abs(r).max())


def plan(mount_m: float = reach.DEX1_MOUNT_M, down_deg: float = DOWN_DEG, layout=LAYOUT):
    """A full path per slot; ValueError if a slot has none."""
    mount = mount_m + GRASP_DEPTH_M
    tracker, starts = Tracker(mount, down_deg), 24
    points = np.repeat([[x, y, TCP_Z] for x, y, _ in layout], starts, axis=0)
    wanted = np.repeat(np.radians([h for *_, h in layout]), starts)
    slot = np.repeat(np.arange(len(layout)), starts)
    seeds = np.random.default_rng(0).uniform(tracker.low, tracker.high, (starts, 4))
    q, ok = tracker.solve(np.tile(seeds, (len(layout), 1)), points, 40)
    ok &= np.abs(_wrap(tracker.heading(q) - wanted)) < 0.12
    missing = sorted(set(range(len(layout))) - set(slot[ok].tolist()))
    if missing:
        raise ValueError(f"no path for slot {layout[missing[0]]}")
    q, p, slot = q[ok], points[ok], slot[ok]

    def ahead(q, down=0.0):
        h = tracker.heading(q)
        return np.column_stack(
            [np.cos(down) * np.cos(h), np.cos(down) * np.sin(h), np.full(len(h), -np.sin(down))]
        )

    head = tracker.heading(q)
    _, ok1, approach = tracker.line(q, p, p - APPROACH_M * ahead(q, tracker.down), 11)
    q1, ok2, lift = tracker.line(q, p, p + LIFT_M * UP, 5)
    behind = p + LIFT_M * UP - BACK_M * ahead(q)
    q2, ok3, back = tracker.line(q1, p + LIFT_M * UP, behind, 12)
    over = np.tile([*TRAY_XY, TCP_Z + LIFT_M], (len(p), 1))
    q3, ok4, transfer = tracker.line(q2, behind, over, 30)
    q4, ok5, lower = tracker.line(q3, over, over - LOWER_M * UP, 4)
    down_at = over - LOWER_M * UP
    _, ok6, leave = tracker.line(q4, down_at, down_at - LEAVE_M * ahead(q4), 10)
    good = ok1 & ok2 & ok3 & ok4 & ok5 & ok6

    paths = []
    for k, target in enumerate(layout):
        found = np.flatnonzero(good & (slot == k))
        if not len(found):
            raise ValueError(f"no path for slot {target}")
        j = min(found, key=lambda j: np.abs(q[j]).max())
        parts = [approach[::-1, j], q[j][None], lift[:, j], back[:, j], transfer[:, j],
                 lower[:, j], leave[:, j]]  # fmt: skip
        joined = np.concatenate(parts)
        joined = np.column_stack([joined, level_roll(joined, mount)])
        if np.abs(joined[:, 4]).max() > WRIST_ROLL_LIMIT:
            raise ValueError(f"wrist roll past its limit for slot {target}")
        cuts = np.cumsum([len(part) for part in parts])[:-1]
        stages = dict(zip(STAGES, np.split(joined, cuts), strict=True))
        paths.append(Path5(tuple(target), p[j], float(head[j]), stages))
    return paths


def missed(tracker: Tracker, q5: np.ndarray, shift: np.ndarray) -> np.ndarray:
    """The joints that put the hand `shift` (m, world) off the planned point, at the
    planned approach angle and wrist roll: what the box sees when the camera pose is
    wrong or the body has moved since the picture."""
    point, _ = reach.forward(np.zeros(len(q5)), q5[:, :4], tracker.mount)
    moved, _ = tracker.solve(q5[:, :4], point + shift, 4)
    return np.column_stack([moved, q5[:, 4]])


def urdf_23dof(mount_m: float) -> str:
    """The vendored G1 without wrist pitch and wrist yaw, Dex1 on the wrist roll."""
    assets = REPO_ROOT / "assets/g1"
    text = (assets / "g1_29dof_mode_15_with_dex1_1.urdf").read_text()

    def fix(text: str, joint: str, x: float) -> str:
        block = re.search(rf'<joint name="{joint}".*?</joint>', text, re.S).group(0)
        fixed = re.sub(r'type="\w+"', 'type="fixed"', block, count=1)
        fixed = re.sub(r"<limit[^>]*/>|<axis[^>]*/>", "", fixed)
        fixed = re.sub(r'<origin xyz="[^"]*"', f'<origin xyz="{x} 0 0"', fixed, count=1)
        return text.replace(block, fixed)

    text = fix(text, "right_wrist_pitch_joint", 0.0)
    text = fix(text, "right_wrist_yaw_joint", mount_m - reach.DEX1_MOUNT_M)
    link = re.search(r'<link name="right_wrist_pitch_link">.*?</link>', text, re.S).group(0)
    text = text.replace(link, re.sub(r"<(visual|collision)>.*?</\1>", "", link, flags=re.S))
    return re.sub(r'filename="(?!/)([^"]+)"', rf'filename="{assets}/\1"', text)


def boxes() -> list[tuple[str, list[float]]]:
    return [(k, v["size"]) for k, v in reach.meds().items() if isinstance(v, dict) and "size" in v]


def contact(args) -> list[dict]:
    """Five environments, one target slot each; every box takes every slot over
    `--rotate` 0 to 4. The neighbours stand in place, so a collision shows."""
    import genesis as gs

    from aisle.nodes.g1_driver import ARM_KD, ARM_KP

    profile = reach.profile()
    physics = tomllib.loads((REPO_ROOT / "src/aisle/scenes/physics.toml").read_text())
    paths, items = plan(args.mount), boxes()
    items = items[args.rotate :] + items[: args.rotate]
    n = len(paths)
    if len(items) != n:
        raise ValueError(f"{len(items)} boxes for {n} slots")
    materials = physics["materials"]
    driver = args.gains == "driver"

    def yaw_quat(h):
        return (math.cos(h / 2), 0.0, 0.0, math.sin(h / 2))

    gs.init(backend=gs.cpu, logging_level="error", seed=0)
    scene = gs.Scene(
        sim_options=gs.options.SimOptions(dt=physics["sim"]["dt"], substeps=args.substeps),
        rigid_options=gs.options.RigidOptions(enable_neutral_collision=True),
        show_viewer=False,
    )
    scene.add_entity(gs.morphs.Plane())
    shelf = gs.materials.Rigid(friction=materials["shelf"]["friction"])
    for path in paths:
        scene.add_entity(
            gs.morphs.Box(
                size=(0.075, 0.075, 0.02),
                pos=(path.point[0], path.point[1], BOARD_Z - 0.01),
                quat=yaw_quat(path.heading),
                fixed=True,
            ),
            material=shelf,
        )
    scene.add_entity(
        gs.morphs.Box(size=TRAY_SIZE, pos=(*TRAY_XY, BOARD_Z - TRAY_SIZE[2] / 2), fixed=True),
        material=gs.materials.Rigid(friction=materials["tray"]["friction"]),
    )
    with tempfile.TemporaryDirectory() as folder:
        urdf = Path(folder) / "g1_23dof_dex1.urdf"
        urdf.write_text(urdf_23dof(args.mount))
        robot = scene.add_entity(
            gs.morphs.URDF(
                file=str(urdf), fixed=True, pos=(0, 0, profile["pelvis_height_m"]),
                convexify=True, decompose_robot_error_threshold=0.0,
            ),
            # the driver sends the gravity torque; here it is exact
            material=gs.materials.Rigid(
                friction=ROBOT_FRICTION, gravity_compensation=1.0 if driver else 0.0
            ),
        )  # fmt: skip
    bodies = [
        scene.add_entity(
            gs.morphs.Box(size=tuple(size), pos=(path.point[0], path.point[1], 1.0)),
            material=gs.materials.Rigid(
                friction=args.grip_friction, rho=materials["box"]["density_kg_m3"]
            ),
        )
        for path, (_, size) in zip(paths, items, strict=True)
    ]
    scene.build(n_envs=n)

    def dof(name):
        return robot.get_joint(name).dofs_idx_local[0]

    arm = [dof(name) for name in profile["arm_joint_names"][:5]]
    fingers = [dof(name) for name in profile["gripper_joint_names"]]
    held = [i for i in range(robot.n_dofs) if i not in arm + fingers]
    waist = [dof(f"waist_{axis}_joint") for axis in ("yaw", "roll", "pitch")]
    kp = np.full(5, ARM_KP) if driver else np.array(profile["arm_kp"][:5])
    kv = np.full(5, ARM_KD) if driver else np.array(profile["arm_kv"][:5])
    for idx, p_gain, d_gain in (
        (arm, kp, kv),
        (fingers, np.array(profile["gripper_kp"]), np.array(profile["gripper_kv"])),
        (held, np.full(len(held), profile["held_kp"]), np.full(len(held), profile["held_kv"])),
    ):
        robot.set_dofs_kp(p_gain, idx)
        robot.set_dofs_kv(d_gain, idx)
    robot.set_dofs_force_range(np.full(5, -25.0), np.full(5, 25.0), arm)
    robot.set_dofs_force_range(np.full(2, -20.0), np.full(2, 20.0), fingers)

    opened = profile["gripper_open_qpos"]
    closed = opened + GRIP * (profile["gripper_close_qpos"] - opened)
    stages = {k: np.stack([p.stages[k] for p in paths], axis=1) for k in STAGES}
    current = stages["approach"][0].copy()
    full = np.zeros((n, robot.n_dofs))
    full[:, arm], full[:, fingers] = current, opened
    for name, angle in LEFT_ARM.items():
        full[:, dof(name)] = angle
    robot.set_dofs_position(full)
    robot.control_dofs_position(full[:, held], held)
    rng = np.random.default_rng(args.seed)
    for j, body in enumerate(bodies):
        at = np.tile([*paths[j].point[:2], BOARD_Z + items[j][1][2] / 2 + 0.0005], (n, 1))
        at[:, :2] += rng.uniform(-args.offset, args.offset, (n, 2))
        turn = paths[j].heading + np.radians(rng.uniform(-args.turn, args.turn, n))
        body.set_pos(at)
        body.set_quat(np.array([yaw_quat(h) for h in turn]))

    peak, waist_off = np.zeros((n, 5)), 0.0
    links = {link.idx: link.name for link in robot.links}
    moving = {i for i, name in links.items() if re.match("right_(shoulder|elbow|wrist|dex1)", name)}
    touched = [set() for _ in range(n)]
    tracker = Tracker(args.mount + GRASP_DEPTH_M, DOWN_DEG)
    side, phase = rng.uniform(0, 2 * np.pi, (2, n))
    miss = args.miss * np.column_stack([np.cos(side), np.sin(side), np.zeros(n)])
    miss[:, 2] = args.miss_z
    # the body sways along one horizontal direction, a different one per environment
    sway_side = rng.uniform(0, 2 * np.pi, n)
    sway = args.sway * np.column_stack([np.cos(sway_side), np.sin(sway_side), np.zeros(n)])
    disturbed = bool(args.miss or args.miss_z or args.sway)
    clock = 0.0

    def go(q, finger, speed=0.6, hold=0):
        nonlocal current, peak, clock, waist_off
        steps = max(1, math.ceil(np.abs(q - current).max() / (speed * physics["sim"]["dt"])))
        for i in range(1, steps + hold + 1):
            target = current + (q - current) * min(1.0, i / steps)
            if disturbed:
                wave = np.sin(2 * np.pi * args.sway_hz * clock + phase)[:, None]
                target = missed(tracker, target, miss + sway * wave)
            robot.control_dofs_position(target, arm)
            clock += physics["sim"]["dt"]
            robot.control_dofs_position(np.full((n, 2), finger), fingers)
            scene.step()
            peak = np.maximum(peak, np.abs(robot.get_dofs_control_force(arm).cpu().numpy()))
        turned = np.abs(robot.get_dofs_position(waist).cpu().numpy() - full[:, waist]).max()
        waist_off = max(waist_off, float(turned))
        if waist_off > HELD_LIMIT_RAD:
            raise ValueError(f"the waist moved {waist_off:.3f} rad; the plan needs it still")
        found = robot.get_contacts(with_entity=robot)
        pairs = zip(
            *(found[k].cpu().numpy() for k in ("link_a", "link_b", "valid_mask")), strict=True
        )
        for k, (a, b, valid) in enumerate(pairs):
            for x, y, real in zip(a, b, valid, strict=True):
                if real and (x in moving) != (y in moving):
                    touched[k].add("/".join(sorted((links[x], links[y]))))
        current = q.copy()

    def positions():
        return np.stack([b.get_pos().cpu().numpy() for b in bodies], axis=1)

    def tilts():
        q = np.stack([b.get_quat().cpu().numpy() for b in bodies], axis=1)
        return np.degrees(np.arccos(np.clip(1 - 2 * (q[..., 1] ** 2 + q[..., 2] ** 2), -1, 1)))

    own = np.arange(n)
    go(current, opened, hold=60)
    peak[:] = 0
    before = positions()
    for q in stages["approach"][1:]:
        go(q, opened)
    go(stages["grasp"][0], opened, hold=30)
    reached = robot.get_dofs_position(arm).cpu().numpy()
    asked = reach.forward(np.zeros(n), current[:, :4], tracker.mount)[0]
    hand_off = reach.forward(np.zeros(n), reached[:, :4], tracker.mount)[0] - asked
    pushed = np.linalg.norm(positions()[own, own] - before[own, own], axis=1)
    go(current, closed, hold=60)
    for q in stages["lift"]:
        go(q, closed)
    go(current, closed, hold=20)
    lifted = positions()[own, own, 2] - before[own, own, 2]
    for q in (*stages["back"], *stages["transfer"]):
        go(q, closed)
    go(current, closed, hold=30)
    tilt = tilts()[own, own]
    for q in stages["lower"]:
        go(q, closed)
    go(current, opened, hold=60)
    for q in stages["leave"]:
        go(q, opened, speed=0.3)
    go(current, opened, hold=60)
    after, end_tilt = positions(), tilts()[own, own]
    moved = np.linalg.norm(after - before, axis=2)
    moved[own, own] = 0.0
    rows = []
    for k in range(n):
        off = np.abs(after[k, k, :2] - TRAY_XY)
        rows.append(
            {
                "slot": list(paths[k].slot),
                "box": items[k][0],
                "on_tray": bool(
                    off[0] < TRAY_SIZE[0] / 2
                    and off[1] < TRAY_SIZE[1] / 2
                    and after[k, k, 2] > BOARD_Z
                    and end_tilt[k] < 10.0
                ),
                "hand_off_mm": [round(float(v) * 1000, 1) for v in hand_off[k]],
                "pushed_mm": round(float(pushed[k]) * 1000, 1),
                "lift_mm": round(float(lifted[k]) * 1000, 1),
                "tilt_carried_deg": round(float(tilt[k]), 1),
                "neighbour_moved_mm": round(float(moved[k].max()) * 1000, 1),
                "self_contact": sorted(touched[k]),
                "peak_torque_nm": [round(float(t), 1) for t in peak[k]],
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "contact"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--mount", type=float, default=reach.DEX1_MOUNT_M)
        if name == "contact":
            cmd.add_argument("--gains", choices=("profile", "driver"), default="profile")
            cmd.add_argument(
                "--grip-friction",
                type=float,
                default=0.80,
                help=f"friction of the boxes; it decides the grip above {ROBOT_FRICTION}",
            )
            cmd.add_argument("--substeps", type=int, default=5, help="5 and 10 agree, 1 does not")
            cmd.add_argument("--rotate", type=int, choices=range(5), default=0)
            cmd.add_argument("--seed", type=int, default=0)
            cmd.add_argument("--offset", type=float, default=0.0, help="box offset, +- metres")
            cmd.add_argument(
                "--miss",
                type=float,
                default=0.0,
                help="constant miss, metres, random horizontal direction",
            )
            cmd.add_argument("--miss-z", type=float, default=0.0, help="constant miss upwards")
            cmd.add_argument("--sway", type=float, default=0.0, help="sway amplitude, metres")
            cmd.add_argument("--sway-hz", type=float, default=0.5)
            cmd.add_argument("--turn", type=float, default=0.0, help="box turn, +- degrees")
    args = parser.parse_args(argv)
    if args.command == "plan":
        rows = []
        for p in plan(args.mount):
            roll = np.abs(np.concatenate([s[:, 4] for s in p.stages.values()])).max()
            rows.append(
                {
                    "slot": list(p.slot),
                    "heading_deg": round(math.degrees(p.heading), 1),
                    "wrist_roll_max": round(float(roll), 2),
                }
            )
    else:
        # the engine prints to stdout
        with contextlib.redirect_stdout(sys.stderr):
            rows = contact(args)
    print(json.dumps({"ok": True, "evidence": "simulation, not hardware evidence", "rows": rows}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
