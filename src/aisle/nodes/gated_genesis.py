"""The simulator bridge with the `actuation-gateway` in front of it (SPEC
460, ADR-75, issue #682).

Runs the unchanged bridge (`dora_genesis.main`) with one difference: the
dora node object the bridge reads from is wrapped. Every arm or gripper
command that reaches this process goes through the gateway before the bridge
sees it: validated and clamped by the gateway's own copy of the guard logic
(THR-5), written to the audit file (THR-8), signed, and admitted by the
driver side only with that signature (THR-6). A command the gateway refuses
is replaced by the last admitted one, never dropped: the bridge closes each
turn by counting commands, and an arm that holds is the fail-closed outcome
(THR-7).

The gateway lives in the bridge process because VAL-5 allows nothing between
`budget-guard` and the bridge. That placement means the check does not
depend on how the graph is wired, and the capability is minted in this
process at start-up and never leaves it (THR-4).

The bridge source is hash-pinned and is not edited. It builds its node with
`from dora import Node` inside `main`, so replacing `dora.Node` before the
call is the whole integration.

Limits. Both sides of the signature run in this process, so the driver-side
check cannot fail here; what enforces the limit is that the bridge only ever
receives the gateway's output. Fixed-base arms and one environment only:
`check_supported` refuses anything else at start-up. A malformed command
that the bridge alone would reject loudly is held or clamped here instead,
and shows in the audit file. The staleness reference is the newest
simulation time seen on any input, not an independent clock.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa

from aisle.harness.gateway_wire import CHANNELS, DriverVerifier, LiveGateway

AUDIT_NAME = "actuation-audit.jsonl"
RECEIPTS_NAME = "actuation-receipts.jsonl"
ACTUATION_INPUTS = (*CHANNELS, "base_cmd")


def record_dir(env: dict) -> Path:
    """The gateway's records go beside the run's results. Without a run
    directory the bridge refuses to start: a gateway that cannot write its
    record must not release commands (THR-7, THR-8)."""
    explicit = env.get("AISLE_GATEWAY_RECORDS")
    if explicit:
        return Path(explicit)
    if env.get("AISLE_RESULTS"):
        return Path(env["AISLE_RESULTS"]).parent
    raise SystemExit(
        "neither AISLE_GATEWAY_RECORDS nor AISLE_RESULTS is set; refusing to start (THR-8)"
    )


def check_supported(env: dict) -> None:
    """The gateway keeps one rate reference and has no base channel, so a
    mobile base or more than one environment is refused, not half-handled."""
    if env.get("AISLE_EMBODIMENT", "franka") == "mobile":
        raise SystemExit("the gated bridge has no base channel; mobile is not supported")
    if env.get("AISLE_N_ENVS", "1").strip() != "1":
        raise SystemExit("the gated bridge supports one environment (AISLE_N_ENVS=1)")


class GatedNode:
    """Stands in for the bridge's dora node. Iteration yields the same events
    with every actuation command replaced by what the gateway admitted;
    everything else is delegated to the real node."""

    def __init__(self, raw: Any, gateway: LiveGateway, verifier: DriverVerifier, receipts: Any):
        self._raw = raw
        self._gateway = gateway
        self._verifier = verifier
        self._receipts = receipts
        self._now_ns = 0

    def send_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._raw.send_output(*args, **kwargs)

    # No `__getattr__`: any other way of reading events from the real node
    # would go around the gateway, so it fails instead of being delegated.

    def __iter__(self):
        for event in self._raw:
            yield self.admit(event)

    def admit(self, event: Any) -> Any:
        if event.get("type") != "INPUT":
            return event
        topic = event.get("id")
        metadata = event.get("metadata") or {}
        stamp = metadata.get("sim_time_ns")
        if isinstance(stamp, int) and not isinstance(stamp, bool):
            self._now_ns = max(self._now_ns, stamp)
        if topic == "reset":
            self._gateway.on_reset()
            self._verifier.on_reset()
            # THR-8: the boundary is on record, so a reader can tell a stale
            # command limited just after a reset from a clamp inside an episode
            if not self._receipts.write(
                {"monotonic_ns": self._now_ns, "channel": None, "decision": "reset", "reason": "ok"}
            ):
                self._gateway.stop()
            return event
        if topic not in ACTUATION_INPUTS:
            return event
        values = event["value"].to_numpy(zero_copy_only=False)
        if topic not in CHANNELS:
            # no gateway channel exists for this input: apply zero
            return {**event, "value": pa.array(np.zeros(len(values), dtype=np.float32))}
        before = self._verifier.hold(topic)
        _, command = self._gateway.submit(
            topic, values, sim_time_ns=stamp, now_ns=self._now_ns, source=f"dataflow/{topic}"
        )
        if command is None:
            return {**event, "value": pa.array(before)}
        applied, row = self._verifier.admit(topic, command.values, command.envelope, self._now_ns)
        if not self._receipts.write(row):
            # the receipt could not be recorded: do not move, and stop the
            # session, because the gateway's reference has already advanced
            self._verifier.restore(topic, before)
            self._gateway.stop()
            applied = before
        if np.array_equal(applied, np.asarray(values, dtype=np.float32).reshape(-1)):
            return event
        return {**event, "value": pa.array(applied)}


def main() -> None:  # pragma: no cover - dora runtime
    import dora

    from aisle.harness.gateway_wire import FileAuditStream, mint_capability
    from aisle.nodes import dora_genesis
    from aisle.nodes.budget_guard import load_limits

    check_supported(os.environ)
    records = record_dir(os.environ)
    limits = load_limits(os.environ.get("AISLE_EMBODIMENT", "franka"))
    capability = mint_capability(f"gated-genesis-{os.getpid()}")
    gateway = LiveGateway(capability, limits, FileAuditStream(records / AUDIT_NAME))
    verifier = DriverVerifier(capability, home=limits.fallback_qpos)
    receipts = FileAuditStream(records / RECEIPTS_NAME)
    raw_node = dora.Node

    def gated_node(*args: Any, **kwargs: Any) -> GatedNode:
        return GatedNode(raw_node(*args, **kwargs), gateway, verifier, receipts)

    dora.Node = gated_node
    dora_genesis.main()


if __name__ == "__main__":  # pragma: no cover
    main()
