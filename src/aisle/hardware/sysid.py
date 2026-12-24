"""System identification of the G1 right arm (ADR-g1-driver amendment on
system identification; HWP-8 rehearsal, never hardware evidence).

One joint moves at a time around a hold pose while the others hold. Per
joint, the fit explains the recorded motion with

    I*a + b*v + c*sign(v) + s*g(q) = kp*(ref(t-d) - q) - kd*v + tau_ff(t-d)

and returns the loop latency d, effective inertia I, viscous friction b,
Coulomb friction c and gravity scale s. kp and kd are taken as commanded. A drive that applies
80 % of them scales I, b, c and s by 1/0.8 and leaves the residual small, so the
fit cannot see it; `torque_ratio`, from the motor's own torque estimate, can.

Every signal passes through one smoothing kernel, whose own derivatives give
speed and acceleration. The equation is linear, so it still holds for the
smoothed signals and the smoothing adds no bias. Pure (CON-5).
"""

from __future__ import annotations

import numpy as np

from aisle.hardware.g1_gravity import right_arm_gravity

TICK_S = 0.01
GRID_S = 0.001  # the fit's time grid; latency is resolved to this
KERNEL_HALF_S = 0.05
MAX_LATENCY_S = 0.06
MIN_SPEED = 0.02  # rad/s; slower than this, friction has no known sign
MIN_GRAVITY_NM = 0.5  # below this the pose says nothing about the masses
#: above this the fit turns wrong while its repeats still agree: at 1e-3 rad
#: the rehearsal was off by 24 % in inertia and 14 ms in latency
MAX_NOISE_RAD = 3e-4
MIN_SAMPLES = 1000  # one second of motion on the grid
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


