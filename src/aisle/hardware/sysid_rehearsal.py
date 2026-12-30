"""A simulated G1 arm with known dynamics, to rehearse `sysid` on (HWP-8).

It is deliberately worse than the model the fit assumes: friction rises near
standstill, a constant torque is missing from the model, ticks and latency
jitter, states arrive late and with an age, the encoder is noisy and quantized,
and torque saturates. It has no inertial coupling between joints, no gear backlash and no
torso motion, so a passed rehearsal does not show that those are harmless.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import numpy as np

from aisle.hardware.g1_gravity import right_arm_gravity
from aisle.hardware.sysid import RecordingArmBus, excitation
from aisle.kinematics import _G1_URDF, load_urdf_chain
from aisle.nodes.g1_driver import (
    ARM_EFFORT_NM,
    ARM_KD,
    ARM_KP,
    DT_NS,
    MODE_MACHINE_REQUIRED,
    N_ARM,
    G1Driver,
    LoopbackGripperBus,
)

SUBSTEP_NS = 500_000
SUBSTEP_S = SUBSTEP_NS / 1e9
STATE_PERIOD_NS = 2_000_000  # rt/lowstate at 500 Hz
STATE_TRANSPORT_NS = 1_000_000
TICK_JITTER_NS = 1_000_000
ENCODER_NOISE_RAD = 1e-4
ENCODER_STEP_RAD = 2 * np.pi / 2**14
STRIBECK_EXTRA = 0.3  # standstill friction above the Coulomb level
STRIBECK_SPEED = 0.02  # rad/s
JITTER_S = 0.001


@dataclass(frozen=True)
class Truth:
    command_latency_s: float
    inertia: np.ndarray
    viscous: np.ndarray
    coulomb: np.ndarray
    gravity_scale: float
    offset: np.ndarray  # constant load that is not gravity
    torque_ratio: float = 1.0  # torque the drive delivers per torque asked

    @property
    def round_trip_s(self) -> float:
        return self.command_latency_s + STATE_TRANSPORT_NS / 1e9


def random_truth(seed: int) -> Truth:
    rng = np.random.default_rng(seed)
    return Truth(
        command_latency_s=float(rng.uniform(0.004, 0.03)),
        inertia=np.array([0.25, 0.2, 0.08, 0.12, 0.03, 0.04, 0.03]) * rng.uniform(0.7, 1.4, N_ARM),
        viscous=rng.uniform(0.2, 1.0, N_ARM),
        coulomb=rng.uniform(0.2, 0.8, N_ARM),
        gravity_scale=float(rng.uniform(0.85, 1.25)),
        offset=rng.uniform(-0.4, 0.4, N_ARM),
    )


class SimulatedArm:
    source = "simulated"

    def __init__(self, truth: Truth, q: np.ndarray, seed: int, now_ns) -> None:
        self.truth = truth
        self._rng = np.random.default_rng(seed)
        self._now_ns = now_ns
        self._q = np.asarray(q, dtype=float).copy()
        self._v = np.zeros(N_ARM)
        self._start_ns = self._time_ns = now_ns()
        self._queue: list[tuple] = []
        self._active: tuple | None = None
        self._motor = np.zeros(N_ARM)
        #: (when the host has it, pose, torque), oldest first
        self._states = [(self._time_ns, self._q.copy(), self._motor)]

    def write_arm(self, q_cmd, weight, tau_ff) -> None:
        delay = self.truth.command_latency_s + self._rng.uniform(-JITTER_S, JITTER_S)
        due = self._now_ns() + int(delay * 1e9)
        self._queue.append((due, np.array(q_cmd, float), np.array(tau_ff)))

    def _advance(self) -> None:
        truth = self.truth
        load = truth.gravity_scale * right_arm_gravity(self._q) + truth.offset
        while self._time_ns + SUBSTEP_NS <= self._now_ns():
            self._time_ns += SUBSTEP_NS
            while self._queue and self._queue[0][0] <= self._time_ns:
                self._active = self._queue.pop(0)
            if self._active is not None:  # before that the robot holds itself
                self._step(load, *self._active[1:])
            if (self._time_ns - self._start_ns) % STATE_PERIOD_NS == 0:
                arrival = self._time_ns + STATE_TRANSPORT_NS
                self._states.append((arrival, self._q.copy(), self._motor))

    def _step(self, load: np.ndarray, ref: np.ndarray, tau_ff: np.ndarray) -> None:
        truth = self.truth
        asked = ARM_KP * (ref - self._q) - ARM_KD * self._v + tau_ff
        self._motor = np.clip(truth.torque_ratio * asked, -ARM_EFFORT_NM, ARM_EFFORT_NM)
        push = self._motor - load - truth.viscous * self._v
        free = self._v + SUBSTEP_S / truth.inertia * push
        stribeck = 1 + STRIBECK_EXTRA * np.exp(-((self._v / STRIBECK_SPEED) ** 2))
        grip = SUBSTEP_S / truth.inertia * truth.coulomb * stribeck
        self._v = np.sign(free) * np.maximum(np.abs(free) - grip, 0.0)
        self._q = self._q + SUBSTEP_S * self._v

    def read_state(self) -> dict:
        self._advance()
        now = self._now_ns()
        while len(self._states) > 1 and self._states[1][0] <= now:
            self._states.pop(0)
        arrival, q, motor = self._states[0]
        noisy = q + self._rng.normal(0, ENCODER_NOISE_RAD, N_ARM)
        return {
            "q": (np.round(noisy / ENCODER_STEP_RAD) * ENCODER_STEP_RAD).astype(np.float32),
            "mode_machine": MODE_MACHINE_REQUIRED,
            "age_ns": now - arrival,
            "t_ns": arrival,
            "tau_est_nm": motor.tolist(),
        }

    def disconnect(self) -> None:
        pass


def arm_limits() -> tuple[np.ndarray, np.ndarray]:
    joints = load_urdf_chain(_G1_URDF, "torso_link", "right_wrist_yaw_link").joints
    return np.array([j.lower for j in joints]), np.array([j.upper for j in joints])


def record(truth: Truth, hold: np.ndarray, amplitude: float, seed: int) -> list[dict]:
    """The excitation through the real driver code onto the simulated arm."""
    clock = [0]
    rng = np.random.default_rng(seed)
    arm = RecordingArmBus(SimulatedArm(truth, hold, seed, lambda: clock[0]), lambda: clock[0])
    driver = G1Driver(arm, LoopbackGripperBus(), now_ns=lambda: clock[0])
    operator = {"operator": "rehearsal"}  # HLT-5, HLT-6: nobody is at a keyboard here
    driver.on_operator_present(json.dumps(operator))
    driver.on_operator_arm(json.dumps({**operator, "disarm_id": driver.arming.disarm_id}))
    for target in excitation(hold, amplitude, *arm_limits()):
        clock[0] += DT_NS + int(rng.integers(-TICK_JITTER_NS, TICK_JITTER_NS))
        driver.on_operator_present(json.dumps(operator))
        driver.on_joint_cmd(target)
        driver.tick()
    return arm.records
