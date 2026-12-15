"""The `actuation-gateway` across a process boundary (SPEC 460, ADR-75).

`actuation_gateway.py` is the gateway with an in-process fake driver. This
module carries the same gateway to a live dataflow, in front of the real
simulator bridge:

- `LiveGateway` wraps the unchanged `ActuationGateway`. It validates, clamps
  and audits exactly as the fixture does (THR-5, THR-7, THR-8) and, for each
  accepted request, hands back the signed command to put on the wire.
- `DriverVerifier` is the driver side (THR-6). It admits a command only when
  its envelope carries the live capability and binds the channel and the
  payload. Anything else is replaced by the last committed target, so a
  bridge that counts commands per turn sees the same count and no new
  motion. Joints and gripper share that one target, because a joint command
  carries the finger joints. Where both
  sides run in one process (`gated_genesis.py`) the verifier only ever sees
  what the gateway just signed, so its checks cannot fail there: they are
  evidence for THR-6 at the unit level only, and become a real boundary when
  the driver side moves to its own process.
- `FileAuditStream` puts the audit stream on disk, write-ahead (THR-8).

One physics step, one rate allowance. The bridge reads a turn's joint
command and its gripper command before a single step, and both move the
fingers. `LiveGateway` therefore limits every command of a turn against the
target of the previous step and commits the combined target when the turn
ends (`end_turn`).

Paired fingers move together. The bridge applies a gripper value to every
finger joint, so no gripper value leaves two differently placed fingers
where they are. A joint command that would place the fingers of a pair
differently is held as malformed, which keeps every hold an exact repeat of
the committed target.

Whether a participant can reach the process that holds the capability is a
question of operating-system confinement (residual path RES-1, #353);
nothing here establishes it. Pure and clock-injected (CON-5, CON-12).
"""

from __future__ import annotations

import hmac
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from aisle.harness.actuation_gateway import ActuationGateway, AuditStream, canonical, sha256
from aisle.nodes.budget_guard import GuardLimits, fingers_to_gripper, gripper_to_fingers

MIN_KEY_BYTES = 32
CHANNELS = ("joint_cmd", "gripper_cmd")
# largest spread between paired fingers, as a fraction of the gripper range
FINGER_TOLERANCE = 1e-6


def payload_hash(channel: str, values: Any) -> str:
    """THR-8: a digest of what is handed to the bridge on `channel`."""
    payload = np.asarray(values, dtype=np.float32).reshape(-1).tolist()
    return sha256({"channel": channel, "payload": payload})


def fingers_differ(joints: Any, limits: GuardLimits) -> bool:
    """Whether a full-length joint command places paired fingers apart."""
    q = np.asarray(joints, dtype=np.float32).reshape(-1)
    if q.shape[0] != len(limits.q_min) or q.shape[0] - limits.n_arm_dof < 2:
        return False
    open_pos = limits.q_max_arr[limits.n_arm_dof :]
    closed_pos = limits.q_min_arr[limits.n_arm_dof :]
    spread = np.ptp((open_pos - q[limits.n_arm_dof :]) / (open_pos - closed_pos))
    return not spread <= FINGER_TOLERANCE  # a non-finite finger counts as apart


def require_paired_fingers(limits: GuardLimits) -> None:
    """The finger joints of one gripper must share limits and home, or two
    equal requests could be limited to different positions."""
    n = limits.n_arm_dof
    for name in ("q_min", "q_max", "qdot_max", "fallback_qpos"):
        if len(set(getattr(limits, name)[n:])) > 1:
            raise SystemExit(
                f"the gated bridge needs identical finger limits; {name} differs "
                f"for {limits.embodiment!r}"
            )


def mint_capability(environment_id: str, *, key: bytes | None = None, epoch: int = 1) -> dict:
    """THR-4: a fresh key and epoch nonce for one controlled environment."""
    return {
        "environment_id": environment_id,
        "epoch": epoch,
        "nonce": secrets.token_hex(16),
        "key_hex": (key if key is not None else secrets.token_bytes(MIN_KEY_BYTES)).hex(),
    }


