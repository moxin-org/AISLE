"""The G1 driver's loopback arm and gripper (HWP-8): no robot, no SDK, seeded
(CON-5). What runs on them is `hardware_dry_run`."""

from __future__ import annotations

import random
import time

import numpy as np

from aisle.embodiment import G1_RIGHT_ARM_JOINTS
from aisle.nodes.so101_driver import clamp_step

N_ARM = len(G1_RIGHT_ARM_JOINTS)
MODE_MACHINE = 15  # what the driver requires (g1_driver.MODE_MACHINE_REQUIRED)


class LoopbackArmBus:
    """Pure-python G1 arm double: first-order lag over the 7 right-arm
    joints, seeded telemetry, injectable mode_machine (CON-5). A write
    with weight 0 never moves the target — weight 0 means hands off."""

    source = "loopback"
    STEP_RAD = 0.05  # faster than the driver may ask, so it hides no fault

    def __init__(
        self,
        mode_machine: int = MODE_MACHINE,
        seed: int = 0,
        now_ns=time.monotonic_ns,
    ) -> None:
        self._rng = random.Random(seed)
        self.q = np.zeros(N_ARM, dtype=np.float32)
        self.target = self.q.copy()
        self.mode_machine = mode_machine
        self.weight_log: list[float] = []
        self.last_tau_ff = np.zeros(N_ARM)
        self.last_weight = 0.0
        self.current_a = 0.3
        self.temperature_c = 32.0
        self.connected = True
        self.age_ns = 0  # injectable: how old the reported state is
        self._now_ns = now_ns

    def write_arm(self, q_cmd: np.ndarray, weight: float, tau_ff: np.ndarray) -> None:
        self.weight_log.append(float(weight))
        self.last_tau_ff = np.asarray(tau_ff, dtype=float).copy()
        self.last_weight = float(weight)
        if weight > 0.0:
            self.target = np.asarray(q_cmd, dtype=np.float32)[:N_ARM].copy()

    def read_state(self) -> dict:
        self.q = clamp_step(self.q, self.target, self.STEP_RAD)
        return {
            "q": self.q.copy(),
            "mode_machine": self.mode_machine,
            "age_ns": self.age_ns,
            "t_ns": self._now_ns() - self.age_ns,
            "current_a": self.current_a + self._rng.uniform(-0.02, 0.02),
            "temperature_c": self.temperature_c + self._rng.uniform(-0.5, 0.5),
        }

    def disconnect(self) -> None:
        self.connected = False


class LoopbackGripperBus:
    """Pure-python Dex1-1 double: normalized 0..1 in and out with a
    first-order lag; seeded telemetry rows are reproducible (CON-5)."""

    STEP = 0.05

    def __init__(self, seed: int = 0, now_ns=time.monotonic_ns) -> None:
        self._rng = random.Random(seed)
        self.q = 0.0
        self.target = 0.0
        self.connected = True
        self._now_ns = now_ns

    def write(self, grip: float) -> None:
        self.target = float(np.clip(grip, 0.0, 1.0))

    def read(self) -> float:
        self.q += float(np.clip(self.target - self.q, -self.STEP, self.STEP))
        return self.q

    def read_state(self) -> dict:
        q = self.read()
        return {
            "q": q,
            "current_a": 0.1 + self._rng.uniform(-0.01, 0.01),
            "temperature_c": 30.0 + self._rng.uniform(-0.3, 0.3),
        }

    def disconnect(self) -> None:
        self.connected = False
