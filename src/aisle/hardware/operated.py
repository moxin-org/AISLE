"""What every hardware driver does the same way for its operator, whatever the arm
(SPEC 560 HLT-1, HLT-2, HLT-5, HLT-6; ADR-77), and the dora loop around it.

`OperatedDriver` keeps whether commands count and halts when the operator is gone.
How an arm is taken, stopped, held and let go is the driver's own.
"""

from __future__ import annotations

import json
import signal
import sys
from collections.abc import Callable
from typing import Any

import numpy as np

from aisle.hardware.arming import ABSENT, START, Arming
from aisle.hardware.halt import Halt, halt_text


def as_floats(value: Any) -> np.ndarray:
    """Flat float32 values; empty when they are not numbers, which every
    shape check then refuses."""
    try:
        return np.asarray(value, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return np.empty(0, dtype=np.float32)


class OperatedDriver:
    def __init__(self, now_ns: Callable[[], int]) -> None:
        self._now_ns = now_ns
        self._halt: Halt | None = None
        self.arming = Arming(now_ns)
        self.stopping = False
        self.reason: str | None = START
        self._sent_state: tuple | None = None

    def _has_arm(self) -> bool:
        """Whether a halt would find an arm to hold."""
        raise NotImplementedError

    def on_halt(self, raw: Any) -> None:
        raise NotImplementedError

    @property
    def halted(self) -> bool:
        return self._halt is not None

    @property
    def armed(self) -> bool:
        return self.arming.armed

    @property
    def deaf(self) -> bool:
        """HLT-1, HLT-6: no command counts."""
        return self.halted or not self.armed

    def _disarm(self, reason: str) -> None:
        """HLT-6. Another reason is another release: the operator has not seen it."""
        if self.armed or reason != self.reason:
            self.arming.disarm()
        self.reason = reason

    def on_operator_present(self, raw: Any) -> None:
        """HLT-5. A gap is noticed before it is closed, and a console that joins
        is told the state."""
        self._check_operator()
        if self.arming.on_present(raw):
            self._sent_state = None

    def _check_operator(self) -> None:
        """HLT-5: nobody could stop the arm any more. It is held if the driver
        has it; a driver that only waits for a command is disarmed."""
        if self.arming.present or self.deaf or self.stopping:
            return
        if not self._has_arm():
            self._disarm(f"{ABSENT}; operator_arm required")
            return
        now = self._now_ns()
        request = {"halt_id": f"operator-absent-{now}", "reason": ABSENT}
        self.on_halt(json.dumps({**request, "goal_id": None, "stamp_ns": now}))
        if self.armed:
            self.reason = f"halted: {ABSENT}; holding the arm; operator reset required"


def stop_on_signals() -> None:
    """The first stop signal unwinds the event loop so the release runs; the
    ones after it are ignored, or they would cut the release short. Python
    runs a handler only between events, so this relies on the tick timer."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def stop(signum, _frame) -> None:
        for each in signals:
            signal.signal(each, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for each in signals:
        signal.signal(each, stop)


def serve(name: str, driver: Any, disconnect: Callable[[], None]) -> None:  # pragma: no cover
    """The driver's ports, until the graph ends (tests/graph). `disconnect` runs
    after the arm has been let go."""
    import pyarrow as pa
    from dora import Node

    from aisle.topics import stamp

    node = Node()
    stop_on_signals()
    seq: dict[str, int] = {}

    def send(topic: str, value, metadata: dict | None = None) -> None:
        seq[topic] = seq.get(topic, 0) + 1
        node.send_output(topic, value, stamp({**(metadata or {})}, seq[topic]))

    def answer(answers: list[dict], meta: dict) -> None:
        for each in answers:
            print(f"{name}: halt_done {json.dumps(each)}", file=sys.stderr)
            send("halt_done", pa.array([json.dumps(each)]), meta)

    try:
        for event in node:
            if event["type"] != "INPUT":
                continue
            eid = event["id"]
            metadata = event.get("metadata") or {}
            if eid in ("joint_cmd", "gripper_cmd"):  # the gripper is normalized 0..1
                take = driver.on_joint_cmd if eid == "joint_cmd" else driver.on_gripper_cmd
                take(event["value"].to_numpy(zero_copy_only=False), metadata.get("sim_time_ns"))
            elif eid == "halt" or eid.startswith("halt_"):  # one input per producer (HLT-3)
                driver.on_halt(halt_text(event["value"]))
            elif eid == "reset":
                payload, meta = driver.on_reset(metadata.get("request_id", ""))
                send(
                    "reset_refused",
                    pa.array(np.array([0], dtype=np.uint32)),
                    {"request_id": meta["request_id"], "reason": payload["reason"]},
                )
            elif eid == "operator_present":
                driver.on_operator_present(halt_text(event["value"]))
            elif eid in ("operator_reset", "operator_arm"):
                act = getattr(driver, f"on_{eid}")
                print(f"{name}: {eid}: {act(halt_text(event['value']))}", file=sys.stderr)
            elif eid == "tick":
                out = driver.tick()
                meta = {"sim_time_ns": out["sim_time_ns"], "env_id": 0}
                if out["joint_state"] is not None:
                    send("joint_state", pa.array(out["joint_state"]), meta)
                if out["gripper_state"] is not None:
                    grip = np.array([out["gripper_state"]], dtype=np.float32)
                    send("gripper_state", pa.array(grip), meta)
                answer(out["halt_done"], meta)
                if "bridge_info" in out:
                    print(f"{name}: reason={out['reason']}", file=sys.stderr)
                    send("bridge_info", pa.array([json.dumps(out["bridge_info"])]), meta)
    finally:
        try:
            answer(driver.shutdown(), {"sim_time_ns": driver._now_ns(), "env_id": 0})
        finally:
            disconnect()