class FileAuditStream(AuditStream):
    """THR-8: append-only JSON lines, flushed before the gateway releases the
    command the row describes. A failed write reports False, which the
    gateway turns into a permanent stop (THR-7)."""

    def __init__(self, path: Path, *, launch: str | None = None):
        super().__init__()
        path = Path(path)
        # a bridge killed in mid-write leaves a line without its end; the
        # next launch must not continue that line
        torn = path.exists() and path.stat().st_size > 0 and path.read_bytes()[-1:] != b"\n"
        self._fh = path.open("a", encoding="utf-8")
        if torn:
            self._fh.write("\n")
        self._seq = 0
        self._launch = {} if launch is None else {"launch": launch}

    def write(self, row: dict) -> bool:
        """The file is the record: nothing is kept in memory but the next
        sequence number and the last stamp, so a long session does not grow.

        A relaunched bridge appends to the same file. `seq` and the stamp
        order hold within one launch; `launch` on every row says which."""
        try:
            stamp = row["monotonic_ns"]
            if stamp < self._last_ns:
                return False
            line = json.dumps(
                {**row, **self._launch, "seq": self._seq}, sort_keys=True, allow_nan=False
            )
            self._fh.write(line + "\n")
            self._fh.flush()
        except (KeyError, OSError, TypeError, ValueError):  # no stamp, closed, unserializable
            return False
        self._last_ns = stamp
        self._seq += 1
        return True

    def close(self) -> None:
        self._fh.close()


class _Outbox:
    """Stands where the fixture's driver stands: instead of applying the
    signed command it keeps it for the node to put on the wire."""

    def __init__(self) -> None:
        self.command: dict | None = None
        self._sent = 0

    def rearm(self, capability: Any) -> None:
        self.command = None

    def submit(self, command: dict, now_ns: int) -> dict:
        self.command = command
        self._sent += 1
        return {
            "receipt_id": f"sent-{self._sent}",
            "correlation_id": command["correlation_id"],
            "now_ns": now_ns,
            "transport": "dataflow",
        }

    def take(self) -> dict | None:
        command, self.command = self.command, None
        return command


@dataclass(frozen=True)
class SignedCommand:
    """What the gateway releases: the payload for the bridge's ordinary input
    and the signed envelope the driver side verifies."""

    values: np.ndarray
    envelope: str


