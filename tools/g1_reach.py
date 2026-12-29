"""g1_reach: where can the 23-DOF G1's right arm grasp? (ADR-71 work order 5)

  slots    today's shelf slots and tray, per approach angle
  map      a grid of tool points, per approach angle

The 23-DOF arm is the vendored 29-DOF arm without wrist pitch and wrist yaw, so
no second robot file is needed. The last joint left, the wrist roll, turns the
hand about its own axis: it sets the direction in which the jaw closes and does
not move the tool point. Four joints (five with the waist) then have to place the
tool point and choose the approach direction.

Kinematics only: joint limits, no contact, no self-collision beyond the
shoulder-roll bound measured for the 29-DOF arm, no gravity. The gripper on the
robot is unknown, so the distance from the wrist to the grasp point is an input.
Not hardware evidence.

CON-8: JSON stdout, logs stderr, exit 0 iff ok."""

from __future__ import annotations

import argparse
import json
import math
import sys
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from aisle.kinematics import UrdfChain, g1_right_chain  # noqa: E402

#: vendored URDF: wrist roll to wrist pitch 0.038, wrist pitch to wrist yaw 0.051
WRIST_ROLL_TO_YAW_M = 0.089
#: Dex1 on the 29-DOF arm: last wrist joint to grasp point. Assumed, not known, here
DEX1_MOUNT_M = 0.1393
POS_TOL_M = 0.005
ANGLE_TOL_DEG = 3.0
#: profile g1_right ik_shoulder_roll_max_rad: the shoulder meets the torso above it
SHOULDER_ROLL_MAX = -0.05
WAIST_LIMIT = 2.618
WAIST_AXIS_X = -0.0039635
WAIST_STEP = math.radians(5.0)
#: closer than this to straight ahead counts as square; past it a turn of the waist helps
SQUARE_DEG = 5.0
VERTICAL_DEG = 87.0
STARTS = 24
ITERATIONS = 40


@cache
def arm(mount_m: float) -> UrdfChain:
    """World frame, tool axis = +x of the tip frame."""
    full = g1_right_chain()
    tip = np.eye(4)
    tip[0, 3] = mount_m
    return UrdfChain(full.joints[:5], base_transform=full.base_transform, tip_transform=tip)


def bounds() -> tuple[np.ndarray, np.ndarray]:
    chain = arm(DEX1_MOUNT_M)
    low, high = np.array(chain.q_min[:4]), np.array(chain.q_max[:4])
    high[1] = min(high[1], SHOULDER_ROLL_MAX)
    return low, high


def forward(waist: np.ndarray, q4: np.ndarray, mount_m: float) -> tuple[np.ndarray, np.ndarray]:
    """Tool point and tool axis in the world, for a batch."""
    q = np.concatenate([q4, np.zeros((len(q4), 1))], axis=1)
    pos, rotation = arm(mount_m).forward_batch(q)
    c, s = np.cos(waist), np.sin(waist)

    def turn(v: np.ndarray) -> np.ndarray:
        return np.stack([c * v[:, 0] - s * v[:, 1], s * v[:, 0] + c * v[:, 1], v[:, 2]], axis=1)

    pivot = np.array([WAIST_AXIS_X, 0.0, 0.0])
    return turn(pos - pivot) + pivot, turn(rotation[:, :, 0])


@dataclass(frozen=True)
class Solution:
    ok: np.ndarray  # (N,)
    q: np.ndarray  # (N, 5): waist, then the four arm joints that matter
    heading_deg: np.ndarray  # (N,) heading of the tool axis that came out


