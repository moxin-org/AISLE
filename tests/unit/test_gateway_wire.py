"""The `actuation-gateway` in front of a live bridge (SPEC 460, ADR-75,
issue #682): the gateway side signs what it validated, the driver side
admits only that, and everything else holds.

Evidence kind: unit. No dora, no simulator."""

from __future__ import annotations

import json

import numpy as np
import pytest

from aisle.harness.actuation_gateway import AuditStream
from aisle.harness.gateway_wire import (
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    mint_capability,
)
from aisle.nodes.budget_guard import (
    clamp_gripper_cmd,
    clamp_joint_cmd,
    fingers_to_gripper,
    gripper_to_fingers,
    load_limits,
)

pytestmark = pytest.mark.unit

LIMITS = load_limits("franka")
HOME = np.asarray(LIMITS.fallback_qpos, dtype=np.float32)
NOW = 1_000_000_000
ROUNDING = 1e-6


def _pair(tmp_path, capability=None):
    capability = capability or mint_capability("env-test", key=b"k" * 32)
    gateway = LiveGateway(capability, LIMITS, FileAuditStream(tmp_path / "audit.jsonl"))
    driver = DriverVerifier(capability, LIMITS)
    return gateway, driver


def _step(q: np.ndarray, delta: float = 0.001) -> np.ndarray:
    out = q.copy()
    out[0] += delta
    return out


def test_a_validated_command_is_admitted_unchanged(tmp_path):
    """THR-4 / THR-6: the gateway signs the command it validated and the
    driver side applies exactly that payload, with one receipt."""
    gateway, driver = _pair(tmp_path)
    target = _step(HOME)
    result, command = gateway.submit("joint_cmd", target, sim_time_ns=NOW, now_ns=NOW)
    assert result["decision"] == "pass" and command is not None
    applied, row = driver.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["decision"] == "receipt"
    np.testing.assert_array_equal(applied, target)


def test_an_unsigned_command_holds_the_last_authenticated_one(tmp_path):
    """THR-6: traffic that bypasses the gateway carries no capability; the
    driver side replaces it with the last authenticated command instead of
    dropping it, so the bridge's per-turn command count is unchanged."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    last_ok, _ = driver.admit("joint_cmd", command.values, command.envelope, NOW)
    rogue = _step(HOME, 0.5)
    applied, row = driver.admit("joint_cmd", rogue, None, NOW + 1)
    assert (row["decision"], row["reason"]) == ("driver_rejected", "unauthenticated")
    np.testing.assert_array_equal(applied, last_ok)


def test_before_any_authenticated_command_the_hold_is_home(tmp_path):
    """THR-7: with nothing authenticated yet, the only command the driver
    side will apply is the embodiment's fallback pose."""
    _, driver = _pair(tmp_path)
    applied, row = driver.admit("joint_cmd", _step(HOME, 0.5), None, NOW)
    assert row["decision"] == "driver_rejected"
    np.testing.assert_array_equal(applied, HOME)
    applied_g, row_g = driver.admit("gripper_cmd", np.array([1.0], dtype=np.float32), None, NOW)
    assert row_g["decision"] == "driver_rejected"
    assert applied_g.tolist() == [0.0]


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda c: {**c, "mac": "0" * 64}, "bad_signature"),
        (lambda c: {**c, "command": {**c["command"], "mac": "0" * 64}}, "bad_signature"),
        (
            lambda c: {**c, "command": {**c["command"], "joints": [0.0] * 9}},
            "bad_signature",
        ),
        (lambda c: {**c, "channel": "gripper_cmd"}, "bad_signature"),
        (lambda c: {k: v for k, v in c.items() if k != "mac"}, "unauthenticated"),
        (lambda c: c["command"], "unauthenticated"),
    ],
)
def test_a_tampered_envelope_is_rejected(tmp_path, mutate, reason):
    """THR-6: a forged or altered capability does not authenticate."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    forged = json.dumps(mutate(json.loads(command.envelope)))
    _, row = driver.admit("joint_cmd", command.values, forged, NOW)
    assert (row["decision"], row["reason"]) == ("driver_rejected", reason)


def test_a_valid_envelope_cannot_carry_a_different_payload(tmp_path):
    """THR-6: the signature binds the values; a participant cannot attach a
    captured envelope to its own command."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    _, row = driver.admit("joint_cmd", _step(HOME, 0.3), command.envelope, NOW)
    assert (row["decision"], row["reason"]) == ("driver_rejected", "payload_mismatch")


