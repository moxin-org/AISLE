"""A simulated G1 arm with known dynamics, to rehearse `sysid` on (HWP-8).

It is deliberately worse than the model the fit assumes: friction rises near
standstill, latency jitters, the encoder is noisy and quantized, and torque
saturates. It has no inertial coupling between joints, no gear backlash and no
torso motion, so a passed rehearsal does not show that those are harmless.
"""

from __future__ import annotations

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

SUBSTEP_S = 0.0005
ENCODER_NOISE_RAD = 1e-4
ENCODER_STEP_RAD = 2 * np.pi / 2**14
STRIBECK_EXTRA = 0.3  # standstill friction above the Coulomb level
STRIBECK_SPEED = 0.02  # rad/s
JITTER_S = 0.001


@dataclass(frozen=True)
class Truth:
    latency_s: float
    inertia: np.ndarray
    viscous: np.ndarray
    coulomb: np.ndarray
    gravity_scale: float
    torque_ratio: float = 1.0  # torque the drive delivers per torque asked


def random_truth(seed: int) -> Truth:
    rng = np.random.default_rng(seed)
    return Truth(
        latency_s=float(rng.uniform(0.004, 0.03)),
        inertia=np.array([0.25, 0.2, 0.08, 0.12, 0.03, 0.04, 0.03]) * rng.uniform(0.7, 1.4, N_ARM),
        viscous=rng.uniform(0.2, 1.0, N_ARM),
        coulomb=rng.uniform(0.2, 0.8, N_ARM),
        gravity_scale=float(rng.uniform(0.85, 1.25)),
    )


class SimulatedArm:
    def __init__(self, truth: Truth, q: np.ndarray, seed: int, now_ns) -> None:
        self.truth = truth
        self._rng = np.random.default_rng(seed)
        self._now_ns = now_ns
        self._q = np.asarray(q, dtype=float).copy()
        self._v = np.zeros(N_ARM)
        self._time = now_ns() / 1e9
        self._queue: list[tuple] = []
        self._active: tuple | None = None
        self._motor = np.zeros(N_ARM)

    def write_arm(self, q_cmd, weight, tau_ff) -> None:
        delay = self.truth.latency_s + self._rng.uniform(-JITTER_S, JITTER_S)
        self._queue.append((self._now_ns() / 1e9 + delay, np.array(q_cmd, float), np.array(tau_ff)))

    def _advance(self) -> None:
        truth = self.truth
        gravity = truth.gravity_scale * right_arm_gravity(self._q)
        for _ in range(round((self._now_ns() / 1e9 - self._time) / SUBSTEP_S)):
            self._time += SUBSTEP_S
            while self._queue and self._queue[0][0] <= self._time:
                self._active = self._queue.pop(0)
            if self._active is None:  # the robot's own controller holds it
                continue
            _, ref, tau_ff = self._active
            asked = ARM_KP * (ref - self._q) - ARM_KD * self._v + tau_ff
            motor = np.clip(truth.torque_ratio * asked, -ARM_EFFORT_NM, ARM_EFFORT_NM)
            self._motor = motor
            free = self._v + SUBSTEP_S / truth.inertia * (motor - gravity - truth.viscous * self._v)
            stribeck = 1 + STRIBECK_EXTRA * np.exp(-((self._v / STRIBECK_SPEED) ** 2))
            grip = SUBSTEP_S / truth.inertia * truth.coulomb * stribeck
            self._v = np.sign(free) * np.maximum(np.abs(free) - grip, 0.0)
            self._q = self._q + SUBSTEP_S * self._v

    def read_state(self) -> dict:
        self._advance()
        noisy = self._q + self._rng.normal(0, ENCODER_NOISE_RAD, N_ARM)
        q = np.round(noisy / ENCODER_STEP_RAD) * ENCODER_STEP_RAD
        return {
            "q": q.astype(np.float32),
            "mode_machine": MODE_MACHINE_REQUIRED,
            "tau_est_nm": self._motor.tolist(),
        }

    def disconnect(self) -> None:
        pass


def arm_limits() -> tuple[np.ndarray, np.ndarray]:
    joints = load_urdf_chain(_G1_URDF, "torso_link", "right_wrist_yaw_link").joints
    return np.array([j.lower for j in joints]), np.array([j.upper for j in joints])


def record(truth: Truth, hold: np.ndarray, amplitude: float, seed: int) -> list[dict]:
    """The excitation through the real driver code onto the simulated arm."""
    clock = [0]
    arm = RecordingArmBus(SimulatedArm(truth, hold, seed, lambda: clock[0]), lambda: clock[0])
    driver = G1Driver(arm, LoopbackGripperBus(), now_ns=lambda: clock[0])
    for target in excitation(hold, amplitude, *arm_limits()):
        clock[0] += DT_NS
        driver.on_joint_cmd(target)
        driver.tick()
    return arm.records
