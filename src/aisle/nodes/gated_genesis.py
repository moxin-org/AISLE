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
and gives the bridge the home hold. No receipt is written. The gateway still
checks each of those commands, because `budget-guard` advances its rate
reference on them: with the two references equal when the settle ends, a
guard-safe stream passes unchanged, as it does without the gateway. The
first target the simulator then receives can be several allowances from
home, in either graph; the wrapper records that step
(`step_over_allowance`). An input the bridge never reads is recorded as
`not_forwarded` when the turn closes.

Fingers that stand apart. The bridge applies a gripper value to every finger
joint, so once a joint command has placed the fingers of a gripper
differently, no gripper value describes the target or holds it still. For a
turn that opens in that state the wrapper keeps `gripper_cmd` from the
bridge: it holds the turn's commit until the turn's inputs are complete,
takes `gripper_cmd` out of the commit's counts, and hands the bridge one
joint command that carries the fingers (the turn's own, or one it adds when
the turn has none). That one command gets one receipt, which names every
request it carried. Turns that open with the fingers together, which is
every turn of the expert graph, pass through as before.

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
`not_forwarded` and get no receipt. In a turn that opens with the fingers
apart the wrapper, not the bridge, closes the turn for `gripper_cmd`: it
checks that command's turn stamp and sequence number itself. A malformed
command that the bridge alone would reject loudly is held or clamped here
instead, and shows in the audit file. The
staleness reference is the newest simulation time seen on any input, not an
independent clock.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa

from aisle.harness.gateway_wire import (
    CHANNELS,
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    payload_hash,
    step_ratio,
)
from aisle.turns import ProtocolError, require_turn_stamp