def test_a_replayed_command_is_rejected(tmp_path):
    """THR-6: each signed command is admitted once per channel."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    driver.admit("joint_cmd", command.values, command.envelope, NOW)
    _, row = driver.admit("joint_cmd", command.values, command.envelope, NOW + 1)
    assert (row["decision"], row["reason"]) == ("driver_rejected", "replayed_command")


def test_channels_do_not_share_a_replay_counter(tmp_path):
    """THR-6: joint and gripper commands travel on separate dora inputs and
    may arrive in either order; a later-signed gripper command arriving first
    must not make the earlier joint command a replay."""
    gateway, driver = _pair(tmp_path)
    _, joint = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    _, grip = gateway.submit(
        "gripper_cmd", np.array([0.01], dtype=np.float32), sim_time_ns=NOW, now_ns=NOW
    )
    _, row_g = driver.admit("gripper_cmd", grip.values, grip.envelope, NOW)
    _, row_j = driver.admit("joint_cmd", joint.values, joint.envelope, NOW)
    assert row_g["decision"] == row_j["decision"] == "receipt"


def test_another_environment_or_epoch_does_not_authenticate(tmp_path):
    """THR-6: a command minted for another environment or a stale epoch is
    rejected even when its signature is valid under the shared key."""
    capability = mint_capability("env-a", key=b"k" * 32)
    gateway, _ = _pair(tmp_path, capability)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    other_env = DriverVerifier({**capability, "environment_id": "env-b"}, LIMITS)
    _, row = other_env.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["reason"] == "wrong_environment"
    later_epoch = DriverVerifier({**capability, "epoch": capability["epoch"] + 1}, LIMITS)
    _, row = later_epoch.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["reason"] == "stale_or_replayed_epoch"


def test_the_gateway_reclamps_and_never_trusts_the_request(tmp_path):
    """THR-5: an out-of-limit request is clamped by the gateway's own guard
    logic before signing; the driver side admits the clamped command."""
    gateway, driver = _pair(tmp_path)
    wild = HOME.copy()
    wild[0] += 2.0
    result, command = gateway.submit("joint_cmd", wild, sim_time_ns=NOW, now_ns=NOW)
    assert result["decision"] == "clamp" and result["clamp_delta"] > 0.1
    expected, _ = clamp_joint_cmd(wild, HOME, LIMITS, False)
    applied, row = driver.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["decision"] == "receipt"
    np.testing.assert_array_equal(applied, expected)


@pytest.mark.parametrize(
    ("values", "stamp", "reason"),
    [
        (np.zeros(3, dtype=np.float32), NOW, "malformed_request"),
        (None, None, "missing_stamp"),
        (None, NOW - 10_000_000_000, "stale_stamp"),
    ],
)
def test_abnormal_requests_produce_no_command(tmp_path, values, stamp, reason):
    """THR-7: malformed payloads and missing or stale stamps fail closed;
    nothing is signed, so nothing can be admitted."""
    gateway, _ = _pair(tmp_path)
    values = _step(HOME) if values is None else values
    result, command = gateway.submit("joint_cmd", values, sim_time_ns=stamp, now_ns=NOW)
    assert command is None
    assert result["reason"] == reason and result["decision"] in ("refuse", "hold")


def test_an_audit_sink_failure_stops_every_later_command(tmp_path):
    """THR-7 / THR-8: when the audit file cannot be written the gateway signs
    nothing, then and afterwards."""
    capability = mint_capability("env-test", key=b"k" * 32)
    audit = FileAuditStream(tmp_path / "audit.jsonl")
    gateway = LiveGateway(capability, LIMITS, audit)
    audit.close()
    result, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    assert command is None and result["decision"] == "stop"
    result, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    assert command is None and result["reason"] == "controller_teardown"


def test_every_decision_is_on_disk_before_the_command_leaves(tmp_path):
    """THR-8: the audit row for a command is written ahead of its release
    and carries the correlation id, hashes and environment."""
    gateway, _ = _pair(tmp_path)
    result, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    mine = [r for r in rows if r["correlation_id"] == result["correlation_id"]]
    assert mine and mine[0]["decision"] == "pass"
    assert mine[0]["environment_id"] == "env-test"
    assert mine[0]["pre_hash"].startswith("sha256:") and mine[0]["post_hash"].startswith("sha256:")
    sealed = json.loads(command.envelope)
    assert sealed["command"]["correlation_id"] == result["correlation_id"]
    assert [r["seq"] for r in rows] == list(range(len(rows)))


def test_the_gateway_is_transparent_to_an_already_safe_stream(tmp_path):
    """THR-5: fed the budget guard's own output, with the guard's reset and
    finger/gripper bookkeeping mirrored, the gateway changes no command by
    more than a float32 rounding error and reports that change as
    `clamp_delta`. A live graph therefore behaves as it did without it."""
    gateway, driver = _pair(tmp_path)
    rng = np.random.default_rng(7)
    last_safe, last_gripper = HOME.copy(), 0.0
    n_arm = LIMITS.n_arm_dof
    for step in range(400):
        now = NOW + step * 10_000_000
        if step % 97 == 96:  # an episode boundary
            last_safe, last_gripper = HOME.copy(), 0.0
            gateway.on_reset()
            driver.on_reset()
            continue
        if step % 5 == 4:
            raw = float(rng.uniform(-0.2, 1.2))
            safe_g, _ = clamp_gripper_cmd(raw, last_gripper, LIMITS, False)
            last_gripper = safe_g
            last_safe = np.array(last_safe, dtype=np.float32)
            last_safe[n_arm:] = gripper_to_fingers(safe_g, LIMITS)
            values = np.array([safe_g], dtype=np.float32)
            result, command = gateway.submit("gripper_cmd", values, sim_time_ns=now, now_ns=now)
        else:
            raw_q = last_safe + rng.normal(0.0, 0.05, size=last_safe.shape).astype(np.float32)
            safe, _ = clamp_joint_cmd(raw_q, last_safe, LIMITS, False)
            last_safe, last_gripper = safe, fingers_to_gripper(safe, LIMITS)
            values = safe
            result, command = gateway.submit("joint_cmd", values, sim_time_ns=now, now_ns=now)
        channel = "gripper_cmd" if values.shape == (1,) else "joint_cmd"
        # float32 transport of the gripper value can cost one rounding error
        assert result["clamp_delta"] <= ROUNDING, (step, result)
        applied, row = driver.admit(channel, command.values, command.envelope, now)
        assert row["decision"] == "receipt"
        np.testing.assert_allclose(applied, values, rtol=0.0, atol=ROUNDING)


def test_reset_clears_what_the_driver_side_would_hold(tmp_path):
    """THR-7: a command held before a reset is not reused after it."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME, 0.002), sim_time_ns=NOW, now_ns=NOW)
    driver.admit("joint_cmd", command.values, command.envelope, NOW)
    driver.on_reset()
    applied, _ = driver.admit("joint_cmd", _step(HOME, 0.5), None, NOW + 1)
    np.testing.assert_array_equal(applied, HOME)


