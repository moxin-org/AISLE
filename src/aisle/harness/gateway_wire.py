"""The `actuation-gateway` across a process boundary (SPEC 460, ADR-75).

`actuation_gateway.py` is the gateway with an in-process fake driver. This
module carries the same gateway to a live dataflow, in front of the real
simulator bridge:

- `LiveGateway` wraps the unchanged `ActuationGateway`. It validates, clamps
  and audits exactly as the fixture does (THR-5, THR-7, THR-8) and, for each
  accepted request, hands back the signed command to put on the wire.
- `DriverVerifier` is the driver side (THR-6). It admits a command only when
  its envelope carries the live capability and binds the payload. Anything
  else is replaced by the last authenticated command, so a bridge that
  counts commands per turn sees the same count and no new motion. Where both
  sides run in one process (`gated_genesis.py`) the verifier only ever sees
  what the gateway just signed, so its checks cannot fail there: they are
  evidence for THR-6 at the unit level only, and become a real boundary when
  the driver side moves to its own process.
- `FileAuditStream` puts the audit stream on disk, write-ahead (THR-8).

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

from aisle.harness.actuation_gateway import ActuationGateway, AuditStream, canonical
from aisle.nodes.budget_guard import GuardLimits, fingers_to_gripper, gripper_to_fingers

MIN_KEY_BYTES = 32
CHANNELS = ("joint_cmd", "gripper_cmd")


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

    def __init__(self, path: Path):
        super().__init__()
        self._fh = Path(path).open("a", encoding="utf-8")

    def write(self, row: dict) -> bool:
        try:
            if not super().write(row):
                return False
            line = json.dumps(self.rows[-1], sort_keys=True, allow_nan=False)
            self._fh.write(line + "\n")
            self._fh.flush()
        except (OSError, ValueError):  # closed file, non-monotonic stamp, non-finite value
            return False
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
        result = self.gateway.request(request, now_ns=now_ns, source=source)
        command = self._outbox.take()
        if command is None:
            return result, None
        joints = np.asarray(command["joints"], dtype=np.float32)
        signed = joints if channel == "joint_cmd" else np.array([command["gripper"]])
        delta = float(np.max(np.abs(signed - np.asarray(data, dtype=np.float64))))
        result = {**result, "clamp_delta": delta}
        if result["decision"] == "clamp" and not self.gateway._audit(
            {
                "monotonic_ns": now_ns,
                "correlation_id": result["correlation_id"],
                "source": source,
                "decision": "clamp_detail",
                "reason": channel,
                "clamp_delta": delta,
            }
        ):
            return {**result, "decision": "stop", "reason": "audit_sink_failure"}, None
        if channel == "joint_cmd":
            # the fingers are the gripper: keep both rate references in step,
            # as the budget guard does, so the two clamps stay identical
            self.gateway.last_gripper = fingers_to_gripper(joints, self.limits)
            payload = joints
        else:
            synced = joints.copy()
            synced[self.limits.n_arm_dof :] = gripper_to_fingers(command["gripper"], self.limits)
            self.gateway.last_safe = synced
            payload = np.array([command["gripper"]], dtype=np.float32)
        return result, SignedCommand(payload, json.dumps(command, sort_keys=True))

    def stop(self) -> None:
        """THR-7 / THR-8: evidence that cannot be recorded ends the session;
        every later request is stopped."""
        self.gateway.teardown = True

    def on_reset(self) -> None:
        """An episode boundary re-references the clamp to home, as the budget
        guard does; the robot is at home after a reset."""
        self.gateway.last_safe = np.asarray(self.limits.fallback_qpos, dtype=np.float32)
        self.gateway.last_gripper = 0.0


def _sequence(correlation_id: Any) -> int | None:
    tail = str(correlation_id).rpartition("-")[2]
    return int(tail) if tail.isdigit() else None


class DriverVerifier:
    """THR-6 / THR-7: the driver side. One decision per incoming command;
    the returned values are always safe to apply."""

    def __init__(self, capability: dict, *, home: np.ndarray):
        self._key = bytes.fromhex(capability["key_hex"])
        self._environment_id = capability["environment_id"]
        self._epoch = capability["epoch"]
        self._nonce = capability["nonce"]
        self._home = np.asarray(home, dtype=np.float32).copy()
        self._last_seq: dict[str, int] = {}
        self.on_reset()

    def on_reset(self) -> None:
        """THR-7: nothing held before a reset is reused after it."""
        self._held = {
            "joint_cmd": self._home.copy(),
            "gripper_cmd": np.zeros(1, dtype=np.float32),
        }

    def hold(self, channel: str) -> np.ndarray:
        """The command the driver side applies when it will not move."""
        return self._held[channel].copy()

    def restore(self, channel: str, values: np.ndarray) -> None:
        """Undo an admission whose receipt could not be recorded (THR-8)."""
        self._held[channel] = np.asarray(values, dtype=np.float32).copy()

    def _reason(self, channel: str, values: np.ndarray, envelope: Any) -> tuple[str, dict]:
        try:
            command = json.loads(envelope) if isinstance(envelope, str) else None
        except ValueError:
            command = None
        if not isinstance(command, dict) or not isinstance(command.get("mac"), str):
            return "unauthenticated", {}
        body = {k: v for k, v in command.items() if k != "mac"}
        expected = hmac.new(self._key, canonical(body), "sha256").hexdigest()
        if not hmac.compare_digest(command["mac"], expected):
            return "bad_signature", command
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
            return self._held[channel].copy(), {
                **row,
                "decision": "driver_rejected",
                "reason": reason,
            }
        self._held[channel] = payload.copy()
        return payload, {**row, "decision": "receipt", "reason": "ok"}
