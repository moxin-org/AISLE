"""The simulator bridge with the `actuation-gateway` in front of it (SPEC
460, ADR-75, issue #682).

Runs the unchanged bridge (`dora_genesis.main`) with one difference: the
dora node object the bridge reads from is wrapped. Every arm or gripper
command the bridge forwards to the simulator goes through the gateway first:
validated and clamped by the gateway's own copy of the guard logic (THR-5),
written to the audit file (THR-8), signed, and admitted by the driver side
only with that signature (THR-6). A command the gateway refuses is replaced
by the last committed target, never dropped: the bridge closes each turn by
counting commands, and an arm that holds is the fail-closed outcome (THR-7).

When the decision is taken. The lockstep bridge buffers a turn's inputs,
keeps the newest per channel, and discards a reset turn's motion inputs; for
some ticks after a reset it also drops what it read. A decision taken when
an input arrives would therefore advance the rate limit, and record a driver
receipt, for commands the simulator never receives. So an arrival is only
put on record. The command's value is handed to the bridge as a deferred
object, and the gateway decides when the bridge reads it, which the bridge
does once, for the surviving command, immediately before the physics step.
During the post-reset settle the wrapper mirrors the bridge's own countdown
and gives the bridge the home hold without consulting the gateway, so the
rate reference stays at home and no receipt is written. An input the bridge
never reads is recorded as `not_forwarded` when the turn closes.

The gateway lives in the bridge process because VAL-5 allows nothing between
`budget-guard` and the bridge. That placement means the check does not
depend on how the graph is wired, and the capability is minted in this
process at start-up and never leaves it (THR-4).

The bridge source is hash-pinned and is not edited. It builds its node with
`from dora import Node` inside `main`, so replacing `dora.Node` before the
call is the whole integration.

Limits. Both sides of the signature run in this process, so the driver-side
check cannot fail here; what enforces the limit is that the bridge only ever
receives the gateway's output. Lockstep, fixed-base arms and one environment
only: `check_supported` refuses anything else at start-up. The settle
countdown is a mirror of the bridge's, driven by the bridge's own `sim_turn`
output; a profile without a home pose, for which the bridge does not settle,
is refused at start-up. In the turn that shuts the bridge down the bridge
reads its commands and exits without stepping; the wrapper sees the shutdown
flag on the turn's commit first, so those commands are recorded as
`not_forwarded` and get no receipt. A malformed command that the bridge alone would reject
loudly is held or clamped here instead, and shows in the audit file. The
staleness reference is the newest simulation time seen on any input, not an
independent clock.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa

from aisle.harness.gateway_wire import CHANNELS, DriverVerifier, FileAuditStream, LiveGateway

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
    """The gateway keeps one rate reference, has no base channel, and takes
    its decision where the lockstep bridge reads a command, so a mobile base,
    more than one environment, or a free-running bridge is refused, not
    half-handled."""
    if env.get("AISLE_EMBODIMENT", "franka") == "mobile":
        raise SystemExit("the gated bridge has no base channel; mobile is not supported")
    if env.get("AISLE_N_ENVS", "1").strip() != "1":
        raise SystemExit("the gated bridge supports one environment (AISLE_N_ENVS=1)")
    if str(env.get("AISLE_LOCKSTEP", "0")).strip().lower() not in ("1", "true", "yes"):
        raise SystemExit("the gated bridge needs the lockstep bridge (AISLE_LOCKSTEP=1)")


def require_home(profile: dict, embodiment: str) -> None:
    """The bridge settles after a reset only when the profile has a home
    pose. The wrapper mirrors that settle, so without a home pose its record
    of what was forwarded would be wrong: refuse instead (THR-8)."""
    if "home_qpos" not in profile:
        raise SystemExit(f"the gated bridge needs a home pose for {embodiment!r} (home_qpos)")


def open_records(records: Path, launch: str, turn_epoch: str) -> tuple[Any, Any]:
    """THR-8: a relaunched bridge appends to the same two files. Every row
    carries `launch`, and each launch opens with a row naming its turn
    epoch, so sequence numbers, stamps and arrival numbers are read per
    launch."""
    streams = (
        FileAuditStream(records / AUDIT_NAME, launch=launch),
        FileAuditStream(records / RECEIPTS_NAME, launch=launch),
    )
    opening = {"monotonic_ns": 0, "decision": "launch", "reason": f"turn_epoch {turn_epoch}"}
    if not all(stream.write(opening) for stream in streams):
        raise SystemExit("the gateway's records cannot be written; refusing to start (THR-8)")
    return streams


class Deferred:
    """An input value whose content is decided when the bridge reads it. The
    bridge reads a value with `to_numpy`, once, and only for an input it is
    about to act on."""

    def __init__(self, resolve: Any):
        self._resolve = resolve
        self._values: np.ndarray | None = None

    @property
    def read(self) -> bool:
        return self._values is not None

    def to_numpy(self, **_: Any) -> np.ndarray:
        if self._values is None:
            self._values = self._resolve()
        return self._values


class GatedNode:
    """Stands in for the bridge's dora node. Iteration yields the same events
    with every actuation value deferred to the gateway; outputs go to the
    real node."""

    def __init__(
        self,
        raw: Any,
        gateway: LiveGateway,
        verifier: DriverVerifier,
        receipts: Any,
        *,
        settle_ticks: int,
    ):
        self._raw = raw
        self._gateway = gateway
        self._verifier = verifier
        self._receipts = receipts
        self._settle_ticks = int(settle_ticks)
        self._settle_left = 0
        self._now_ns = 0
        self._arrivals = 0
        self._reset_in_turn = False
        self._shutdown = False
        self._pending: list[tuple[int, str, Deferred]] = []

    def send_output(self, output_id: Any, *args: Any, **kwargs: Any) -> Any:
        if output_id == "sim_turn":
            self._close_turn()
        return self._raw.send_output(output_id, *args, **kwargs)

    # No `__getattr__`: any other way of reading events from the real node
    # would go around the gateway, so it fails instead of being delegated.

    def __iter__(self):
        try:
            for event in self._raw:
                yield self.admit(event)
        finally:
            # the bridge closes its last turn without opening another
            self._flush_unread()

    def _record(self, row: dict) -> bool:
        ok = self._receipts.write({"monotonic_ns": self._now_ns, **row})
        if not ok:
            self._gateway.stop()  # THR-7 / THR-8: no record, no further motion
        return ok

    def _close_turn(self) -> None:
        """The bridge opens the next turn: whatever it did not read was
        superseded or discarded, and a turn without a reset stepped physics
        once, which is one tick of the post-reset settle."""
        self._flush_unread()
        self._gateway.end_turn()
        if not self._reset_in_turn and self._settle_left > 0:
            self._settle_left -= 1
        self._reset_in_turn = False
        self._shutdown = False

    def _flush_unread(self) -> None:
        for arrival, channel, value in self._pending:
            if not value.read:
                self._record(
                    {
                        "channel": channel,
                        "decision": "not_forwarded",
                        "reason": "superseded_or_discarded",
                        "arrival": arrival,
                    }
                )
        self._pending = []

    @property
    def settling(self) -> bool:
        """Whether the bridge drops what it reads in the turn now open."""
        return self._settle_left > 0

    def admit(self, event: Any) -> Any:
        if event.get("type") != "INPUT":
            return event
        topic = event.get("id")
        metadata = event.get("metadata") or {}
        stamp = metadata.get("sim_time_ns")
        if isinstance(stamp, int) and not isinstance(stamp, bool):
            self._now_ns = max(self._now_ns, stamp)
        if topic == "reset":
            raw = event["value"]
            return {**event, "value": Deferred(lambda: self._on_reset(raw))}
        if topic == "turn_commit":
            # the bridge ends on the turn this commit closes when it carries
            # the shutdown flag, and then steps no physics
            self._shutdown = metadata.get("shutdown") is True
        if topic not in ACTUATION_INPUTS:
            return event
        values = event["value"].to_numpy(zero_copy_only=False)
        if topic not in CHANNELS:
            # no gateway channel exists for this input: apply zero
            return {**event, "value": pa.array(np.zeros(len(values), dtype=np.float32))}
        self._arrivals += 1
        arrival = self._arrivals
        # THR-8: the request is on record now; the decision waits for the bridge
        self._gateway.note_arrival(
            topic, values, arrival=arrival, now_ns=self._now_ns, source=self._source(topic, arrival)
        )
        value = Deferred(lambda: self._decide(topic, values, stamp, arrival))
        self._pending.append((arrival, topic, value))
        return {**event, "value": value}

    @staticmethod
    def _source(topic: str, arrival: int) -> str:
        """The arrival number rides in the source of every audit row for a
        request, so a decision can be joined to its arrival."""
        return f"dataflow/{topic}#{arrival}"

    def _on_reset(self, raw: Any) -> np.ndarray:
        """The bridge is executing the reset: the arm goes home, the clamp is
        re-referenced there, and the settle countdown starts."""
        self._gateway.on_reset()
        self._verifier.on_reset()
        self._settle_left = self._settle_ticks
        self._reset_in_turn = True
        # THR-8: the boundary is on record, so a reader can tell a stale
        # command limited just after a reset from a clamp inside an episode
        self._record({"channel": None, "decision": "reset", "reason": "ok"})
        return raw.to_numpy(zero_copy_only=False)

    def _decide(self, topic: str, values: np.ndarray, stamp: Any, arrival: int) -> np.ndarray:
        """Called when the bridge reads the surviving command of a turn."""
        unapplied = (
            "bridge_shutdown" if self._shutdown else "reset_settling" if self.settling else None
        )
        if unapplied:
            # the bridge reads this command and never applies it (it exits
            # before stepping, or drops it while the arm settles at home):
            # nothing reaches the simulator, so nothing is signed or receipted
            self._record(
                {
                    "channel": topic,
                    "decision": "not_forwarded",
                    "reason": unapplied,
                    "arrival": arrival,
                }
            )
            return self._verifier.hold(topic)
        committed, released = self._verifier.snapshot(), self._gateway.turn_target()
        _, command = self._gateway.submit(
            topic,
            values,
            sim_time_ns=stamp,
            now_ns=self._now_ns,
            source=self._source(topic, arrival),
        )
        if command is None:
            return self._verifier.hold(topic)
        applied, row = self._verifier.admit(topic, command.values, command.envelope, self._now_ns)
        recorded = self._record({**row, "arrival": arrival})
        if row["decision"] != "receipt" or not recorded:
            # refused by the driver side, or the receipt could not be
            # recorded: do not move, and do not count the command as applied
            self._verifier.restore(committed)
            self._gateway.retract(released)
            return self._verifier.hold(topic)
        return applied


def main() -> None:  # pragma: no cover - dora runtime
    import dora

    from aisle.harness.gateway_wire import mint_capability, require_paired_fingers
    from aisle.nodes import dora_genesis
    from aisle.nodes.budget_guard import load_limits
    from aisle.scenes.pharmacy import load_physics

    check_supported(os.environ)
    records = record_dir(os.environ)
    embodiment = os.environ.get("AISLE_EMBODIMENT", "franka")
    require_home(load_physics()["embodiment"][embodiment], embodiment)
    limits = load_limits(embodiment)
    require_paired_fingers(limits)
    capability = mint_capability(f"gated-genesis-{os.getpid()}")
    audit, receipts = open_records(
        records, capability["nonce"], os.environ.get("AISLE_TURN_EPOCH", "1")
    )
    gateway = LiveGateway(capability, limits, audit)
    verifier = DriverVerifier(capability, limits)
    raw_node = dora.Node

    def gated_node(*args: Any, **kwargs: Any) -> GatedNode:
        return GatedNode(
            raw_node(*args, **kwargs),
            gateway,
            verifier,
            receipts,
            settle_ticks=dora_genesis.RESET_SETTLE_TICKS,
        )

    dora.Node = gated_node
    dora_genesis.main()


if __name__ == "__main__":  # pragma: no cover
    main()