class RecordingArmBus:
    """Any arm bus, with what was measured and what was really sent (after
    the driver's own limits) kept per write."""

    def __init__(self, arm, now_ns) -> None:
        self._arm = arm
        self._now_ns = now_ns
        self._state: tuple | None = None
        self.records: list[dict] = []

    def read_state(self) -> dict:
        state = self._arm.read_state()
        self._state = (self._now_ns(), state["q"], state.get("tau_est_nm"))
        return state

    def write_arm(self, q_cmd, weight, tau_ff) -> None:
        self._arm.write_arm(q_cmd, weight, tau_ff)
        t_ns, q, tau_est = self._state
        self.records.append(
            {
                "t_ns": int(t_ns),
                "sent_ns": int(self._now_ns()),
                "q": [float(v) for v in q],
                "ref": [float(v) for v in q_cmd],
                "tau_ff": [float(v) for v in tau_ff],
                "weight": float(weight),
                "tau_est": None if tau_est is None else [float(v) for v in tau_est],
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


def _held(times: np.ndarray, values: np.ndarray, grid: np.ndarray) -> np.ndarray:
    """A command stays in force until the next one."""
    return values[np.clip(np.searchsorted(times, grid, side="right") - 1, 0, None)]


def _noise(q: np.ndarray) -> float:
    """Encoder noise of a joint that holds still. Second differences ignore
    slow motion; the median ignores the few samples where it does move."""
    return float(np.median(np.abs(np.diff(q, 2))) / 0.6745 / np.sqrt(6))


def _fit_window(log: dict, joint: int, start: float, stop: float, kp: float, kd: float) -> dict:
    grid = np.arange(start, stop, GRID_S)
    pad = round(MAX_LATENCY_S / GRID_S)
    early = np.arange(start - pad * GRID_S, stop, GRID_S)[: len(grid) + pad]
    q = np.interp(grid, log["t"], log["q"][:, joint])
    gravity = np.interp(grid, log["t"], log["gravity"][:, joint])
    command = _smooth(
        _held(log["sent"], kp * log["ref"][:, joint] + log["tau_ff"][:, joint], early)
    )
    speed = _smooth(q, 1)
    # friction has one known sign only where the whole window moves one way
    raw_sign = np.where(np.abs(speed) > MIN_SPEED, np.sign(speed), 0.0)
    half = round(KERNEL_HALF_S / GRID_S)
    padded = np.pad(raw_sign, half)
    totals = np.convolve(padded, np.ones(2 * half + 1), "valid")
    moving = np.abs(totals) > 2 * half + 0.5
    if moving.sum() < MIN_SAMPLES:
        raise ValueError(
            f"joint {joint}: only {int(moving.sum())} ms of steady motion; it did not follow"
        )
    gravity = _smooth(gravity)
    knows_gravity = float(np.abs(gravity[moving]).mean()) >= MIN_GRAVITY_NM
    columns = [_smooth(q, 2), speed, raw_sign]
    known = -kp * _smooth(q) - kd * speed
    if knows_gravity:
        columns.append(gravity)
    else:
        known = known - gravity
    design = np.stack(columns, axis=1)[moving]
    best = None
    for delay in range(pad + 1):
        torque = (command[pad - delay : pad - delay + len(known)] + known)[moving]
        solution = np.linalg.lstsq(design, torque, rcond=None)[0]
        rms = float(np.sqrt(np.mean((design @ solution - torque) ** 2)))
        if best is None or rms < best[0]:
            best = (rms, delay, solution)
    rms, delay, solution = best
    ratio = None
    if log["tau_est"] is not None:
        applied = _smooth(np.interp(grid, log["t"], log["tau_est"][:, joint]))[moving]
        asked = command[pad - delay : pad - delay + len(known)] - kp * _smooth(q) - kd * speed
        ratio = float(applied @ asked[moving] / (asked[moving] @ asked[moving]))
    return {
        "latency_s": delay * GRID_S,
        "inertia_kg_m2": float(solution[0]),
        "viscous_nm_s": float(solution[1]),
        "coulomb_nm": float(solution[2]),
        "gravity_scale": float(solution[3]) if knows_gravity else None,
        "residual_nm": rms,
        "torque_ratio": ratio,
    }


def fit(records: list[dict], kp: float, kd: float) -> list[dict]:
    """One entry per joint: the mean over the repeats, and `spread`, the
    largest distance of a repeat from it. A None gravity scale means the hold
    pose puts too little weight on that joint to tell. A `torque_ratio` away
    by more than 0.1 from 1 means the drive did not apply the commanded torque:
    every other parameter is then too large by about its inverse."""
    records = [r for r in records if r["weight"] >= 1.0]
    if len(records) < 2:
        raise ValueError("the log never reaches full arm_sdk weight")
    log = {name: np.array([r[name] for r in records], float) for name in ("q", "ref", "tau_ff")}
    log["t"] = np.array([r["t_ns"] for r in records]) / 1e9
    log["sent"] = np.array([r["sent_ns"] for r in records]) / 1e9
    log["t"], log["sent"] = log["t"] - log["t"][0], log["sent"] - log["t"][0]
    if np.diff(log["t"]).max() > 5 * TICK_S:
        raise ValueError("the log has a gap longer than five ticks; record again")
    if any(r["tau_est"] is None for r in records):
        log["tau_est"] = None
    else:
        log["tau_est"] = np.array([r["tau_est"] for r in records], float)
    moves = np.abs(log["ref"] - log["ref"][-1]) > 1e-4
    for joint in range(moves.shape[1]):
        noise = _noise(log["q"][~moves[:, joint], joint])
        if noise > MAX_NOISE_RAD:
            raise ValueError(
                f"joint {joint}: encoder noise {noise:.1e} rad is above {MAX_NOISE_RAD:.0e}; "
                "the fit would be wrong without showing it"
            )
    log["gravity"] = np.array([right_arm_gravity(q) for q in log["q"]])
    results = []
    for joint in range(log["q"].shape[1]):
        moved = np.flatnonzero(moves[:, joint])
        if not len(moved):
            raise ValueError(f"joint {joint} was never commanded to move")
        edges = np.linspace(log["t"][moved[0]], log["t"][moved[-1]], REPEATS + 1)
        runs = [
            _fit_window(log, joint, a, b, kp, kd)
            for a, b in zip(edges[:-1], edges[1:], strict=True)
        ]
        mean, spread = {}, {}
        for name in runs[0]:
            values = [run[name] for run in runs]
            known = None not in values
            mean[name] = float(np.mean(values)) if known else None
            spread[name] = float(np.max(np.abs(np.array(values) - mean[name]))) if known else None
        results.append({**mean, "spread": spread})
    return results