def solve(
    points: np.ndarray,
    down_deg: np.ndarray,
    heading_deg: np.ndarray,
    mount_m: float,
    *,
    waist: bool,
    seed: int,
    waist_max: float = WAIST_LIMIT,
) -> Solution:
    """Tool point and approach angle below the horizontal for every target. Four
    arm joints meet these four conditions in a few separate ways, so the heading
    comes out of the solution and is not chosen. The waist is tried on a grid that
    contains zero; the least turn with a square enough heading wins."""
    count = int(waist_max // WAIST_STEP) if waist else 0
    turns = WAIST_STEP * np.arange(-count, count + 1)
    n, m = len(points), len(turns)
    low, high = bounds()
    # the same starts for every target, so an answer does not depend on the batch
    starts = np.random.default_rng(seed).uniform(low, high, (STARTS, 4))
    q = np.tile(starts, (n * m, 1))
    w = np.tile(np.repeat(turns, STARTS), n)
    target = np.repeat(points, m * STARTS, axis=0)
    down = np.repeat(np.radians(down_deg), m * STARTS)
    head = np.repeat(np.radians(heading_deg), m * STARTS)

    def error(q: np.ndarray, rows: np.ndarray) -> np.ndarray:
        pos, axis = forward(w[rows], q, mount_m)
        return np.column_stack([(pos - target[rows]) * 5.0, axis[:, 2] + np.sin(down[rows])])

    eps = 1e-6
    active = np.arange(len(q))
    for _ in range(ITERATIONS):
        now = q[active]
        err = error(now, active)
        open_ = np.abs(err).max(axis=1) > 1e-4
        active, now, err = active[open_], now[open_], err[open_]
        if not len(active):
            break
        jac = np.empty((len(now), 4, 4))
        for j in range(4):
            moved = now.copy()
            moved[:, j] += eps
            jac[:, :, j] = (error(moved, active) - err) / eps
        jt = jac.transpose(0, 2, 1)
        step = np.linalg.solve(jt @ jac + 1e-5 * np.eye(4), jt @ err[:, :, None])[:, :, 0]
        size = np.abs(step).max(axis=1, keepdims=True)
        q[active] = np.clip(now - step * np.minimum(1.0, 0.4 / np.maximum(size, 1e-9)), low, high)

    pos, axis = forward(w, q, mount_m)
    got_down = np.arcsin(np.clip(-axis[:, 2], -1, 1))
    got_head = np.arctan2(axis[:, 1], axis[:, 0])
    good = (np.linalg.norm(pos - target, axis=1) < POS_TOL_M) & (
        np.abs(got_down - down) < math.radians(ANGLE_TOL_DEG)
    )
    off = np.abs((got_head - head + math.pi) % (2 * math.pi) - math.pi)
    # straight down has no heading: the wrist roll turns the jaw freely there
    off = np.where(down > math.radians(VERTICAL_DEG), 0.0, off)
    score = np.maximum(off, math.radians(SQUARE_DEG)) + 1e-2 * np.abs(w)
    score = np.where(good, score, np.inf).reshape(n, m * STARTS)
    best = np.argmin(score, axis=1)
    pick = np.arange(n) * m * STARTS + best
    return Solution(
        np.isfinite(score[np.arange(n), best]),
        np.column_stack([w[pick], q[pick]]),
        np.degrees(got_head[pick]),
    )


def heading_error(solution: Solution, wanted: np.ndarray, down: np.ndarray) -> np.ndarray:
    off = np.abs((solution.heading_deg - wanted + 180.0) % 360.0 - 180.0)
    return np.where(down > VERTICAL_DEG, 0.0, off)


def profile() -> dict:
    path = REPO_ROOT / "src/aisle/scenes/physics.toml"
    return tomllib.loads(path.read_text())["embodiment"]["g1_right"]


def meds() -> dict:
    return tomllib.loads((REPO_ROOT / "src/aisle/scenes/meds.toml").read_text())


def report(points, names, angles, mount_m, waist, seed, waist_max, heading_tol) -> list[dict]:
    grid_p = np.repeat(points, len(angles), axis=0)
    grid_a = np.tile(np.asarray(angles, dtype=float), len(points))
    wanted = np.zeros(len(grid_p))
    got = solve(grid_p, grid_a, wanted, mount_m, waist=waist, seed=seed, waist_max=waist_max)
    off = heading_error(got, wanted, grid_a)
    rows = []
    for i, name in enumerate(names):
        cells = range(i * len(angles), (i + 1) * len(angles))
        rows.append(
            {
                "name": name,
                "point": [round(float(v), 4) for v in points[i]],
                "reached": [float(grid_a[c]) for c in cells if got.ok[c]],
                "reached_and_square": [
                    float(grid_a[c]) for c in cells if got.ok[c] and off[c] <= heading_tol
                ],
                "waist_deg": {
                    str(int(grid_a[c])): round(math.degrees(got.q[c, 0]))
                    for c in cells
                    if got.ok[c]
                },
                "heading_off_deg": {
                    str(int(grid_a[c])): round(float(off[c]), 1) for c in cells if got.ok[c]
                },
            }
        )
    return rows


def slots(args) -> dict:
    p = profile()
    board = p["shelf_pos"][2] + p["shelf_level_heights"][0]
    names, points = [], []
    for x, y in p["placement_slots_xy"]:
        for med, body in meds().items():
            if isinstance(body, dict) and "size" in body:
                names.append(f"{med} at ({x}, {y})")
                points.append([x, y, board + body["size"][2] / 2])
    tray = p["tray_pos"]
    names.append("tray")
    points.append([tray[0], tray[1], tray[2] + 0.13])
    rows = report(
        np.array(points), names, args.angles, args.mount, args.waist, args.seed,
        args.waist_max, args.heading_tol,
    )  # fmt: skip
    return {"rows": rows}


def grid(args) -> dict:
    axes = [np.round(np.arange(a, b + 1e-9, s), 4) for a, b, s in (args.x, args.y, args.z)]
    points = np.array([[x, y, z] for x in axes[0] for y in axes[1] for z in axes[2]])
    rows = report(
        points, [""] * len(points), args.angles, args.mount, args.waist, args.seed,
        args.waist_max, args.heading_tol,
    )  # fmt: skip
    return {
        "rows": [{"point": r["point"], "square": r["reached_and_square"]} for r in rows],
        "count": {
            str(int(a)): sum(a in r["reached_and_square"] for r in rows) for a in args.angles
        },
        "points": len(rows),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("slots", "map"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--mount", type=float, default=DEX1_MOUNT_M)
        cmd.add_argument("--waist", action="store_true", help="the waist may turn too")
        cmd.add_argument("--waist-max", type=float, default=WAIST_LIMIT)
        cmd.add_argument("--heading-tol", type=float, default=10.0)
        cmd.add_argument("--seed", type=int, default=0)
        cmd.add_argument(
            "--angles", type=float, nargs="+", default=[0, 15, 30, 45, 60, 75, 90],
            help="approach angle below the horizontal, degrees; 90 is straight down",
        )  # fmt: skip
        if name == "map":
            for axis, span in (
                ("x", (0.16, 0.44, 0.04)), ("y", (-0.44, 0.04, 0.04)), ("z", (0.85, 1.05, 0.05)),
            ):  # fmt: skip
                cmd.add_argument(f"--{axis}", type=float, nargs=3, default=span)
    args = parser.parse_args(argv)
    body = slots(args) if args.command == "slots" else grid(args)
    print(
        json.dumps(
            {
                "ok": True,
                "evidence": "kinematics only, not hardware evidence",
                "mount_m": args.mount,
                "waist": args.waist,
                "heading_tol_deg": args.heading_tol,
                **body,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
