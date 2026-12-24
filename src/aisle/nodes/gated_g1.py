"""g1-driver with the `actuation-gateway` in front of its arm (SPEC 460
THR-5..8, ADR-75, ADR-g1-driver amendment on the gated driver).

The same driver, dataflow ports and lease. The difference is what a command
must pass before the driver may follow it: the gateway's own validation and
clamp, an audit row, a signature, and a receipt that could be written. A
command that fails any of these is not replaced by a hold. It is as if it had
never arrived, so it does not renew the lease, and when no good command
follows, the driver releases the arm (THR-7, G1H-3).

Unlike the simulator bridge (`gated_genesis.py`) this driver runs free, so
the gateway decides when a command arrives and nothing is deferred. Commands
need `sim_time_ns`: the stamp of the robot state they were decided on. It is
compared with this process's clock, so an old command is refused.

- The driver takes the gripper from `gripper_cmd` alone and ignores the finger
  slots of a joint command. So does the gateway: it puts its own gripper
  target there, and limits the gripper from what was really applied.
- A reset is refused by the hardware and the arm stays where it is, so it does
  not move the gateway's rate reference to home as it does in simulation.

Limits. The gateway assumes that the arm starts at home, as `budget-guard`
does (issue #712). Both sides of the signature live in this process, so the
driver-side check is a unit-level property and not a boundary (THR-6). Record
writes happen in the control loop: the record directory must be local.
"""

from __future__ import annotations

import os
from typing import Any

import numpy as np

from aisle.harness.gateway_wire import DriverVerifier, LiveGateway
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
        self._stopped = False

    def on_joint_cmd(self, wire: np.ndarray, stamp_ns: Any = None) -> None:
        n = self._gateway.limits.n_arm_dof
        values = np.array(wire, dtype=np.float32).reshape(-1)
        target = self._gateway.reference()[0]
        if values.shape == target.shape:
            values[n:] = target[n:]
        admitted = self._admit("joint_cmd", values, stamp_ns)
        if admitted is not None:
            super().on_joint_cmd(admitted)

    def on_gripper_cmd(self, grip: float, stamp_ns: Any = None) -> None:
        admitted = self._admit("gripper_cmd", np.array([grip], dtype=np.float32), stamp_ns)
        if admitted is not None:
            super().on_gripper_cmd(float(admitted[0]))

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        self._record({"channel": None, "decision": "reset", "reason": "refused_and_rearmed"})
        return super().on_reset(request_id)

    def tick(self) -> dict:
        out = super().tick()
        if "bridge_info" in out:  # THR-8: every lease transition
            row = {"channel": None, "decision": "driver_state", "reason": out["reason"] or "ok"}
            self._record(row)
        return out

    def _record(self, row: dict) -> bool:
        """THR-7 / THR-8: without a record there is no further motion."""
        now = self._now_ns()
        ok = self._receipts.write({"monotonic_ns": now, **row})
        if not ok and not self._stopped:
            self._stopped = True
            self._gateway.stop(now_ns=now, reason="receipt_sink_failure")
        return ok

    def _admit(self, channel: str, values: np.ndarray, stamp_ns: Any) -> np.ndarray | None:
        """What the driver may follow, or None."""
        self._arrivals += 1
        now, arrival = self._now_ns(), self._arrivals
        source = f"dataflow/{channel}#{arrival}"
        self._gateway.note_arrival(channel, values, arrival=arrival, now_ns=now, source=source)
        before = self._gateway.turn_target()
        _, command = self._gateway.submit(
            channel, values, sim_time_ns=stamp_ns, now_ns=now, source=source
        )
        if command is None:
            self.rejected += 1
            return None
        committed = self._verifier.snapshot()
        applied, row = self._verifier.admit(channel, command.values, command.envelope, now)
        if not self._record({**row, "arrival": arrival}) or row["decision"] != "receipt":
            self._verifier.restore(committed)
            self._gateway.retract(before)
            self.rejected += 1
            return None
        self._gateway.end_turn()  # no turns here: every command is one rate step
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
