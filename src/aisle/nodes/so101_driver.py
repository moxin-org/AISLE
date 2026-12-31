"""so101-driver node (Phase 6 prep, ADR-phase6-prep).

The hardware side of SPEC 010's sim->real claim: the SAME topic surface
the graphs already speak — `joint_state`/`gripper_state` out at the
TC-4 cadence, `joint_cmd`/`gripper_cmd` in, TC-2 stamps — served from
an SO-101 bus instead of the simulator. Hardware is free-run by design
(ADR-30 lockstep is a sim instrument); `sim_time_ns` carries the
driver's monotonic hardware clock, honestly labeled by `bridge_info`.

The bus is injected: `AISLE_SO101_PORT=<serial>` drives a real lerobot
SO101Follower (imported ONLY then — CI and the unit suite never touch
lerobot); `AISLE_SO101_PORT=loopback` runs LoopbackBus, a pure-python
double with first-order lag over the frozen embodiment joint order, so
every contract behavior is testable without hardware.

Reset REFUSES (TC-6/ADR-34): hardware has no teleport — the reply
rides `reset_refused` with the reason, and episode boundaries use the
behavioral-reset path Phase 6 inherits from A6. Per-tick command
deltas are clamped to MAX_STEP_RAD as defense in depth UNDER the
budget guard, which remains the frozen authority.

A `halt` (SPEC 560, ADR-77) stops the arm and HOLDS it with the motors on, gripper
unchanged, until an `operator_reset`. The motors are off until an `operator_arm` and
the first command after it, and halt when `operator_present` stops coming. To let go
is to switch the motors off: THE ARM THEN DROPS, so somebody has to support it. That
also happens when the driver starts, at the end of the graph, and when the motors do
not answer for AISLE_SO101_STATE_TIMEOUT_S.
"""

from __future__ import annotations

import os
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np

from aisle.embodiment import SO101_ARM_JOINTS, SO101_JOINTS
from aisle.hardware.halt import Halt, halt_id_of
from aisle.hardware.operated import OperatedDriver, as_floats, serve

DT_NS = 10_000_000  # TC-4 joint_state cadence (100 Hz)
MAX_STEP_RAD = 0.05  # per-tick command delta clamp (driver-level belt)
N_ARM = len(SO101_ARM_JOINTS)
#: gripper travel per tick above which it counts as moving when a halt comes
GRIP_MOVING_RAD = 0.01
#: goals written to the gripper in this many ticks may not show in it yet
GRIP_MEMORY = 10
#: a motor that switched itself off is looked for this often, and always in a halt
CHECK_TICKS = 10
UNCONFIRMED = "; the motors did not confirm that they are off and may still hold"
#: gripper joint at the two ends of the 0..1 topics (env/CONTRACT.md: 0.0 = open,
#: 1.0 = closed); the values of the `so101` profile in scenes/physics.toml
GRIP_OPEN_RAD = 1.74533
GRIP_CLOSE_RAD = -0.174533


def clamp_step(current: np.ndarray, target: np.ndarray, max_step: float = MAX_STEP_RAD):
    """The driver-level per-tick delta clamp (defense in depth UNDER the
    guard): the commanded move this tick never exceeds max_step per
    joint, whatever arrives on the wire."""
    delta = np.clip(target - current, -max_step, max_step)
    return (current + delta).astype(np.float32)


def grip_to_rad(grip: float) -> float:
    """The joint slot for a normalized gripper value."""
    grip = float(np.clip(grip, 0.0, 1.0))
    return GRIP_OPEN_RAD + grip * (GRIP_CLOSE_RAD - GRIP_OPEN_RAD)


def rad_to_grip(rad: float) -> float:
    grip = (GRIP_OPEN_RAD - float(rad)) / (GRIP_OPEN_RAD - GRIP_CLOSE_RAD)
    return float(np.clip(grip, 0.0, 1.0))