class LiveGateway:
    """THR-4 / THR-5: the gateway side of a live dataflow. Holds the only
    signing key in the graph and signs nothing it did not validate itself."""

    def __init__(self, capability: dict, limits: GuardLimits, audit: AuditStream):
        self.limits = limits
        self._outbox = _Outbox()
        self.gateway = ActuationGateway(
            key=bytes.fromhex(capability["key_hex"]),
            limits=limits,
            environment_id=capability["environment_id"],
            audit=audit,
            driver=self._outbox,
            epoch=capability["epoch"],
            nonce=capability["nonce"],
        )
        self.on_reset()

    def on_reset(self) -> None:
        """An episode boundary re-references the clamp to home, as the budget
        guard does; the robot is at home after a reset."""
        home = np.asarray(self.limits.fallback_qpos, dtype=np.float32)
        self._base: tuple[np.ndarray, float] = (home, 0.0)
        self._turn = self._base

    def end_turn(self) -> None:
        """The bridge stepped physics: what this turn released is now the
        target the next turn's commands are limited against."""
        self._base = self._turn

    def reference(self) -> tuple[np.ndarray, float]:
        """The target the rate limit is measured from."""
        return self._base[0].copy(), self._base[1]

    def turn_target(self) -> tuple[np.ndarray, float]:
        """What this turn has released so far; pass it to `retract`."""
        return self._turn

    def retract(self, target: tuple[np.ndarray, float]) -> None:
        """A released command was not applied after all (the driver side
        refused it or could not record it): it must not become the next
        rate reference."""
        self._turn = target

    def submit(
        self,
        channel: str,
        values: Any,
        *,
        sim_time_ns: Any,
        now_ns: int,
        source: str = "dataflow",
    ) -> tuple[dict, SignedCommand | None]:
        """One request in, at most one signed command out. A refused, held or
        stopped request yields no command (THR-7).

        `clamp_delta` is the largest change the gateway made to the request.
        The guard sends the gripper value as float32 and rate-limits it in
        float64, so re-clamping its own output can move it by a rounding
        error; the delta lets a reader tell that from a real clamp."""
        try:
            data = np.asarray(values, dtype=np.float32).reshape(-1).tolist()
        except (TypeError, ValueError):
            data = None
        request = {"channel": channel, "data": data, "sim_time_ns": sim_time_ns}
        if channel == "gripper_cmd" and data is not None and len(data) != 1:
            # the delegated validator reads element zero only: a gripper
            # request is one value or it is malformed (THR-7)
            request = {**request, "data": None, "rejected_length": len(data)}
        elif channel == "joint_cmd" and data is not None and fingers_differ(data, self.limits):
            request = {**request, "data": None, "rejected": "fingers_differ"}
        # every command of a turn is limited against the previous step's target
        self.gateway.last_safe, self.gateway.last_gripper = self._base[0].copy(), self._base[1]
        result = self.gateway.request(request, now_ns=now_ns, source=source)
        command = self._outbox.take()
        if command is None:
            return result, None
        if self.gateway.teardown:
            # THR-7 / THR-8: the gateway could not record its own receipt for
            # this command, so this command is not released either
            return {**result, "decision": "stop", "reason": "audit_sink_failure"}, None
        if channel == "joint_cmd":
            signed = payload = np.asarray(command["joints"], dtype=np.float32)
            # the fingers are the gripper: one target carries both
            target = (payload, fingers_to_gripper(payload, self.limits))
        else:
            signed = np.array([command["gripper"]])
            payload = signed.astype(np.float32)
            joints = self._turn[0].copy()
            joints[self.limits.n_arm_dof :] = gripper_to_fingers(command["gripper"], self.limits)
            target = (joints, command["gripper"])
        delta = float(np.max(np.abs(signed - np.asarray(data, dtype=np.float64))))
        result = {**result, "clamp_delta": delta}
        # THR-8: the gateway's own rows hash the joint array only, so the
        # value actually released on this channel is recorded here
        if not self.gateway._audit(
            {
                "monotonic_ns": now_ns,
                "correlation_id": result["correlation_id"],
                "source": source,
                "decision": "released",
                "reason": channel,
                "clamp_delta": delta,
                "payload_hash": payload_hash(channel, payload),
            }
        ):
            return {**result, "decision": "stop", "reason": "audit_sink_failure"}, None
        self._turn = target
        return result, SignedCommand(payload, self._seal(channel, command))

    def _seal(self, channel: str, command: dict) -> str:
        """THR-6: the gateway's command carries both the joint array and the
        gripper value, so the channel it was authorised for is signed too."""
        body = {"channel": channel, "command": command}
        mac = hmac.new(self.gateway.key, canonical(body), "sha256").hexdigest()
        return json.dumps({**body, "mac": mac}, sort_keys=True)

    def note_arrival(
        self, channel: str, values: Any, *, arrival: int, now_ns: int, source: str
    ) -> bool:
        """THR-8: a request is on record when it arrives, whether or not the
        bridge later forwards it to the simulator. `arrival` numbers it."""
        try:
            data = np.asarray(values, dtype=np.float32).reshape(-1).tolist()
        except (TypeError, ValueError):
            data = None
        return self.gateway._audit(
            {
                "monotonic_ns": now_ns,
                "correlation_id": None,
                "source": source,
                "decision": "arrival",
                "reason": channel,
                "arrival": arrival,
                "pre_hash": sha256(data),
            }
        )

    def stop(self) -> None:
        """THR-7 / THR-8: evidence that cannot be recorded ends the session;
        every later request is stopped."""
        self.gateway.teardown = True


def _sequence(correlation_id: Any) -> int | None:
    tail = str(correlation_id).rpartition("-")[2]
    return int(tail) if tail.isdigit() else None


