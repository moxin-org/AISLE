"""so101-driver with the `actuation-gateway` in front of its arm (SPEC 460
THR-5..8, ADR-75, ADR-77 amendment on the gated SO-101 driver).

The same driver and dataflow ports; the gateway is `hardware/gated.py`. What is
particular to this arm:

- With its motors off the arm drops, so it is not where the gateway last had it.
  Every arming therefore starts the gateway from home again, and until the motors
  are on no command is looked at while the measured arm is more than START_RAD
  from there. `budget-guard` asks the same (BG-6), but not again for a producer
  that never stopped sending.
- There is no lease that lets go. When no good joint command came for LEASE_S,
  the arm stops at the goal its motors already have and is held there (THR-7);
  the next good command moves it on.
- The gateway allows twice the speed that the driver does, and an arm can be held
  up. So the rate reference waits for the arm: it never gets more than LEAD_RAD
  and one step ahead, because the driver goes straight to it, whatever the way
  that was planned.
- A plain reset changes nothing, so nothing is dropped for it.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from aisle.hardware.gated import GatedDriver, gate
from aisle.nodes.budget_guard import START_RAD
from aisle.nodes.so101_driver import N_ARM, SO101Driver

#: as the G1 driver's lease and the age at which the gateway refuses a command
LEASE_S = 0.2
#: with the one step of 0.1 rad on top, the lead that the G1 driver accepts
LEAD_RAD = 0.2


class GatedSO101Driver(GatedDriver, SO101Driver):
    def __init__(self, bus: Any, **options: Any) -> None:
        super().__init__(bus, **options)
        self._home = np.asarray(self._gateway.limits.fallback_qpos[:N_ARM], dtype=np.float32)
        self._pose: np.ndarray | None = None  # as measured on the last tick
        self._last_joint_ns: int | None = None  # None: nothing left to stop

    def _engaged(self) -> bool:
        return self.torque is not False

    def _refusal(self) -> str | None:
        refusal = super()._refusal()
        if refusal is None and self.torque is not True and not self._at_home():
            return "arm_not_at_home"
        return refusal

    def _at_home(self) -> bool:
        if self._pose is None or not self._fresh():
            return False
        return bool(np.abs(self._pose[:N_ARM] - self._home).max() <= START_RAD)

    def on_operator_arm(self, raw: Any) -> bool:
        armed = super().on_operator_arm(raw)
        if armed:  # the motors are off, or it would not have armed
            self._gateway.on_reset()
            self._verifier.on_reset()
            self._last_joint_ns = None
        return armed

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        self._look()
        why = "refused_halted" if self.halted else "refused"
        self._record(None, "reset", why if self.halted or self.armed else "refused_disarmed")
        return super().on_reset(request_id)

    def _apply(self, channel: str, admitted: np.ndarray) -> None:
        super()._apply(channel, admitted)
        if channel == "joint_cmd":
            self._last_joint_ns = self._now_ns()

    def _admit(
        self, channel: str, values: np.ndarray, stamp_ns: Any, arrival: int
    ) -> np.ndarray | None:
        """A good command that the arm cannot follow yet asks for the reference
        as it is, so it is checked, recorded and renews the lease like any other."""
        reference = self._gateway.turn_target()[0]
        good = values.shape == reference.shape and np.all(np.isfinite(values))
        if channel == "joint_cmd" and good and self._behind(reference):
            self._record(channel, "held_back", "arm_behind", arrival=arrival)
            values = reference
        return super()._admit(channel, values, stamp_ns, arrival)

    def _behind(self, reference: np.ndarray) -> bool:
        """Also while the motors do not answer."""
        if self._pose is None:
            return True
        return bool(np.abs(reference[:N_ARM] - self._pose[:N_ARM]).max() > LEAD_RAD)

    def _drive(self, q: np.ndarray) -> None:
        self._check_lease()
        if self.armed:
            super()._drive(q)

    def _check_lease(self) -> None:
        """THR-7: without good commands the arm goes no further towards the last."""
        last = self._last_joint_ns
        if self.halted or last is None or self._now_ns() - last <= LEASE_S * 1e9:
            return
        self._last_joint_ns = None
        if self.torque is not True:  # some of the motors may be on
            self._disarm("not_taken: the motors did not come on; operator_arm required to re-arm")
            return
        self.target = self.goal[:N_ARM].copy()
        self._record(None, "arm_stopped", f"lease_expired: no good joint_cmd for {LEASE_S} s")

    def tick(self) -> dict:
        out = super().tick()
        self._pose = out["joint_state"]
        return out


def main() -> None:  # pragma: no cover - dora runtime, tests/graph/test_so101_halt_graph.py
    from aisle.nodes import so101_driver

    so101_driver.main(gate(GatedSO101Driver, "so101", "gated-so101"))


if __name__ == "__main__":  # pragma: no cover
    main()
