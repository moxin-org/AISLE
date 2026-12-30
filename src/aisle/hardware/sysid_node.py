"""The calibration motion of `sysid` as a dataflow node (ADR-g1-driver
amendment on the calibration graph; HWP-8, BG-1).

It commands like any other producer: through the guard, never at the driver.
It starts only with the arm near the pose the guard assumes, sends one
command per tick, and ends for good on a guard violation, a driver refusal, a
closed input or a joint that does not follow. Ending means silence: the
driver's lease then releases the arm. The driver writes the log (AISLE_G1_BUS_LOG).

It has no registry manifest on purpose: it is station maintenance, not a part
an agent may compose.
"""

from __future__ import annotations

import json
import sys

import numpy as np

from aisle.hardware.sysid import TICK_S, excitation
from aisle.nodes.budget_guard import GuardLimits, load_limits
from aisle.nodes.so101_driver import clamp_step

AMPLITUDE_RAD = 0.1
#: just below the guard's own step, so that rounding is not a violation
STEP_MARGIN = 0.99
#: a joint this far from its command for this many ticks in a row does not
#: follow. Twelve healthy simulated arms stayed below 0.054 rad over 30 ticks.
#: A stop closer than this to the hold pose goes unnoticed here.
MAX_LAG_RAD = 0.08
MAX_LAG_TICKS = 40
#: below MAX_LAG_RAD, so that the takeover itself is never "not following"
START_RAD = 0.05


class Excitation:
    """What to send next, decided from what the driver and guard said."""

    def __init__(self, limits: GuardLimits, amplitude: float = AMPLITUDE_RAD) -> None:
        n = limits.n_arm_dof
        self._home = np.array(limits.fallback_qpos, dtype=np.float32)
        self._targets = iter(
            excitation(self._home[:n], amplitude, np.array(limits.q_min[:n]), limits.q_max[:n])
        )
        self._command = self._home.copy()
        self._max_step = STEP_MARGIN * TICK_S * min(limits.qdot_max[:n])
        self._n = n
        self._lagging = 0
        self._driver_ready = False
        self._pose: np.ndarray | None = None
        self._started = False
        self.result: dict | None = None

    def _end(self, reason: str | None) -> None:
        if self.result is None:
            self.result = {"ok": reason is None, "reason": reason}

    def on_joint_state(self, wire: np.ndarray) -> None:
        self._pose = np.asarray(wire, dtype=float)[: self._n]

    def on_reason(self, reason: str | None) -> None:
        """The driver's `bridge_info` reason; None means it would follow. Only
        a robot that has not answered yet, or an operator who has not armed the
        driver yet (HLT-6), is worth waiting for: another reason is a fault."""
        self._driver_ready = reason is None
        waits = ("awaiting_state", "disarmed")
        waiting = not self._started and reason is not None and reason.startswith(waits)
        if reason is not None and not waiting:
            self._end(f"the driver does not follow: {reason}")

    def on_violation(self, violation: str) -> None:
        self._end(f"the guard changed a command: {violation}")

    def on_input_closed(self, name: str) -> None:
        self._end(f"input {name} closed")

    def next_command(self) -> np.ndarray | None:
        if self.result is not None or self._pose is None:
            return None
        if not self._started:
            away = float(np.abs(self._pose - self._home[: self._n]).max())
            if not away <= START_RAD:  # NaN too
                self._end(f"a joint is {away:.2f} rad from the home pose; bring the arm home first")
                return None
            if not self._driver_ready:
                return None
            self._started = True
        lag = np.abs(self._pose - self._command[: self._n])
        self._lagging = 0 if lag.max() <= MAX_LAG_RAD else self._lagging + 1
        if self._lagging >= MAX_LAG_TICKS:
            self._end(f"joint {int(lag.argmax())} does not follow: {lag.max():.2f} rad off")
            return None
        target = next(self._targets, None)
        if target is None:
            self._end(None)
            return None
        arm = clamp_step(self._command[: self._n], target, self._max_step)
        self._command = np.concatenate([arm, self._home[self._n :]])
        return self._command

    def on_input(self, name: str, value) -> np.ndarray | None:
        """One dataflow input (an Arrow array); returns what to send, if anything."""
        if name == "joint_state":
            self.on_joint_state(value.to_numpy(zero_copy_only=False))
        elif name == "bridge_info":
            self.on_reason(json.loads(value[0].as_py())["reason"])
        elif name == "violation":
            self.on_violation(value[0].as_py())
        elif name == "tick":
            return self.next_command()
        return None


def main() -> int:  # pragma: no cover — dora runtime, tests/graph/test_g1_sysid_graph.py
    import pyarrow as pa
    from dora import Node

    motion = Excitation(load_limits("g1_right"))
    node = Node()
    state_ns = 0  # commands carry the stamp of the state they follow (TC-2)
    for event in node:
        if event["type"] == "INPUT_CLOSED":
            motion.on_input_closed(event["id"])
        elif event["type"] == "INPUT":
            if event["id"] == "joint_state":
                state_ns = event["metadata"]["sim_time_ns"]
            command = motion.on_input(event["id"], event["value"])
            if command is not None:
                node.send_output(
                    "joint_cmd", pa.array(command), {"env_id": 0, "sim_time_ns": state_ns}
                )
        if motion.result is not None:
            break
    result = motion.result or {"ok": False, "reason": "the dataflow stopped"}
    print(f"g1-sysid: {json.dumps(result)}", file=sys.stderr)
    node.send_output("result", pa.array([json.dumps(result)]))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