class DriverVerifier:
    """THR-6 / THR-7: the driver side. One decision per incoming command;
    the returned values are always safe to apply.

    It keeps ONE committed target for the whole arm. A joint command carries
    the finger joints and a gripper command moves them, so the hold for
    either channel is derived from the same target: holding a joint request
    never reopens a gripper that an admitted gripper command just closed."""

    def __init__(self, capability: dict, limits: GuardLimits):
        self._key = bytes.fromhex(capability["key_hex"])
        self._environment_id = capability["environment_id"]
        self._epoch = capability["epoch"]
        self._nonce = capability["nonce"]
        self._limits = limits
        self._home = np.asarray(limits.fallback_qpos, dtype=np.float32).copy()
        self._last_seq: dict[str, int] = {}
        self.on_reset()

    def on_reset(self) -> None:
        """THR-7: nothing held before a reset is reused after it."""
        self._joints = self._home.copy()
        self._gripper = 0.0

    def hold(self, channel: str) -> np.ndarray:
        """The command the driver side applies when it will not move."""
        if channel == "joint_cmd":
            return self._joints.copy()
        # the bridge rejects a gripper value outside [0, 1] outright
        return np.clip(np.array([self._gripper], dtype=np.float32), 0.0, 1.0)

    def snapshot(self) -> tuple[np.ndarray, float]:
        return self._joints.copy(), self._gripper

    def restore(self, state: tuple[np.ndarray, float]) -> None:
        """Undo an admission whose receipt could not be recorded (THR-8)."""
        self._joints, self._gripper = state[0].copy(), state[1]

    def _commit(self, channel: str, payload: np.ndarray) -> None:
        if channel == "joint_cmd":
            self._joints = payload.copy()
            self._gripper = fingers_to_gripper(payload, self._limits)
            return
        self._gripper = float(payload[0])
        joints = self._joints.copy()
        joints[self._limits.n_arm_dof :] = gripper_to_fingers(self._gripper, self._limits)
        self._joints = joints

    def _mac(self, body: dict) -> str:
        return hmac.new(self._key, canonical(body), "sha256").hexdigest()

    def _reason(self, channel: str, values: np.ndarray, envelope: Any) -> tuple[str, dict]:
        try:
            wire = json.loads(envelope) if isinstance(envelope, str) else None
        except ValueError:
            wire = None
        command = wire.get("command") if isinstance(wire, dict) else None
        if (
            not isinstance(command, dict)
            or not isinstance(wire.get("mac"), str)
            or not isinstance(command.get("mac"), str)
        ):
            return "unauthenticated", {}
        sealed = {"channel": wire.get("channel"), "command": command}
        inner = {k: v for k, v in command.items() if k != "mac"}
        if not hmac.compare_digest(wire["mac"], self._mac(sealed)) or not hmac.compare_digest(
            command["mac"], self._mac(inner)
        ):
            return "bad_signature", command
        if wire.get("channel") != channel:
            return "wrong_channel", command
        if command.get("epoch") != self._epoch:
            return "stale_or_replayed_epoch", command
        if command.get("environment_id") != self._environment_id:
            return "wrong_environment", command
        if command.get("nonce") != self._nonce:
            return "wrong_epoch_nonce", command
        signed = (
            np.asarray(command["joints"], dtype=np.float32)
            if channel == "joint_cmd"
            else np.array([command["gripper"]], dtype=np.float32)
        )
        if signed.shape != values.shape or not np.array_equal(signed, values):
            return "payload_mismatch", command
        seq = _sequence(command.get("correlation_id"))
        if seq is None or seq <= self._last_seq.get(channel, 0):
            return "replayed_command", command
        self._last_seq[channel] = seq
        return "ok", command

    def admit(
        self, channel: str, values: Any, envelope: Any, now_ns: int
    ) -> tuple[np.ndarray, dict]:
        """Return the values to apply and the receipt or rejection row."""
        row = {"monotonic_ns": now_ns, "channel": channel}
        if channel not in CHANNELS:
            # no capability exists for this channel: the only safe value is zero
            size = np.asarray(values).reshape(-1).shape[0]
            return np.zeros(size, dtype=np.float32), {
                **row,
                "decision": "driver_rejected",
                "reason": "unknown_channel",
                "correlation_id": None,
            }
        try:
            payload = np.asarray(values, dtype=np.float32).reshape(-1)
            reason, command = self._reason(channel, payload, envelope)
        except (KeyError, TypeError, ValueError):
            reason, command = "bad_signature", {}
        row["correlation_id"] = command.get("correlation_id")
        if reason != "ok":
            return self.hold(channel), {**row, "decision": "driver_rejected", "reason": reason}
        self._commit(channel, payload)
        receipt = {**row, "decision": "receipt", "reason": "ok"}
        return payload, {**receipt, "payload_hash": payload_hash(channel, payload)}