def test_two_mints_differ():
    """THR-4: every environment gets a fresh key and nonce."""
    a, b = mint_capability("env"), mint_capability("env")
    assert a["key_hex"] != b["key_hex"] and a["nonce"] != b["nonce"]


def test_a_command_is_admitted_only_on_the_channel_it_was_signed_for(tmp_path):
    """THR-6: the gateway's command carries both the joint array and the
    gripper value. The signature names the channel, so a joint authorisation
    cannot be presented as a gripper command, even with the matching value."""
    gateway, driver = _pair(tmp_path)
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    sealed = json.loads(command.envelope)
    assert sealed["channel"] == "joint_cmd"
    as_gripper = np.array([sealed["command"]["gripper"]], dtype=np.float32)
    applied, row = driver.admit("gripper_cmd", as_gripper, command.envelope, NOW)
    assert (row["decision"], row["reason"]) == ("driver_rejected", "wrong_channel")
    assert applied.tolist() == [0.0]
    _, row = driver.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["decision"] == "receipt", "a rejected presentation must not consume the command"


def test_a_failed_gateway_receipt_write_withholds_that_command(tmp_path):
    """THR-7 / THR-8: the gateway writes its decision, then its receipt. When
    the decision is recorded and the receipt is not, the command in hand is
    not released, and neither is any later one."""
    capability = mint_capability("env-test", key=b"k" * 32)
    gateway = LiveGateway(capability, LIMITS, AuditStream(fail_after=1))
    result, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    assert command is None
    assert (result["decision"], result["reason"]) == ("stop", "audit_sink_failure")
    result, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    assert command is None and result["reason"] == "controller_teardown"