AUDIT_NAME = "actuation-audit.jsonl"
RECEIPTS_NAME = "actuation-receipts.jsonl"
ACTUATION_INPUTS = (*CHANNELS, "base_cmd")
TURN_INPUTS = (*ACTUATION_INPUTS, "reset")
# a step this much over one rate allowance is recorded; the slack is for
# float32 rounding in the clamp
STEP_SLACK = 1.001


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

    def __init__(self, resolve: Any, request: tuple | None = None):
        self._resolve = resolve
        self._values: np.ndarray | None = None
        self.request = request  # (values, stamp, arrival) of a gateway request

    def decided(self, values: np.ndarray) -> None:
        """The request was decided as part of another command."""
        self._values = values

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
        self._fold = False  # this turn opened with the fingers apart
        self._commit: dict | None = None
        self._seen: dict[str, int] = {}
        self._withheld: list[dict] = []
        self._fold_closed = False  # the folded turn's commit went to the bridge
        self._applied = self._verifier.snapshot()[0]
        self._receipted = False
        self._ahead = False  # the rate reference ran ahead of the applied target
        self._by_gripper = False  # an applied gripper request set the fingers
        self._unrecorded = False  # a receipts row could not be written

    def send_output(self, output_id: Any, *args: Any, **kwargs: Any) -> Any:
        if output_id == "sim_turn":
            self._close_turn()
        return self._raw.send_output(output_id, *args, **kwargs)

    # No `__getattr__`: any other way of reading events from the real node
    # would go around the gateway, so it fails instead of being delegated.

    def __iter__(self):
        # the bridge closes its last turn without opening another, so what
        # it left unread is recorded when the stream ends
        try:
            for event in self._raw:
                yield from self.route(self.admit(event))
        except BaseException:
            # the stream ended on an error: that error is the one to report,
            # not a record that could not be written on the way out
            with contextlib.suppress(RuntimeError):
                self._flush_unread()
            raise
        self._flush_unread()

    def _record(self, row: dict) -> bool:
        ok = self._receipts.write({"monotonic_ns": self._now_ns, **row})
        if not ok and not self._unrecorded:
            # THR-7 / THR-8: no record, no further motion. The stop is put on
            # record in the audit file now: the row lost here may belong to
            # the session's last step, after which no request arrives
            self._unrecorded = True
            if not self._gateway.stop(now_ns=self._now_ns, reason="receipt_sink_failure"):
                raise RuntimeError(
                    "neither gateway record can be written; the bridge stops (THR-8)"
                )
        return ok

    def _close_turn(self) -> None:
        """The bridge opens the next turn: whatever it did not read was
        superseded or discarded, and a turn without a reset stepped physics
        once, which is one tick of the post-reset settle."""
        self._flush_unread()
        self._gateway.end_turn()
        self._note_step()
        if not self._reset_in_turn and self._settle_left > 0:
            self._settle_left -= 1
        self._reset_in_turn = False
        self._shutdown = False
        # while the arm settles the bridge drops everything it reads, so
        # there is nothing to keep from it. What counts is the target the
        # bridge holds; an applied joint command put the reference there too
        self._fold = not self.settling and self._verifier.fingers_apart
        self._commit, self._seen, self._withheld, self._fold_closed = None, {}, [], False

    def _note_step(self) -> None:
        """THR-8: the step from the last applied target to this one, when it
        is more than one rate allowance. The gateway limits against the
        guard's reference, which runs ahead of the applied target while the
        bridge drops commands after a reset, until the commands that are
        applied have caught up. With the two equal before the turn, such a
        step means the limit was not kept."""
        target = self._verifier.snapshot()[0]
        if self._receipted:
            ratio = step_ratio(
                self._applied, target, self._gateway.limits, gripper=self._by_gripper
            )
            if ratio > STEP_SLACK:
                self._record(
                    {
                        "channel": None,
                        "decision": "step_over_allowance",
                        "reason": "after_reset" if self._ahead else "in_episode",
                        "allowances": round(ratio, 3),
                        "fingers": "gripper_cmd" if self._by_gripper else "joint_cmd",
                    }
                )
        self._ahead = not np.array_equal(self._gateway.reference()[0], target)
        self._applied, self._receipted, self._by_gripper = target, False, False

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

    def route(self, event: Any) -> list:
        """What the bridge is given for one admitted event. In a turn that
        opened with the fingers apart, `gripper_cmd` is kept from the bridge
        and the commit waits until the turn's inputs are complete."""
        topic = event.get("id") if event.get("type") == "INPUT" else None
        if not self._fold or topic not in (*TURN_INPUTS, "turn_commit"):
            return [event]
        out = []
        if self._fold_closed:
            # the bridge's own turn would refuse this; it cannot see a
            # gripper command the wrapper keeps from it
            raise ProtocolError(f"{topic} arrived after the turn's commit was complete")
        if topic == "turn_commit":
            if self._commit is not None:
                raise ProtocolError("duplicate turn_commit")
            self._commit = event
        else:
            self._seen[topic] = self._seen.get(topic, 0) + 1
            if topic == "gripper_cmd":
                self._withheld.append(event)
            else:
                out.append(event)
        return out + self._commit_folded()

    def _commit_folded(self) -> list:
        """Close the turn for the bridge once its inputs are complete: the
        commit no longer counts `gripper_cmd`, and when the turn has no
        joint command the newest gripper command becomes one."""
        if self._commit is None:
            return []
        metadata = self._commit.get("metadata") or {}
        names, counts = metadata.get("expected_inputs"), metadata.get("expected_counts")
        if not isinstance(names, list) or not isinstance(counts, list) or len(names) != len(counts):
            raise ProtocolError("turn_commit inputs/counts must be equal-length lists")
        if (
            any(name not in TURN_INPUTS for name in names)
            or names != sorted(set(names))
            or any(isinstance(c, bool) or not isinstance(c, int) or c < 0 for c in counts)
        ):
            raise ProtocolError("turn_commit input closure is malformed")
        expected = dict(zip(names, counts, strict=True))
        if any(self._seen.get(name, 0) > expected.get(name, 0) for name in self._seen):
            raise ProtocolError(f"turn_commit does not cover received inputs: {self._seen}")
        if any(self._seen.get(name, 0) != count for name, count in expected.items()):
            return []  # the turn is still waiting for inputs
        out = []
        stamp = require_turn_stamp(metadata, context="turn_commit")
        seqs = []
        for event in self._withheld:
            meta = event.get("metadata") or {}
            if require_turn_stamp(meta, context="gripper_cmd") != stamp:
                raise ProtocolError("gripper_cmd does not belong to the open turn")
            env_id = meta.get("env_id")
            # as `BridgeTurn`: an integer and no coercion, so 0.0 is refused
            if env_id is not None and (type(env_id) is not int or env_id != 0):
                raise ProtocolError(f"gripper_cmd env_id {env_id!r} outside [0, 1)")
            seq = meta.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1 or seq in seqs:
                raise ProtocolError(f"gripper_cmd seq {seq!r} is missing or repeated")
            seqs.append(seq)
        expected.pop("gripper_cmd", None)
        if self._withheld:
            newest = self._withheld[seqs.index(max(seqs))]
            self._withheld = [newest]
            if not self._seen.get("joint_cmd"):
                out.append(
                    {
                        **newest,
                        "id": "joint_cmd",
                        "value": Deferred(lambda: self._decide({})),
                        "metadata": dict(newest.get("metadata") or {}),
                    }
                )
                expected["joint_cmd"] = 1
        ordered = sorted(expected)
        closing = {
            **metadata,
            "expected_inputs": ordered,
            "expected_counts": [expected[name] for name in ordered],
        }
        commit, self._commit, self._seen, self._fold_closed = self._commit, None, {}, True
        return [*out, {**commit, "metadata": closing}]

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
        request = (values, stamp, arrival)
        value = Deferred(lambda: self._decide({topic: request}), request)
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
        self._applied, self._receipted, self._ahead = self._verifier.snapshot()[0], False, False
        self._by_gripper = False
        # THR-8: the boundary is on record, so a reader can tell a stale
        # command limited just after a reset from a clamp inside an episode
        self._record({"channel": None, "decision": "reset", "reason": "ok"})
        return raw.to_numpy(zero_copy_only=False)

    def _hold(self, topic: str, request: dict) -> np.ndarray:
        """The command that moves nothing. The bridge puts every finger at a
        gripper hold's one value, so fingers this turn's joint command set
        apart become a pair again, on both sides. That changes the target
        the joint command's receipt describes, so the hold is recorded with
        its own hash against the request it answers (THR-8)."""
        value = self._verifier.hold(topic)
        if topic == "gripper_cmd":
            if self._verifier.fingers_apart:
                self._record(
                    {
                        **request,
                        "channel": topic,
                        "decision": "hold_applied",
                        "reason": "fingers_paired",
                        "payload_hash": payload_hash(topic, value),
                    }
                )
            self._verifier.pair(float(value[0]))
            self._gateway.pair(float(value[0]))
        return value

    def _decide(self, requests: dict[str, tuple]) -> np.ndarray:
        """Called when the bridge reads the surviving command of a turn.
        `requests` maps a channel to (values, stamp, arrival). It holds one
        request, except in a turn that opened with the fingers apart: there
        the bridge reads one joint command, which also stands for the
        gripper command kept from it."""
        folded = bool(self._withheld)
        for event in self._withheld:
            requests = {**requests, "gripper_cmd": event["value"].request}
            event["value"].decided(np.asarray(event["value"].request[0]))
        self._withheld = []
        wire = "joint_cmd" if folded else next(iter(requests))
        arrivals = {channel: request[2] for channel, request in requests.items()}
        unapplied = (
            "bridge_shutdown" if self._shutdown else "reset_settling" if self.settling else None
        )
        if unapplied:
            # the bridge reads this command and never applies it (it exits
            # before stepping, or drops it while the arm settles at home):
            # nothing reaches the simulator, so nothing is signed or receipted
            for channel, (values, stamp, arrival) in requests.items():
                if unapplied == "reset_settling":
                    # checked as the guard checked it, so the two rate
                    # references agree when the settle ends
                    self._gateway.submit(
                        channel,
                        values,
                        sim_time_ns=stamp,
                        now_ns=self._now_ns,
                        source=self._source(channel, arrival),
                        forward=False,
                    )
                self._record(
                    {
                        "channel": channel,
                        "decision": "not_forwarded",
                        "reason": unapplied,
                        "arrival": arrival,
                    }
                )
            return self._verifier.hold(wire)
        committed, released = self._verifier.snapshot(), self._gateway.turn_target()
        answered: dict = {}
        if folded:
            command = self._gateway.submit_folded(
                {
                    channel: (values, stamp, self._source(channel, arrival))
                    for channel, (values, stamp, arrival) in requests.items()
                },
                now_ns=self._now_ns,
            )
        else:
            values, stamp, arrival = requests[wire]
            result, command = self._gateway.submit(
                wire,
                values,
                sim_time_ns=stamp,
                now_ns=self._now_ns,
                source=self._source(wire, arrival),
            )
            answered = {"correlation_id": result.get("correlation_id")}
        # a hold answers the request the bridge is reading (folded turns
        # hold a joint command, which is never recorded as a hold)
        answered = {**answered, "arrival": arrivals.get(wire)}
        if command is None:
            return self._hold(wire, answered)
        applied, row = self._verifier.admit(wire, command.values, command.envelope, self._now_ns)
        first = command.parts[0]
        # THR-8: one bridge command, one row, in one write. A folded command
        # names every request it carries
        carried = {"correlation_id": first[1], "arrival": arrivals[first[0]]}
        if folded:
            carried = {
                **carried,
                "folded": True,
                "requests": [
                    {"channel": channel, "correlation_id": cid, "arrival": arrivals[channel]}
                    for channel, cid in command.parts
                ],
            }
        recorded = self._record({**row, **carried})
        if row["decision"] != "receipt" or not recorded:
            # refused by the driver side, or the receipt could not be
            # recorded: do not move, and do not count the command as applied
            self._verifier.restore(committed)
            self._gateway.retract(released)
            return self._hold(wire, answered)
        self._receipted = True
        self._by_gripper = self._by_gripper or any(c == "gripper_cmd" for c, _ in command.parts)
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
