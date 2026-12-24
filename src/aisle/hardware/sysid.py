"""System identification of the G1 right arm (ADR-g1-driver amendment on
system identification; HWP-8 rehearsal, never hardware evidence).

One joint moves at a time around a hold pose while the others hold. Per
joint, the fit explains the recorded motion with

    I*a + b*v + c*sign(v) + o = kp*(ref(t-d) - q) - kd*v + tau_ff(t-d) - g(q)

and returns the round-trip latency d, effective inertia I, viscous friction b,
Coulomb friction c and static offset o. g is the URDF gravity, so o is the
torque the model misses in this pose. One pose cannot say whether that is a
wrong mass, a payload, a leaning torso or a biased drive.

kp and kd are taken as commanded. A drive that applies 80 % of them scales
the parameters by 1/0.8 and leaves the residual small, so `fit` also compares
the motor's own torque estimate with the commanded torque (`torque_ratio`).

Every signal passes through one smoothing kernel, whose own derivatives give
speed and acceleration. The equation is linear, so it still holds for the
smoothed signals and the smoothing adds no bias. Pure (CON-5).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from aisle.embodiment import G1_RIGHT_ARM_JOINTS
from aisle.hardware.g1_gravity import right_arm_gravity

N_JOINTS = len(G1_RIGHT_ARM_JOINTS)
TICK_S = 0.01
GRID_S = 0.001  # the fit's time grid; latency is resolved to this
KERNEL_HALF_S = 0.05
MAX_LATENCY_S = 0.06
MIN_SPEED = 0.02  # rad/s; slower than this, friction has no known sign
#: above this the fit turns wrong while its repeats still agree: at 1e-3 rad
#: the rehearsal was off by 24 % in inertia and 14 ms in latency
MAX_NOISE_RAD = 3e-4
MIN_SAMPLES = 1000  # one second of motion on the grid
#: what `fit` refuses rather than returns
#: in rehearsal an 80 % drive read at most 0.81. A full-torque one read 0.92 to
#: 1.02, except one wrist joint in 56 at 0.845: a good log can be refused
MAX_TORQUE_RATIO_ERROR = 0.15
MAX_RESIDUAL = 0.15  # of the rms torque that moves the joint
MAX_LATENCY_SPREAD_S = 0.005
MAX_SPREAD = 0.1  # of inertia and Coulomb friction, between repeats
MAX_GAP_S = 5 * TICK_S
REPEATS = 2
SETTLE_S = 1.0
STEP_HOLD_S = 0.6
RAMP_SPEEDS = (0.1, 0.3)  # rad/s; two speeds separate b from c


def _joint_profile(amplitude: float) -> np.ndarray:
    """Offsets from the hold pose, one per tick: steps for latency and
    inertia, then slow ramps both ways for friction and gravity."""
    hold = round(STEP_HOLD_S / TICK_S)
    parts = [np.full(hold, level * amplitude) for level in (1.0, -1.0, 1.0, 0.0)]
    for speed in RAMP_SPEEDS:
        leg = max(round(amplitude / speed / TICK_S), 1)
        parts.append(np.interp(np.arange(4 * leg), np.array([0, 1, 3, 4]) * leg, [0, 1, -1, 0]))
        parts[-1] = parts[-1] * amplitude
    parts.append(np.zeros(hold))
    return np.concatenate(parts)


def excitation(hold: np.ndarray, amplitude: float, lower: np.ndarray, upper: np.ndarray):
    """Arm targets, shape (ticks, joints). Refuses a pose whose swing would
    leave the joint limits. Collisions are not checked: the hold pose needs
    `amplitude` of free space around every joint."""
    hold = np.asarray(hold, dtype=float)
    outside = (hold - amplitude < lower) | (hold + amplitude > upper)
    if amplitude <= 0 or outside.any():
        raise ValueError(
            f"amplitude {amplitude} rad around {hold.tolist()} is not positive or leaves the "
            f"limits of joints {np.flatnonzero(outside).tolist()}"
        )
    profile = np.tile(_joint_profile(amplitude), REPEATS)
    targets = [np.tile(hold, (round(SETTLE_S / TICK_S), 1))]
    for joint in range(len(hold)):
        block = np.tile(hold, (len(profile), 1))
        block[:, joint] += profile
        targets.append(block)
    return np.concatenate(targets)


class LogFile:
    """A bus log on disk, one JSON line per row, each written at once so that
    a killed driver leaves its log. A failed write ends the log and nothing
    else: the driver has an arm to release. `fit` refuses what is left. The
    control loop waits for each write, so the path must be on a local disk."""

    def __init__(self, path: Path, header: dict) -> None:
        self._file = open(path, "x", buffering=1)
        self.append(header)

    def append(self, row: dict) -> None:
        if self._file is None:
            return
        try:
            self._file.write(json.dumps(row) + "\n")
        except OSError as error:
            self._file = None
            print(f"bus log stopped: {error}", file=sys.stderr)


class RecordingArmBus:
    """Any arm bus, with what was measured and what was really sent (after
    the driver's own limits) kept per write that has any authority: a released
    arm's log does not grow. `t_ns` is when the state was new, as the bus
    says: worked out here from its age, a state read twice would get two times."""

    def __init__(self, arm, now_ns, records: list | LogFile | None = None) -> None:
        self._arm = arm
        self._now_ns = now_ns
        self._state: dict | None = None
        self.records = [] if records is None else records

    def read_state(self) -> dict:
        state = self._arm.read_state()
        self._state = state
        return state

    def write_arm(self, q_cmd, weight, tau_ff) -> None:
        self._arm.write_arm(q_cmd, weight, tau_ff)
        if weight <= 0.0:
            return
        self.records.append(
            {
                "t_ns": int(self._state["t_ns"]),
                "sent_ns": int(self._now_ns()),
                "weight": float(weight),
                "q": [float(v) for v in self._state["q"]],
                "ref": [float(v) for v in q_cmd],
                "tau_ff": [float(v) for v in tau_ff],
                "tau_est": [float(v) for v in self._state.get("tau_est_nm", [])],
            }
        )

    def __getattr__(self, name):
        return getattr(self._arm, name)


def _smooth(signal: np.ndarray, derivative: int = 0) -> np.ndarray:
    """`signal` (on the grid) through the kernel's n-th derivative; the ends
    that lack a full window are cut off."""
    half = round(KERNEL_HALF_S / GRID_S)
    x = np.arange(-half, half + 1) / half
    base = np.polynomial.Polynomial([1, 0, -1]) ** 4
    area = base(x).sum() * GRID_S
    kernel = base.deriv(derivative)(x) if derivative else base(x)
    return np.convolve(signal, kernel / (KERNEL_HALF_S**derivative * area) * GRID_S, "valid")


def _held(times: np.ndarray, values: np.ndarray, when: np.ndarray) -> np.ndarray:
    """A command stays in force until the next one."""
    return values[np.clip(np.searchsorted(times, when, side="right") - 1, 0, None)]


def _noise(q: np.ndarray) -> float:
    """Encoder noise of a joint that holds still. Second differences ignore
    slow motion; the median ignores the few samples where it does move. Slow
    vibration passes too: that is left to the residual and the repeats."""
    return float(np.median(np.abs(np.diff(q, 2))) / 0.6745 / np.sqrt(6))


def _load(records: list[dict]) -> dict:
    """The part of the log at full weight as arrays, or a refusal. The weight
    may rise and fall once: taking the arm and releasing it."""
    full = [i for i, r in enumerate(records) if r["weight"] >= 1.0]
    if not full:
        raise ValueError("the log never reaches full arm_sdk weight")
    records = records[full[0] : full[-1] + 1]
    if len(records) != len(full):
        raise ValueError("the arm_sdk weight dropped during the log: the driver let go")
    log = {}
    for name in ("q", "ref", "tau_ff", "tau_est"):
        rows = [r[name] for r in records]
        if {len(row) for row in rows} != {N_JOINTS}:
            raise ValueError(f"every record needs {N_JOINTS} values of {name}")
        log[name] = np.array(rows, dtype=float)
        if not np.isfinite(log[name]).all():
            raise ValueError(f"{name} has a value that is not a finite number")
    origin = records[0]["t_ns"]
    log["sent"] = np.array([r["sent_ns"] - origin for r in records]) / 1e9
    stamps = np.array([r["t_ns"] - origin for r in records]) / 1e9
    if (np.diff(log["sent"]) <= 0).any() or (np.diff(stamps) < 0).any():
        raise ValueError("time runs backwards in the log; is it one run?")
    fresh = np.concatenate([[True], np.diff(stamps) > 0])  # a repeated state is no new sample
    log["t"] = stamps[fresh]
    log["q"], log["tau_est"] = log["q"][fresh], log["tau_est"][fresh]
    if max(np.diff(log["t"]).max(initial=0), np.diff(log["sent"]).max(initial=0)) > MAX_GAP_S:
        raise ValueError(f"the log has a gap longer than {MAX_GAP_S} s; record again")
    return log


def _moving_span(log: dict, joint: int) -> tuple[float, float]:
    """When this joint's reference left the hold pose and when it was back for
    good. Refuses a motion that is not the whole excitation."""
    offset = np.abs(log["ref"][:, joint] - log["ref"][0, joint])
    moved = np.flatnonzero(offset > 1e-4)
    if not len(moved):
        raise ValueError(f"joint {joint} was never commanded to move: the log is incomplete")
    start, stop = log["sent"][moved[0]], log["sent"][moved[-1]]
    profile = np.tile(_joint_profile(offset.max()), REPEATS)
    expected = np.ptp(np.flatnonzero(np.abs(profile) > 1e-4)) * TICK_S
    if abs(stop - start - expected) > 0.02 * expected + 0.1:
        raise ValueError(
            f"joint {joint} moved for {stop - start:.1f} s where the excitation takes "
            f"{expected:.1f} s: the log is incomplete"
        )
    return start, stop


def _fit_window(log: dict, joint: int, start: float, stop: float, kp: float, kd: float) -> dict:
    pad = round(MAX_LATENCY_S / GRID_S)
    steps = np.arange(-pad, int((stop - start) / GRID_S))
    early = start + steps * GRID_S
    grid = early[pad:]
    q = np.interp(grid, log["t"], log["q"][:, joint])
    gravity = np.interp(grid, log["t"], log["gravity"][:, joint])
    asked = kp * log["ref"][:, joint] + log["tau_ff"][:, joint]
    command = _smooth(_held(log["sent"], asked, early))
    speed = _smooth(q, 1)
    # friction has one known sign only where the whole window moves one way
    sign = np.where(np.abs(speed) > MIN_SPEED, np.sign(speed), 0.0)
    half = round(KERNEL_HALF_S / GRID_S)
    totals = np.convolve(np.pad(sign, half), np.ones(2 * half + 1), "valid")
    moving = np.abs(totals) > 2 * half + 0.5
    if moving.sum() < MIN_SAMPLES:
        raise ValueError(
            f"joint {joint}: only {int(moving.sum())} ms of steady motion; it did not follow"
        )
    known = -kp * _smooth(q) - kd * speed - _smooth(gravity)
    design = np.stack([_smooth(q, 2), speed, sign, np.ones_like(speed)], axis=1)[moving]
    best = None
    for delay in range(pad + 1):
        torque = (command[pad - delay : pad - delay + len(known)] + known)[moving]
        solution = np.linalg.lstsq(design, torque, rcond=None)[0]
        rms = float(np.sqrt(np.mean((design @ solution - torque) ** 2)))
        if best is None or rms < best[0]:
            best = (rms, delay, solution, float(np.std(torque)))
    rms, delay, solution, scale = best
    return {
        "latency_s": round(delay * GRID_S, 6),
        "inertia_kg_m2": float(solution[0]),
        "viscous_nm_s": float(solution[1]),
        "coulomb_nm": float(solution[2]),
        "static_offset_nm": float(solution[3]),
        "residual": rms / scale,
        "torque_ratio": _torque_ratio(log, joint, start, stop, delay * GRID_S, kp, kd),
    }


def _torque_ratio(log, joint, start, stop, delay, kp, kd) -> float:
    """Torque the motor reports per torque it was asked for, compared at the
    instants of the samples: between two of them the torque jumps."""
    inside = (log["t"] > start) & (log["t"] < stop)
    t, q = log["t"], log["q"][:, joint]
    held = _held(log["sent"], kp * log["ref"][:, joint] + log["tau_ff"][:, joint], t - delay)
    asked = (held - kp * q - kd * np.gradient(q, t))[inside]
    return float(log["tau_est"][inside, joint] @ asked / (asked @ asked))


def estimate(records: list[dict], kp: float, kd: float) -> list[dict]:
    """One entry per joint: the mean over the repeats, and `spread`, the
    largest distance of a repeat from it. Refuses a broken log, but does not
    judge the numbers; `fit` does."""
    log = _load(records)
    spans = [_moving_span(log, joint) for joint in range(N_JOINTS)]
    for joint, (start, stop) in enumerate(spans):
        still = (log["t"] < start) | (log["t"] > stop + STEP_HOLD_S)
        noise = _noise(log["q"][still, joint])
        if noise > MAX_NOISE_RAD:
            raise ValueError(
                f"joint {joint}: encoder noise {noise:.1e} rad is above {MAX_NOISE_RAD:.0e}; "
                "the fit would be wrong without showing it"
            )
    log["gravity"] = np.array([right_arm_gravity(q) for q in log["q"]])
    results = []
    for joint, span in enumerate(spans):
        edges = np.linspace(*span, REPEATS + 1)
        runs = [
            _fit_window(log, joint, a, b, kp, kd)
            for a, b in zip(edges[:-1], edges[1:], strict=True)
        ]
        mean = {name: float(np.mean([run[name] for run in runs])) for name in runs[0]}
        spread = {name: max(abs(run[name] - mean[name]) for run in runs) for name in mean}
        results.append({**mean, "spread": spread})
    return results


def problems(found: dict) -> list[str]:
    """Why one joint's estimate must not be used."""
    spread = found["spread"]
    checks = {
        "latency is at the edge of the search": not (
            GRID_S <= found["latency_s"] <= MAX_LATENCY_S - GRID_S
        ),
        "inertia or friction is not positive": min(
            found["inertia_kg_m2"], found["viscous_nm_s"], found["coulomb_nm"]
        )
        <= 0,
        "the drive did not deliver the commanded torque": abs(found["torque_ratio"] - 1)
        > MAX_TORQUE_RATIO_ERROR,
        "the model does not explain the motion": found["residual"] > MAX_RESIDUAL,
        "the repeats disagree": spread["latency_s"] > MAX_LATENCY_SPREAD_S
        or any(
            spread[name] > MAX_SPREAD * abs(found[name]) for name in ("inertia_kg_m2", "coulomb_nm")
        ),
    }
    return [reason for reason, failed in checks.items() if failed]


def fit(records: list[dict], kp: float, kd: float) -> list[dict]:
    """`estimate`, or a ValueError naming every joint it cannot vouch for."""
    joints = estimate(records, kp, kd)
    bad = [f"joint {i}: {'; '.join(why)}" for i, j in enumerate(joints) if (why := problems(j))]
    if bad:
        raise ValueError(" | ".join(bad))
    return joints