def to_lerobot(q: np.ndarray) -> dict[str, float]:
    """The wire vector (radians) as lerobot takes it: degrees for the arm with
    `use_degrees`, and for the gripper always 0 (closed) to 100 (open) percent
    of its calibrated range (so101_follower.py, lerobot 0.3.2)."""
    values = [*np.degrees(np.asarray(q[:N_ARM], dtype=float)), 100 * (1 - rad_to_grip(q[N_ARM]))]
    return {name: float(v) for name, v in zip(SO101_JOINTS, values, strict=True)}


def from_lerobot(obs: dict[str, float]) -> np.ndarray:
    arm = [np.radians(float(obs[name])) for name in SO101_ARM_JOINTS]
    grip = grip_to_rad(1 - float(obs["gripper"]) / 100)
    return np.array([*arm, grip], dtype=np.float32)


class LoopbackBus:
    """A pure-python SO-101 double: first-order lag toward the last
    command, frozen joint order, no I/O. Exists so the driver's contract
    behavior is testable and CI-safe today (ADR-phase6-prep). With the motors
    off it stays where it is; a real arm drops."""

    def __init__(self, home: np.ndarray | None = None) -> None:
        self.q = (
            np.zeros(len(SO101_JOINTS), dtype=np.float32)
            if home is None
            else np.asarray(home, dtype=np.float32).copy()
        )
        self.target = self.q.copy()
        self.torque = False
        self.takes = 0
        self.connected = True

    def take(self, q: np.ndarray) -> None:
        self.write_positions(q)
        self.torque = True
        self.takes += 1

    def let_go(self) -> None:
        self.torque = False

    def switched_off(self) -> list[str]:
        return [] if self.torque else list(SO101_JOINTS)

    def write_positions(self, q_cmd: np.ndarray) -> None:
        self.target = np.asarray(q_cmd, dtype=np.float32).copy()

    def read_positions(self) -> np.ndarray:
        if self.torque:
            self.q = clamp_step(self.q, self.target, MAX_STEP_RAD)
        return self.q.copy()

    def disconnect(self) -> None:
        self.connected = False


class LerobotBus:
    """The real arm: lerobot's motor bus behind the same calls. It goes past
    SO101Follower.connect(), which ends with the motors on and would ask for a
    calibration on a keyboard that a node does not have, and past send_action(),
    whose clamp follows a sagging arm down; the driver clamps by itself."""

    def __init__(self, motors: Any) -> None:
        self.motors = motors
        # without the handshake, which gives up at the first motor that is missing: a
        # driver that was killed has left the motors on
        self._call(motors.connect, handshake=False)
        try:
            self.let_go(num_retry=5)
            motors.disconnect(disable_torque=False)
            self._call(motors.connect)
            self._configure()
        except BaseException:
            motors.disconnect(disable_torque=False)
            raise

    def _configure(self) -> None:
        """As SO101Follower.configure(), with the motors left off."""
        if not self.motors.is_calibrated:
            raise RuntimeError(
                "the SO-101 motors do not match their calibration file: calibrate with "
                "lerobot, then point AISLE_SO101_CALIBRATION_DIR at it"
            )
        self._call(self.motors.configure_motors)
        settings = {"Operating_Mode": 0, "P_Coefficient": 16, "I_Coefficient": 0}
        for motor in SO101_JOINTS:
            for register, value in {**settings, "D_Coefficient": 32}.items():
                self._call(self.motors.write, register, motor, value)

    def _call(self, act: Any, *args: Any, **options: Any) -> Any:
        """The SDK marks its port busy during a packet, and an exception in between, or
        a stop signal, leaves it so. Without this every later call would fail, the one
        that switches the motors off too; so one fails at the most. An unplugged cable
        raises termios.error, no OSError."""
        try:
            return act(*args, **options)
        except Exception as exc:
            self.motors.port_handler.is_using = False
            raise ConnectionError(f"{type(exc).__name__}: {exc}") from exc

    def take(self, q: np.ndarray) -> None:
        """Every goal is confirmed before the motors go on: one that missed it
        would jump to wherever it was last told to go."""
        for motor, value in to_lerobot(q).items():
            self._call(self.motors.write, "Goal_Position", motor, value)
        self._call(self.motors.enable_torque)

    def let_go(self, num_retry: int = 0) -> None:
        """Each motor on its own: one that is dead must not keep the others on."""
        failed = []
        for motor in SO101_JOINTS:
            try:
                self._call(self.motors.disable_torque, motor, num_retry=num_retry)
            except ConnectionError as exc:
                failed.append(f"{motor}: {exc}")
        if failed:
            raise ConnectionError(f"torque not confirmed off: {'; '.join(failed)}")

    def switched_off(self) -> list[str]:
        """Motors without torque. A read says nothing of a motor's own faults."""
        on = self._call(self.motors.sync_read, "Torque_Enable")
        return [motor for motor in SO101_JOINTS if not on[motor]]

    def write_positions(self, q_cmd: np.ndarray) -> None:
        self._call(self.motors.sync_write, "Goal_Position", to_lerobot(q_cmd))

    def read_positions(self) -> np.ndarray:
        return from_lerobot(self._call(self.motors.sync_read, "Present_Position"))

    def disconnect(self) -> None:
        try:
            self.let_go(num_retry=5)
        finally:
            self._call(self.motors.disconnect, disable_torque=False)