@pytest.mark.parametrize("values", [[0.5, 0.5], [0.2, 0.9, 0.1], []], ids=["two", "three", "none"])
def test_a_gripper_request_must_be_exactly_one_value(tmp_path, values):
    """THR-7: the delegated validator reads element zero only, so the gateway
    checks the length itself; anything but one value is held and signs
    nothing."""
    gateway, _ = _pair(tmp_path)
    result, command = gateway.submit(
        "gripper_cmd", np.asarray(values, dtype=np.float32), sim_time_ns=NOW, now_ns=NOW
    )
    assert command is None and result["decision"] == "hold"
    assert gateway.reference()[1] == 0.0


def test_the_driver_side_holds_one_target_for_joints_and_gripper(tmp_path):
    """THR-7: an admitted gripper command moves the finger joints of the
    committed target, and an admitted joint command moves the gripper value,
    so a hold on either channel never restores an obsolete position."""
    gateway, driver = _pair(tmp_path)
    n_arm = LIMITS.n_arm_dof
    _, grip = gateway.submit("gripper_cmd", np.array([1.0]), sim_time_ns=NOW, now_ns=NOW)
    driver.admit("gripper_cmd", grip.values, grip.envelope, NOW)
    closed = float(grip.values[0])
    held = driver.hold("joint_cmd")
    np.testing.assert_allclose(held[n_arm:], gripper_to_fingers(closed, LIMITS), atol=1e-7)
    np.testing.assert_array_equal(held[:n_arm], HOME[:n_arm])
    reopened = held.copy()
    reopened[n_arm:] = gripper_to_fingers(0.0, LIMITS)
    _, joint = gateway.submit("joint_cmd", reopened, sim_time_ns=NOW, now_ns=NOW)
    driver.admit("joint_cmd", joint.values, joint.envelope, NOW)
    expected = fingers_to_gripper(joint.values, LIMITS)
    np.testing.assert_allclose(driver.hold("gripper_cmd"), [expected], atol=1e-7)
    assert expected < closed


def test_the_file_audit_keeps_its_history_on_disk_only(tmp_path):
    """THR-8: the file is the record. The sink holds no rows in memory, so a
    long session does not grow, and it still numbers rows and refuses a
    stamp that goes backwards."""
    audit = FileAuditStream(tmp_path / "audit.jsonl")
    for i in range(50):
        assert audit.write({"monotonic_ns": NOW + i, "decision": "pass"})
    assert audit.rows == []
    assert not audit.write({"monotonic_ns": NOW, "decision": "pass"})
    assert not audit.write({"monotonic_ns": NOW + 60, "value": float("nan")})
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [r["seq"] for r in rows] == list(range(50))
