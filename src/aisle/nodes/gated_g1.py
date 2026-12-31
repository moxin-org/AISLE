"""g1-driver with the `actuation-gateway` in front of its arm (SPEC 460
THR-5..8, ADR-75, ADR-g1-driver amendment on the gated driver).

The same driver, dataflow ports and lease. The difference is what a command
must pass before the driver may follow it: the gateway's own validation and
clamp, an audit row, a signature, and a receipt that could be written. A
command that fails any of these is not replaced by a hold. It is as if it had
never arrived, so it does not renew the lease, and when no good command
follows, the driver releases the arm (THR-7, G1H-3).

A command goes on record when it arrives. The gateway decides at the next
control tick, on the newest command of each channel, so that a burst gets one
rate step and not one per command. While the driver has let go of the arm,
nothing is decided: the rate reference stays where the arm was left. Commands
need `sim_time_ns`: the stamp of the robot state they were decided on. It is
compared with this process's clock, so an old command is refused.

- The driver takes the gripper from `gripper_cmd` alone and ignores the finger
  slots of a joint command. So does the gateway: it puts its own gripper
  target there, and limits the gripper from what was really applied.
- A `halt` (SPEC 560) goes past the gateway, not through it: the driver obeys at
  once. The gateway raises one itself, once, when it can no longer record, and
  the arm is then held where it is instead of let go when the lease ends.
- A reset is refused by the hardware and the arm stays where it is, so it does
  not move the gateway's rate reference to home as it does in simulation.

Limits. The gateway assumes that the arm starts at home, as `budget-guard`
does (issue #712). Both sides of the signature live in this process, so the
driver-side check is a unit-level property and not a boundary (THR-6). Record
writes happen in the control loop: the record directory must be local.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import numpy as np

from aisle.hardware.halt import halt_id_of
from aisle.hardware.operated import as_floats
from aisle.harness.gateway_wire import CHANNELS, DriverVerifier, LiveGateway
from aisle.nodes.g1_driver import G1Driver


class GatedG1Driver(G1Driver):
    def __init__(
        self,
        arm: Any,
        gripper: Any,
        *,
        gateway: LiveGateway,
        verifier: DriverVerifier,
        receipts: Any,
        **options: Any,
    ) -> None:
        super().__init__(arm, gripper, **options)
        self._gateway = gateway
        self._verifier = verifier
        self._receipts = receipts
        self._arrivals = 0
        self._waiting: dict[str, tuple] = {}  # channel -> (values, stamp, arrival)
        self._stopped = False
        self._halt_raised = False

    def on_joint_cmd(self, wire: Any, stamp_ns: Any = None) -> None:
        self._arrive("joint_cmd", wire, stamp_ns)

    def on_gripper_cmd(self, grip: Any, stamp_ns: Any = None) -> None:
        self._arrive("gripper_cmd", grip, stamp_ns)

    def on_halt(self, raw: Any) -> None:
        super().on_halt(raw)
        self._drop_waiting("driver_halted")
        self._record(None, "halt", self.reason or "halted", halt_id=halt_id_of(raw))

    def _recording_failed(self) -> bool:
        return self._stopped or self._gateway.gateway.teardown

    def _halt_if_recording_failed(self) -> None:
        """HLT-1, THR-7: the gateway as producer. After the operator reset that ends
        this hold nothing moves any more, so it is raised only once."""
        busy = self._halt_raised or self.halted or self.stopping
        if self._recording_failed() and not busy:
            self._halt_raised = True
            request = {"halt_id": f"gateway-{self._now_ns()}", "reason": "record_failure"}
            self.on_halt(json.dumps({**request, "goal_id": None, "stamp_ns": self._now_ns()}))

    def on_operator_reset(self, raw: Any) -> bool:
        ended = super().on_operator_reset(raw)
        if ended:
            self._drop_waiting("driver_halted")  # they came during the halt
        reason = "hold_ended" if ended else "ignored"
        self._record(None, "operator_reset", reason, request=str(raw)[:500])
        if ended and self._recording_failed():  # also if that row was the first to fail
            self._halt_raised = True  # let go is not turned into a hold
        return ended

    def on_operator_arm(self, raw: Any) -> bool:
        """HLT-6: only what is sent after it may move the arm; and without a
        record nothing moves (THR-7), so there is nothing to arm for."""
        armed = not self._recording_failed() and super().on_operator_arm(raw)
        if armed:
            self._drop_waiting("driver_released")
        self._record(None, "operator_arm", "armed" if armed else "ignored", request=str(raw)[:500])
        return armed

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        self._check_operator()
        self._check_lease()
        if self.deaf:  # HLT-4, HLT-6: nothing changes, so nothing is dropped
            why = "refused_halted" if self.halted else "refused_disarmed"
            self._record(None, "reset", why)
            return super().on_reset(request_id)
        self._drop_waiting("reset")
        self._record(None, "reset", "refused_and_released")
        if self._recording_failed():
            self._halt_raised = True  # a reset lets go; it is not turned into a hold
        return super().on_reset(request_id)

    def tick(self) -> dict:
        for channel in CHANNELS:
            if channel in self._waiting:
                self._decide(channel, *self._waiting.pop(channel))
        self._halt_if_recording_failed()
        held = self.weight > 0.0
        out = super().tick()
        for answer in out["halt_done"]:
            row = {k: v for k, v in answer.items() if k != "reason"}
            self._record(None, "halt_done", answer["reason"] or "ok", **row)
        if held != (self.weight > 0.0):
            self._record(None, "arm_released" if held else "arm_taken", self.reason or "ok")
        if "bridge_info" in out:
            self._record(None, "driver_state", out["reason"] or "ok")
        return out

    def shutdown(self, sleep: Any = time.sleep) -> list[dict]:
        self._drop_waiting("shutdown")
        self._record(None, "shutdown", "stop_requested")
        return super().shutdown(sleep)

    def _record(self, channel: str | None, decision: str, reason: str, **row: Any) -> bool:
        """THR-7 / THR-8: without a record there is no further motion."""
        now = self._now_ns()
        row = {**row, "channel": channel, "decision": decision, "reason": reason}
        ok = self._receipts.write({**row, "monotonic_ns": now})
        if not ok and not self._stopped:
            self._stopped = True
            self._gateway.stop(now_ns=now, reason="receipt_sink_failure")
        return ok

    def _arrive(self, channel: str, raw: Any, stamp_ns: Any) -> None:
        """On record as it came; the newest one waits for the next tick."""
        self._arrivals += 1
        arrival = self._arrivals
        values = as_floats(raw)
        self._gateway.note_arrival(
            channel,
            values,
            arrival=arrival,
            now_ns=self._now_ns(),
            source=f"dataflow/{channel}#{arrival}",
        )
        if channel in self._waiting:
            self._skip(channel, self._waiting[channel][2], "superseded")
        self._waiting[channel] = (values, stamp_ns, arrival)

    def _skip(self, channel: str, arrival: int, reason: str) -> None:
        self._record(channel, "not_forwarded", reason, arrival=arrival)

    def _drop_waiting(self, reason: str) -> None:
        for channel, (_, _, arrival) in self._waiting.items():
            self._skip(channel, arrival, reason)
        self._waiting = {}

    def _decide(self, channel: str, values: np.ndarray, stamp_ns: Any, arrival: int) -> None:
        self._check_operator()
        self._check_lease()
        if self.halted:
            self._skip(channel, arrival, "driver_halted")
            return
        if not self.armed:
            # the arm does not follow, so the rate reference must not walk away
            # from it either: after a reset that would be one long, unseen move
            self._skip(channel, arrival, "driver_released")
            return
        admitted = self._admit(channel, values, stamp_ns, arrival)
        if admitted is None:
            self.rejected += 1
        elif channel == "joint_cmd":
            super().on_joint_cmd(admitted)
        else:
            super().on_gripper_cmd(admitted)

    def _admit(
        self, channel: str, values: np.ndarray, stamp_ns: Any, arrival: int
    ) -> np.ndarray | None:
        """What the driver may follow, or None."""
        before = self._gateway.turn_target()
        if channel == "joint_cmd" and values.shape == before[0].shape:
            n = self._gateway.limits.n_arm_dof
            values = np.concatenate([values[:n], before[0][n:]])
        now = self._now_ns()
        _, command = self._gateway.submit(
            channel,
            values,
            sim_time_ns=stamp_ns,
            now_ns=now,
            source=f"dataflow/{channel}#{arrival}",
        )
        if command is None:
            return None
        committed = self._verifier.snapshot()
        applied, row = self._verifier.admit(channel, command.values, command.envelope, now)
        if not self._record(**{**row, "arrival": arrival}) or row["decision"] != "receipt":
            self._verifier.restore(committed)
            self._gateway.retract(before)
            return None
        self._gateway.end_turn()  # one rate step per channel and tick
        return applied


def main() -> None:  # pragma: no cover - dora runtime, tests/graph/test_g1_loopback_graph.py
    from aisle.harness.gateway_wire import mint_capability, require_paired_fingers
    from aisle.nodes import g1_driver
    from aisle.nodes.budget_guard import load_limits
    from aisle.nodes.gated_genesis import open_records, record_dir

    records = record_dir(os.environ)
    limits = load_limits("g1_right")
    require_paired_fingers(limits)
    capability = mint_capability(f"gated-g1-{os.getpid()}")
    audit, receipts = open_records(records, capability["nonce"], "none: free-running")
    gateway = LiveGateway(capability, limits, audit)
    verifier = DriverVerifier(capability, limits)

    def gated(arm: Any, gripper: Any, **options: Any) -> GatedG1Driver:
        return GatedG1Driver(
            arm, gripper, gateway=gateway, verifier=verifier, receipts=receipts, **options
        )

    g1_driver.main(gated)


if __name__ == "__main__":  # pragma: no cover
    main()
