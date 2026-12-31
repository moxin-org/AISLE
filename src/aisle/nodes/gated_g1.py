"""g1-driver with the `actuation-gateway` in front of its arm (SPEC 460
THR-5..8, ADR-75, ADR-g1-driver amendment on the gated driver).

The same driver, dataflow ports and lease; the gateway is `hardware/gated.py`.
What is particular to this arm:

- A command that the gateway refuses does not renew the lease, and when no good
  command follows, the driver releases the arm (THR-7, G1H-3). While it has let
  go, the rate reference stays where the arm was left.
- When the gateway can no longer record, the arm is held where it is instead of
  let go when the lease ends.
- A reset is refused by the hardware and the arm stays where it is, so it does
  not move the gateway's rate reference to home as it does in simulation.

Limit. The gateway assumes that the arm starts at home, as `budget-guard` does
(issue #712).
"""

from __future__ import annotations

from aisle.hardware.gated import GatedDriver, gate
from aisle.nodes.g1_driver import G1Driver


class GatedG1Driver(GatedDriver, G1Driver):
    def _engaged(self) -> bool:
        return self.weight > 0.0

    def _look(self) -> None:
        self._check_operator()
        self._check_lease()

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        self._look()
        if self.deaf:  # HLT-4, HLT-6: nothing changes, so nothing is dropped
            why = "refused_halted" if self.halted else "refused_disarmed"
            self._record(None, "reset", why)
            return super().on_reset(request_id)
        self._drop_waiting("reset")
        self._record(None, "reset", "refused_and_released")
        if self._recording_failed():
            self._halt_raised = True  # a reset lets go; it is not turned into a hold
        return super().on_reset(request_id)


def main() -> None:  # pragma: no cover - dora runtime, tests/graph/test_g1_loopback_graph.py
    from aisle.nodes import g1_driver

    g1_driver.main(gate(GatedG1Driver, "g1_right", "gated-g1"))


if __name__ == "__main__":  # pragma: no cover
    main()