def open_motors(port: str, calibration_dir: str | None) -> Any:  # pragma: no cover — hardware
    """lerobot is imported here only, so nothing without a port needs it."""
    from lerobot.robots.so101_follower import SO101Follower, SO101FollowerConfig

    config = SO101FollowerConfig(
        port=port,
        calibration_dir=Path(calibration_dir) if calibration_dir else None,
        id="aisle-so101",
        use_degrees=True,  # its default is a range of -100..100
    )
    return SO101Follower(config).bus


def make_bus(port: str, calibration_dir: str | None = None):
    """The injection point: 'loopback' -> the pure double; anything else
    -> the lerobot bus (the only lerobot import site). An empty port is
    a configuration error, never a silent default to hardware."""
    if not port:
        raise ValueError("AISLE_SO101_PORT is required: 'loopback' or a serial device path")
    if port == "loopback":
        return LoopbackBus()
    return LerobotBus(open_motors(port, calibration_dir))


class SO101Driver(OperatedDriver):
    """One arm on position servos. They hold their last goal by themselves, so a
    hold is that goal, written again and never derived from the measured arm."""

    def __init__(
        self,
        bus: Any,
        *,
        state_timeout_s: float = 0.3,
        halt_timeout_s: float = 2.0,
        now_ns=time.monotonic_ns,
    ) -> None:
        super().__init__(now_ns)
        self.bus = bus
        #: a lost packet costs lerobot about 0.05 s, and to let go is to drop the arm
        self.state_timeout_ns = int(state_timeout_s * 1e9)
        #: how long to look for rest before answering `not_stopped`. Not the
        #: station's stop bound (HWP-21), which only a measurement can give.
        self.halt_timeout_ns = int(halt_timeout_s * 1e9)
        self.target: np.ndarray | None = None
        self.grip_target: float | None = None  # as a joint angle
        self.goal: np.ndarray | None = None  # what the motors were last told
        self.torque: bool | None = False  # None: asked, and not confirmed
        self.rejected = 0
        self._ticks = 0
        self._answered_ns: int | None = None  # when the motors last did all that was asked
        self._grip_seen: deque[float] = deque(maxlen=2)
        self._grip_goals: deque[float] = deque(maxlen=GRIP_MEMORY)

    # -- inputs -----------------------------------------------------------
    def on_joint_cmd(self, wire: Any, _stamp_ns: Any = None) -> None:
        """The arm's joints only; the gripper rides on gripper_cmd."""
        q = as_floats(wire)[:N_ARM]
        self._check_operator()
        if self.deaf or q.shape != (N_ARM,) or not np.all(np.isfinite(q)):
            self.rejected += 1
            return
        self.target = q.copy()

    def on_gripper_cmd(self, grip: Any, _stamp_ns: Any = None) -> None:
        values = as_floats(grip)
        self._check_operator()
        if self.deaf or values.shape != (1,) or not np.isfinite(values[0]):
            self.rejected += 1
            return
        self.grip_target = grip_to_rad(values[0])

    def _has_arm(self) -> bool:
        return self.torque is True

    def on_halt(self, raw: Any) -> None:
        """HLT-1: stop here and hold until an operator reset, whatever `raw` says.
        The last goal is at most one step ahead of the arm, so the arm comes to rest
        there. An arm this driver does not have is not taken; that is no hold."""
        if self._halt is None:
            self._halt = Halt(self.halt_timeout_ns)
            if self.armed and self._has_arm():
                self.reason = "halted: holding the arm; operator reset required"
                self._halt_gripper()
            elif self.armed:
                self._disarm("halted: the driver did not have the arm; operator reset required")
        self._halt.ask(halt_id_of(raw), self._now_ns())

    def _halt_gripper(self) -> None:
        """HLT-1: a gripper that is moving stops where it is; one that stands keeps
        its goal, and with it its grip. Of the last goals the most closed: an
        opening that does not show yet would drop the load after the halt."""
        seen = self._grip_seen
        moving = len(seen) == 2 and abs(seen[1] - seen[0]) > GRIP_MOVING_RAD
        self.goal[N_ARM] = seen[1] if moving else min(self._grip_goals)

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        """TC-6: hardware has no teleport, so it is always refused, and it changes
        nothing. HLT-4, HLT-6: it ends no halt and arms nothing."""
        self._check_operator()
        reason = "hardware has no teleport (Phase 6): behavioral reset only"
        if self.halted:
            reason = "halted: only an operator_reset ends a halt (HLT-4)"
        elif not self.armed:
            reason = f"only an operator_arm arms the driver (HLT-6): {self.reason}"
        payload = {"refused": True, "reason": reason}
        return payload, {"request_id": request_id, **payload}

    def on_operator_reset(self, raw: Any) -> bool:
        """HLT-4: whether it ended the halt. The next tick lets the arm go."""
        if self._halt is None or not self._halt.ends_with(raw):
            return False
        self._halt = None
        self._disarm("disarmed: operator reset, the arm is let go; operator_arm required")
        return True

    def on_operator_arm(self, raw: Any) -> bool:
        """HLT-6: whether it armed the driver. The next command takes the arm."""
        if self.halted or self.stopping or not self.arming.allows(raw):
            return False
        if self.torque is not False or not self._fresh():
            return False
        self.arming.arm()
        self.target = self.grip_target = self.reason = None
        return True

    def _fresh(self) -> bool:
        answered = self._answered_ns
        return answered is not None and self._now_ns() - answered <= self.state_timeout_ns

    # -- one control tick --------------------------------------------------
    def tick(self) -> dict:
        self._check_operator()
        self._ticks += 1
        q, read_ns = None, 0
        try:
            q, read_ns = self.bus.read_positions(), self._now_ns()
            self._grip_seen.append(float(q[N_ARM]))
            self._check_motors()
            if self.armed and not self.stopping:
                self._drive(q)
            self._answered_ns = read_ns
        except OSError as exc:
            print(f"so101-driver: {exc}", file=sys.stderr)
        if self.armed and not self._fresh():
            self._disarm(
                f"state_stale: the motors did not answer within {self.state_timeout_ns / 1e9:.3f}s "
                "(AISLE_SO101_STATE_TIMEOUT_S); motors off, operator_arm required to re-arm"
            )
        if self.torque is not False and (self.stopping or not self.armed):
            self._let_go()
        return self._report(q, read_ns)

    def _check_motors(self) -> None:
        """HLT-2: an arm with a motor that switched itself off is not held."""
        if self.torque is not True or not (self.halted or self._ticks % CHECK_TICKS == 0):
            return
        off = self.bus.switched_off()
        if off:
            self._disarm(
                f"motor_off: {', '.join(off)} switched off without being told; "
                "all motors off, operator_arm required to re-arm"
            )

    def _drive(self, q: np.ndarray) -> None:
        if not self.halted:
            if self.target is None and self.grip_target is None:
                return
            if self.torque is not True:
                self.torque = None
                self.bus.take(q)
                self.torque, self.goal = True, q.copy()
                self._grip_goals.clear()
                self._grip_goals.append(float(q[N_ARM]))
            goal = self.goal.copy()  # a part without a command stays where it was
            if self.target is not None:
                goal[:N_ARM] = clamp_step(q[:N_ARM], self.target)
            if self.grip_target is not None:
                goal[N_ARM:] = clamp_step(q[N_ARM:], np.array([self.grip_target]))
            self.bus.write_positions(goal)
            self.goal = goal  # only what was sent may be held later
            self._grip_goals.append(float(goal[N_ARM]))
        elif self.torque is True:
            self.bus.write_positions(self.goal)

    def _let_go(self) -> None:
        """Tried again on every tick until the motors confirm it. Without the
        cable they hold their last goal by themselves."""
        try:
            self.bus.let_go()
            self.torque = False
        except OSError as exc:
            self.torque = None
            print(f"so101-driver: {exc}", file=sys.stderr)

    def _report(self, q: np.ndarray | None, read_ns: int) -> dict:
        now = self._now_ns()
        holding = self.armed and self._has_arm() and not self.stopping
        unsure = UNCONFIRMED if self.torque is None and not self.armed else ""
        reason = f"{self.reason}{unsure}" if self.reason else None
        if self.stopping:
            reason = f"shutdown: the motors are switched off{unsure}"
        answers: list[dict] = []
        if self._halt is not None:
            if holding and q is not None:
                self._halt.observe(read_ns, q[:N_ARM])
            answers = self._halt.answers(
                now,
                holding=holding,
                full=True,
                reason=f"shutdown: the motors are switched off{unsure}"
                if self.stopping
                else reason,
                final=None if q is None else [float(v) for v in q],
                meant=self.stopping,
            )
        out = {
            "joint_state": q,  # HWP-6: nothing is published for a pose not received
            "gripper_state": None if q is None else rad_to_grip(q[N_ARM]),
            "reason": reason,
            "sim_time_ns": int(now),  # hardware monotonic (HWP-7)
            "halt_done": answers,
        }
        said = (reason, self.halted, self.arming.disarm_id)
        if said != self._sent_state:  # first tick, every change, and a console that joins
            out["bridge_info"] = {
                "backend": "so101-hardware",
                "clock": "hardware-monotonic",
                "perception": "hardware",
                "n_envs": 1,
                "reason": reason,
                "halted": self.halted,
                "armed": self.armed,
                "disarm_id": self.arming.disarm_id,
            }
            self._sent_state = said
        return out

    def shutdown(self) -> list[dict]:
        """Motors off. Returns the answers to a halt that this ends."""
        self.stopping = True
        return self.tick()["halt_done"]


def main() -> None:  # pragma: no cover — graph runtime, tests/graph/test_so101_halt_graph.py
    port = os.environ.get("AISLE_SO101_PORT", "")
    bus = make_bus(port, os.environ.get("AISLE_SO101_CALIBRATION_DIR") or None)
    print(f"so101-driver: bus={'loopback' if port == 'loopback' else port}", file=sys.stderr)
    driver = SO101Driver(
        bus,
        state_timeout_s=float(os.environ.get("AISLE_SO101_STATE_TIMEOUT_S", "0.3")),
        halt_timeout_s=float(os.environ.get("AISLE_SO101_HALT_TIMEOUT_S", "2.0")),
    )
    serve("so101-driver", driver, bus.disconnect)


if __name__ == "__main__":
    main()
