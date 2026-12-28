"""The `actuation-gateway` in front of a live bridge (SPEC 460, ADR-75,
issue #682): the gateway side signs what it validated, the driver side
admits only that, and everything else holds.

Evidence kind: unit. No dora, no simulator."""

from __future__ import annotations

import json

import numpy as np
import pytest

from aisle.harness.actuation_gateway import AuditStream, sha256
from aisle.harness.gateway_wire import (
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    mint_capability,
    require_paired_fingers,
    step_ratio,
)
from aisle.nodes.budget_guard import (
    FingerAllowance,
    clamp_gripper_cmd,
    clamp_joint_cmd,
    finger_travel,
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
    fingers = FingerAllowance(LIMITS)
    for step in range(400):
        now = NOW + step * 10_000_000
        gateway.end_turn()  # one command per physics step
        if step % 97 == 96:  # an episode boundary
            last_safe, last_gripper = HOME.copy(), 0.0
            fingers = FingerAllowance(LIMITS)
            gateway.on_reset()
            driver.on_reset()
            continue
        if step % 5 == 4:
            raw = float(rng.uniform(-0.2, 1.2))
            safe_g, _ = clamp_gripper_cmd(raw, last_gripper, LIMITS, False, fingers.at(now))
            fingers.spend(abs(safe_g - last_gripper))
            last_gripper = safe_g
            last_safe = np.array(last_safe, dtype=np.float32)
            last_safe[n_arm:] = gripper_to_fingers(safe_g, LIMITS)
            values = np.array([safe_g], dtype=np.float32)
            result, command = gateway.submit("gripper_cmd", values, sim_time_ns=now, now_ns=now)
        else:
            raw_q = last_safe + rng.normal(0.0, 0.05, size=last_safe.shape).astype(np.float32)
            raw_q[n_arm:] = raw_q[n_arm]  # the fingers of one gripper are commanded as a pair
            safe, _ = clamp_joint_cmd(raw_q, last_safe, LIMITS, False, fingers.at(now))
            fingers.spend(finger_travel(last_safe, safe, LIMITS))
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


def _closing(amount: float) -> np.ndarray:
    """Home with both fingers moved `amount` of the gripper range closed."""
    out = HOME.copy()
    out[LIMITS.n_arm_dof :] = gripper_to_fingers(amount, LIMITS)
    return out


def test_joint_and_gripper_in_one_turn_share_one_rate_allowance(tmp_path):
    """THR-5: the bridge reads a turn's joint command and its gripper command
    before one physics step, and both move the fingers. Each is limited
    against the previous step's target, so the pair cannot spend two
    allowances on the same fingers; the next turn starts from what the turn
    left."""
    gateway, driver = _pair(tmp_path)
    one_step, _ = clamp_gripper_cmd(1.0, 0.0, LIMITS, False)
    _, joint = gateway.submit("joint_cmd", _closing(1.0), sim_time_ns=NOW, now_ns=NOW)
    assert fingers_to_gripper(joint.values, LIMITS) > 0.0, "the joint command moved the fingers"
    result, grip = gateway.submit("gripper_cmd", np.array([1.0]), sim_time_ns=NOW, now_ns=NOW)
    assert result["decision"] == "clamp"
    assert float(grip.values[0]) == pytest.approx(one_step, abs=ROUNDING)
    driver.admit("joint_cmd", joint.values, joint.envelope, NOW)
    driver.admit("gripper_cmd", grip.values, grip.envelope, NOW)
    fingers = driver.hold("joint_cmd")[LIMITS.n_arm_dof :]
    np.testing.assert_allclose(fingers, gripper_to_fingers(one_step, LIMITS), atol=1e-7)
    gateway.end_turn()
    assert gateway.reference()[1] == pytest.approx(one_step, abs=ROUNDING)
    later = NOW + 40_000_000
    _, again = gateway.submit("gripper_cmd", np.array([1.0]), sim_time_ns=later, now_ns=later)
    assert float(again.values[0]) == pytest.approx(2 * one_step, abs=ROUNDING)


def test_two_commands_without_a_step_between_do_not_add_up(tmp_path):
    """THR-5: until the turn ends the rate reference does not move, whatever
    was released in the turn."""
    gateway, _ = _pair(tmp_path)
    wild = HOME.copy()
    wild[0] += 2.0
    _, first = gateway.submit("joint_cmd", wild, sim_time_ns=NOW, now_ns=NOW)
    _, second = gateway.submit("joint_cmd", wild, sim_time_ns=NOW, now_ns=NOW)
    np.testing.assert_array_equal(first.values, second.values)
    np.testing.assert_array_equal(gateway.reference()[0], HOME)


def _apart(by=0.0004):
    """Home with one finger closed a little: a legal step that leaves the
    fingers of the gripper apart."""
    out = HOME.copy()
    out[LIMITS.n_arm_dof] -= by
    return out


def _spread(gateway, driver, steps=8):
    """Close one finger by a joint step per turn until the two stand well
    over one gripper allowance apart. Returns the applied target."""
    target = HOME.copy()
    for step in range(steps):
        now = NOW + step * 10_000_000
        target = target.copy()
        target[LIMITS.n_arm_dof] -= 0.0005
        _, command = gateway.submit("joint_cmd", target, sim_time_ns=now, now_ns=now)
        applied, row = driver.admit("joint_cmd", command.values, command.envelope, now)
        assert row["decision"] == "receipt"
        gateway.end_turn()
    return applied


def test_a_joint_command_may_place_the_fingers_apart(tmp_path):
    """THR-5: a joint command that places the two fingers of the gripper
    differently is within the guard's limits and is applied as it is, as the
    bridge alone applies it. The gateway then knows that no gripper value
    describes its reference."""
    gateway, driver = _pair(tmp_path)
    assert not gateway.folding
    result, command = gateway.submit("joint_cmd", _apart(), sim_time_ns=NOW, now_ns=NOW)
    assert result["decision"] == "pass"
    applied, row = driver.admit("joint_cmd", command.values, command.envelope, NOW)
    assert row["decision"] == "receipt"
    np.testing.assert_array_equal(applied, _apart())
    gateway.end_turn()
    assert gateway.folding


def test_a_joint_command_with_a_non_finite_finger_is_held(tmp_path):
    """THR-7: a finger that is not a number is malformed, and held."""
    gateway, _ = _pair(tmp_path)
    request = HOME.copy()
    request[-1] = np.nan
    result, command = gateway.submit("joint_cmd", request, sim_time_ns=NOW, now_ns=NOW)
    assert command is None
    assert (result["decision"], result["reason"]) == ("hold", "malformed_request")


def test_with_the_fingers_apart_each_finger_keeps_its_own_rate_limit(tmp_path):
    """THR-5: the bridge would put both fingers at a gripper command's one
    value in a single step, however far apart they stand. The gateway sends
    one joint command instead, in which each finger moves toward the
    requested value by at most one gripper allowance. The request is on
    record as limited, and after enough turns the fingers are a pair."""
    gateway, driver = _pair(tmp_path)
    stood = _spread(gateway, driver)
    now = NOW + 400_000_000
    n = LIMITS.n_arm_dof
    allowance = (
        LIMITS.gripper_rate_max * LIMITS.gripper_dt_s * float(LIMITS.q_max[n] - LIMITS.q_min[n])
    )
    assert stood[n + 1] - stood[n] > 2 * allowance, "one value would move a finger too far"
    command = gateway.submit_folded({"gripper_cmd": ([0.0], now, "test")}, now_ns=now)
    assert [channel for channel, _ in command.parts] == ["gripper_cmd"]
    applied, row = driver.admit("joint_cmd", command.values, command.envelope, now)
    assert row["decision"] == "receipt"
    np.testing.assert_array_equal(applied[:n], stood[:n])
    assert applied[n + 1] == stood[n + 1], "the open finger was already there"
    np.testing.assert_allclose(applied[n] - stood[n], allowance, rtol=1e-4)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert rows[-1]["decision"] == "released" and rows[-1]["folded"] is True
    assert rows[-1]["reason"] == "gripper_cmd" and rows[-1]["clamp_delta"] > ROUNDING
    assert rows[-1]["payload_hash"] == row["payload_hash"]
    assert [r["decision"] for r in rows if r["correlation_id"] == command.parts[0][1]][0] == "clamp"
    for _ in range(10):
        gateway.end_turn()
        now += 40_000_000
        if not gateway.folding:
            break
        command = gateway.submit_folded({"gripper_cmd": ([0.0], now, "test")}, now_ns=now)
        driver.admit("joint_cmd", command.values, command.envelope, now)
    assert not gateway.folding
    np.testing.assert_array_equal(gateway.reference()[0], HOME)


def test_with_the_fingers_apart_a_refused_request_moves_nothing_of_its_own(tmp_path):
    """THR-7: with the fingers apart no gripper value holds them still, so a
    refused gripper request sends nothing, and beside a joint command it
    leaves that command's fingers alone. A refused joint request beside a
    gripper command keeps the arm where it stood."""
    gateway, driver = _pair(tmp_path)
    stood = _spread(gateway, driver)
    now = NOW + 400_000_000
    n = LIMITS.n_arm_dof
    assert gateway.submit_folded({"gripper_cmd": ([np.nan], now, "test")}, now_ns=now) is None
    move = _step(stood)
    command = gateway.submit_folded(
        {"joint_cmd": (move, now, "test"), "gripper_cmd": ([0.0, 1.0], now, "test")}, now_ns=now
    )
    assert [channel for channel, _ in command.parts] == ["joint_cmd"]
    np.testing.assert_array_equal(command.values, move)
    gateway.retract(gateway.reference())
    stale = now - 10**9
    command = gateway.submit_folded(
        {"joint_cmd": (move, stale, "test"), "gripper_cmd": ([0.0], now, "test")}, now_ns=now
    )
    assert [channel for channel, _ in command.parts] == ["gripper_cmd"]
    np.testing.assert_array_equal(command.values[:n], stood[:n])
    assert command.values[n] > stood[n]


def test_a_folded_command_is_bound_to_its_whole_arm_target(tmp_path):
    """THR-6: a folded command is admitted only with the target it was
    signed for, and both requests it stands for are signed."""
    gateway, driver = _pair(tmp_path)
    stood = _spread(gateway, driver)
    now = NOW + 400_000_000
    requests = {"joint_cmd": (_step(stood), now, "test"), "gripper_cmd": ([0.0], now, "test")}
    command = gateway.submit_folded(requests, now_ns=now)
    assert [channel for channel, _ in command.parts] == ["joint_cmd", "gripper_cmd"]
    wire = json.loads(command.envelope)
    other = command.values.copy()
    other[0] += 0.001
    held, row = driver.admit("joint_cmd", other, command.envelope, now)
    assert row["reason"] == "payload_mismatch"
    np.testing.assert_array_equal(held, stood)
    forged = json.dumps({**wire, "target": other.tolist()})
    assert driver.admit("joint_cmd", other, forged, now)[1]["reason"] == "bad_signature"
    unsigned = json.dumps({**wire, "also": [{**wire["also"][0], "gripper": 1.0}]})
    assert driver.admit("joint_cmd", command.values, unsigned, now)[1]["reason"] == "bad_signature"
    applied, row = driver.admit("joint_cmd", command.values, command.envelope, now)
    assert row["decision"] == "receipt"
    np.testing.assert_array_equal(applied, command.values)


def test_a_command_dropped_while_the_arm_settles_is_checked_and_not_released(tmp_path):
    """THR-5 / THR-8: `budget-guard` advances its rate reference on commands
    the bridge drops after a reset. The gateway checks such a command the
    same way, so the references stay equal; it signs nothing, and the record
    says the command was not forwarded."""
    gateway, _ = _pair(tmp_path)
    wild = HOME.copy()
    wild[0] += 2.0
    one_step, _ = clamp_joint_cmd(wild, HOME, LIMITS, False)
    result, command = gateway.submit("joint_cmd", wild, sim_time_ns=NOW, now_ns=NOW, forward=False)
    assert command is None and result["decision"] == "clamp"
    gateway.end_turn()
    np.testing.assert_array_equal(gateway.reference()[0], one_step)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert rows[-1]["decision"] == "unforwarded" and rows[-1]["reason"] == "reset_settling"
    assert not any(r["decision"] == "released" for r in rows)


def test_a_step_is_measured_in_rate_allowances():
    """THR-8: one joint step is one allowance and twelve are twelve. One
    gripper step of the fingers is one allowance when a gripper request
    placed them, and more than one when a joint command did, because the
    joint channel allows a finger less."""
    one_step, _ = clamp_joint_cmd(_step(HOME, 2.0), HOME, LIMITS, False)
    assert step_ratio(HOME, one_step, LIMITS) == pytest.approx(1.0, rel=1e-4)
    far = HOME + 12 * (one_step - HOME)
    assert step_ratio(HOME, far, LIMITS) == pytest.approx(12.0, rel=1e-4)
    gripper, _ = clamp_gripper_cmd(1.0, 0.0, LIMITS, False)
    closed = HOME.copy()
    closed[LIMITS.n_arm_dof :] = gripper_to_fingers(gripper, LIMITS)
    assert step_ratio(HOME, closed, LIMITS, gripper=True) == pytest.approx(1.0, rel=1e-4)
    assert step_ratio(HOME, closed, LIMITS) > 2.0


def test_identical_finger_limits_are_required():
    """THR-7: paired fingers with different limits could be limited to
    different positions from equal requests; that embodiment is refused."""
    require_paired_fingers(LIMITS)
    require_paired_fingers(load_limits("so101"))
    lopsided = LIMITS.qdot_max[:-1] + (LIMITS.qdot_max[-1] * 2,)
    with pytest.raises(SystemExit):
        require_paired_fingers(type(LIMITS)(**{**_fields(LIMITS), "qdot_max": lopsided}))


def _fields(limits):
    return {name: getattr(limits, name) for name in type(limits).__dataclass_fields__}


def test_the_recorded_hash_covers_the_value_handed_to_the_bridge(tmp_path):
    """THR-8: the gateway's row for a released command and the driver side's
    receipt both hash the channel and the forwarded payload. Two different
    gripper values from the same state have different hashes, and both sides
    agree with a digest computed here."""
    hashes = []
    for i, target in enumerate((0.01, 0.02)):
        folder = tmp_path / str(i)
        folder.mkdir()
        gateway, driver = _pair(folder)
        _, grip = gateway.submit("gripper_cmd", np.array([target]), sim_time_ns=NOW, now_ns=NOW)
        _, receipt = driver.admit("gripper_cmd", grip.values, grip.envelope, NOW)
        rows = [json.loads(line) for line in (folder / "audit.jsonl").read_text().splitlines()]
        (released,) = [r for r in rows if r["decision"] == "released"]
        expected = sha256({"channel": "gripper_cmd", "payload": grip.values.tolist()})
        assert released["payload_hash"] == receipt["payload_hash"] == expected
        hashes.append(expected)
    assert hashes[0] != hashes[1]


def test_two_launches_share_a_file_without_mixing_their_rows(tmp_path):
    """THR-8: a relaunched bridge appends to the same file. Each launch
    numbers its own rows and keeps its own stamp order, and every row says
    which launch wrote it."""
    path = tmp_path / "audit.jsonl"
    first = FileAuditStream(path, launch="a")
    assert first.write({"monotonic_ns": NOW, "decision": "pass"})
    assert first.write({"monotonic_ns": NOW + 5, "decision": "pass"})
    first.close()
    second = FileAuditStream(path, launch="b")
    assert second.write({"monotonic_ns": 3, "decision": "pass"}), "a new launch has its own clock"
    assert not second.write({"monotonic_ns": 2, "decision": "pass"})
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["launch"], r["seq"]) for r in rows] == [("a", 0), ("a", 1), ("b", 0)]


def test_a_torn_last_line_does_not_swallow_the_next_launch(tmp_path):
    """THR-8: a bridge killed in mid-write leaves a line without its end.
    The next launch starts on a line of its own."""
    path = tmp_path / "audit.jsonl"
    path.write_text('{"decision": "pass", "seq": 0}\n{"decision": "pa')
    stream = FileAuditStream(path, launch="b")
    assert stream.write({"monotonic_ns": 1, "decision": "launch"})
    lines = path.read_text().splitlines()
    assert json.loads(lines[-1])["launch"] == "b" and len(lines) == 3


class _OneLostWrite(FileAuditStream):
    """Fails the first `decision` row that comes from `source` (any row
    when `decision` is None), then works again."""

    def __init__(self, path, source, decision=None):
        super().__init__(path)
        self._source, self._decision, self.lost = source, decision, 0

    def write(self, row):
        wanted = self._decision in (None, row.get("decision"))
        if not self.lost and wanted and row.get("source") == self._source:
            self.lost += 1
            return False
        return super().write(row)


@pytest.mark.parametrize("lost", [None, "released"], ids=["decision_row", "released_row"])
def test_a_folded_command_is_cancelled_when_its_second_request_trips_the_teardown(tmp_path, lost):
    """THR-7 / THR-8: the joint request of a folded command is accepted,
    then one audit write for the gripper request fails (its decision, or
    its `released` row) and the sink works again. The gateway has stopped,
    so nothing is released: no part of the command is signed and the rate
    reference stays where it stood."""
    capability = mint_capability("env-test", key=b"k" * 32)
    audit = _OneLostWrite(tmp_path / "audit.jsonl", "gripper", lost)
    gateway = LiveGateway(capability, LIMITS, audit)
    stood = _spread(gateway, DriverVerifier(capability, LIMITS))
    now = NOW + 400_000_000
    requests = {"joint_cmd": (_step(stood), now, "joint"), "gripper_cmd": ([0.0], now, "gripper")}
    assert gateway.submit_folded(requests, now_ns=now) is None
    assert audit.lost == 1 and gateway.gateway.teardown
    np.testing.assert_array_equal(gateway.turn_target()[0], stood)
    rows = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    released = [r for r in rows if r["decision"] == "released" and r.get("folded")]
    assert len(released) == (1 if lost else 0), "at most the row written before the failure"
    assert gateway.submit_folded(requests, now_ns=now) is None, "and it stays stopped"


def test_stopping_the_gateway_is_put_on_record_at_once(tmp_path):
    """THR-7 / THR-8: a stop asked for by the driver side is written when it
    happens, so it shows even when no further request arrives."""
    gateway, _ = _pair(tmp_path)
    assert gateway.stop(now_ns=NOW, reason="receipt_sink_failure") is True
    row = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert (row["decision"], row["reason"], row["correlation_id"]) == (
        "stop",
        "receipt_sink_failure",
        None,
    )
    _, command = gateway.submit("joint_cmd", _step(HOME), sim_time_ns=NOW, now_ns=NOW)
    assert command is None
