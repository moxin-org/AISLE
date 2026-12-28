"""The gated bridge and its graph (SPEC 460, ADR-75, issue #682): what the
bridge process applies when the `actuation-gateway` stands in front of it,
and that `graphs/gated_t0.yaml` is the T0 expert graph with only the bridge
swapped.

Evidence kind: unit. The node under test is driven with hand-built events;
no dora runtime and no simulator."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest
import yaml

from aisle.harness.actuation_gateway import AuditStream
from aisle.harness.gateway_wire import (
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    mint_capability,
    payload_hash,
    step_ratio,
)
from aisle.harness.validate import validate
from aisle.nodes.budget_guard import (
    clamp_gripper_cmd,
    clamp_joint_cmd,
    gripper_to_fingers,
    load_limits,
)
from aisle.nodes.dora_genesis import RESET_SETTLE_TICKS, ResetQuarantine
from aisle.nodes.gated_genesis import (
    AUDIT_NAME,
    RECEIPTS_NAME,
    Deferred,
    GatedNode,
    check_supported,
    open_records,
    record_dir,
    require_home,
)
from aisle.turns import BridgeTurn, ProtocolError, TurnStamp

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
LIMITS = load_limits("franka")
HOME = np.asarray(LIMITS.fallback_qpos, dtype=np.float32)
NOW = 1_000_000_000


def _at(turn_id):
    """When a turn happens: 40 ms apart, slow enough for a full gripper step
    in each (BG-7)."""
    return NOW + turn_id * 40_000_000


class FakeNode:
    def __init__(self, events):
        self.events = events
        self.sent = []

    def __iter__(self):
        return iter(self.events)

    def send_output(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _event(topic, values, stamp=NOW, **metadata):
    meta = dict(metadata)
    if stamp is not None:
        meta["sim_time_ns"] = stamp
    return {
        "type": "INPUT",
        "id": topic,
        "value": pa.array(np.asarray(values, dtype=np.float32)),
        "metadata": meta,
    }


def _node(tmp_path, events, settle_ticks=0, audit=None):
    capability = mint_capability("env-test")
    gateway = LiveGateway(capability, LIMITS, audit or FileAuditStream(tmp_path / AUDIT_NAME))
    verifier = DriverVerifier(capability, LIMITS)
    receipts = FileAuditStream(tmp_path / RECEIPTS_NAME)
    node = GatedNode(FakeNode(events), gateway, verifier, receipts, settle_ticks=settle_ticks)
    return node, receipts


def _values(event):
    return event["value"].to_numpy(zero_copy_only=False)


def _drive(node):
    """Read every input the way a bridge that forwards all of them would:
    each value once, in arrival order, one command per physics step."""
    out = []
    for event in node:
        if event.get("type") == "INPUT" and isinstance(event["value"], Deferred):
            _values(event)
            _close_turn(node)
        out.append(event)
    return out


def _close_turn(node):
    """The bridge opens its next turn by publishing `sim_turn`."""
    node.send_output("sim_turn", pa.array([0], type=pa.uint64()), metadata={})


def _rows(tmp_path, name):
    return [json.loads(line) for line in (tmp_path / name).read_text().splitlines()]


def _near_home(delta=0.001):
    out = HOME.copy()
    out[0] += delta
    return out


def test_a_safe_command_reaches_the_bridge_untouched(tmp_path):
    """THR-5: a command the gateway passes reaches the bridge with the
    values and the metadata it would have had without the gateway."""
    event = _event("joint_cmd", _near_home(), turn_id=4)
    node, _ = _node(tmp_path, [event])
    (out,) = list(node)
    np.testing.assert_array_equal(_values(out), _near_home())
    assert out["metadata"] is event["metadata"] and out["id"] == "joint_cmd"


def test_an_out_of_limit_command_is_clamped_whatever_sent_it(tmp_path):
    """THR-5: the gateway clamps in the bridge process, so a command that
    never went through `budget-guard` is still limited to one legal step."""
    wild = HOME.copy()
    wild[0] += 2.0
    node, _ = _node(tmp_path, [_event("joint_cmd", wild, turn_id=4)])
    (out,) = list(node)
    expected, _ = clamp_joint_cmd(wild, HOME, LIMITS, False)
    np.testing.assert_array_equal(_values(out), expected)
    assert out["metadata"]["turn_id"] == 4, "turn accounting metadata must survive"


@pytest.mark.parametrize(
    ("values", "stamp"),
    [
        (np.zeros(3, dtype=np.float32), NOW),
        (HOME + 0.001, None),
        (np.full(len(HOME), np.nan, dtype=np.float32), NOW),
    ],
    ids=["malformed", "missing_stamp", "not_finite"],
)
def test_a_refused_command_becomes_a_hold_not_a_gap(tmp_path, values, stamp):
    """THR-7: a malformed, unstamped or non-finite command yields exactly one event that
    holds the last admitted command, so the bridge's per-turn count is kept
    and the arm does not move."""
    node, _ = _node(tmp_path, [_event("joint_cmd", values, stamp)])
    (out,) = list(node)
    np.testing.assert_array_equal(_values(out), HOME)


def test_a_hold_repeats_the_last_admitted_command(tmp_path):
    """THR-7: after a command was admitted, a refused one repeats it."""
    good = _near_home()
    node, _ = _node(
        tmp_path, [_event("joint_cmd", good), _event("joint_cmd", np.zeros(3), NOW + 1)]
    )
    out = _drive(node)
    np.testing.assert_array_equal(_values(out[1]), good)


def test_reset_clears_the_held_command(tmp_path):
    """THR-7 / THR-8: a command held before a reset is not reused after it,
    and the reset is on record."""
    events = [
        _event("joint_cmd", _near_home(0.002)),
        _event("reset", [1.0], NOW + 1),
        _event("joint_cmd", np.zeros(3), NOW + 2),
    ]
    node, _ = _node(tmp_path, events)
    out = _drive(node)
    assert _values(out[1]).tolist() == [1.0], "the reset payload itself is not altered"
    np.testing.assert_array_equal(_values(out[2]), HOME)
    assert [r["decision"] for r in _rows(tmp_path, RECEIPTS_NAME)] == ["receipt", "reset"]


def test_a_channel_without_a_gateway_path_applies_zero(tmp_path):
    """THR-5: the gateway has no base channel; a base command is zeroed
    instead of reaching the bridge unvalidated."""
    node, _ = _node(tmp_path, [_event("base_cmd", [0.4, 0.2])])
    (out,) = list(node)
    assert _values(out).tolist() == [0.0, 0.0]


def test_everything_else_is_delegated_unchanged(tmp_path):
    """The wrapper touches actuation inputs only: other inputs and non-input
    events are the real node's, and outputs go to the real node. No other
    way of reading the real node exists, so none can go around the gateway
    (THR-5)."""
    tick = {"type": "INPUT", "id": "tick", "value": pa.array([], type=pa.uint8()), "metadata": {}}
    stop = {"type": "STOP"}
    commit = _event("turn_commit", [1.0])
    node, _ = _node(tmp_path, [tick, stop, commit])
    out = list(node)
    assert out[0] is tick and out[1] is stop and out[2] is commit
    node.send_output("joint_state", pa.array([1.0]), metadata={})
    assert len(node._raw.sent) == 1
    with pytest.raises(AttributeError):
        node.next()


def test_no_motion_without_a_recorded_receipt(tmp_path):
    """THR-7 / THR-8: when the receipt cannot be written the command is not
    applied, and the session stops: every later command is held too."""
    events = [_event("joint_cmd", _near_home()), _event("joint_cmd", _near_home(), NOW + 1)]
    node, receipts = _node(tmp_path, events)
    receipts.close()
    first, second = _drive(node)
    np.testing.assert_array_equal(_values(first), HOME)
    np.testing.assert_array_equal(_values(second), HOME)
    assert _rows(tmp_path, AUDIT_NAME)[-1]["reason"] == "controller_teardown"


def test_reset_re_references_the_clamp_to_home(tmp_path):
    """THR-5: after a reset the gateway limits a command against home, not
    against the last command of the previous episode."""
    away = HOME.copy()
    events = []
    for i in range(40):
        away = clamp_joint_cmd(away + np.eye(len(HOME), dtype=np.float32)[0], away, LIMITS, False)[
            0
        ]
        events.append(_event("joint_cmd", away, NOW + i))
    events.append(_event("reset", [1.0], NOW + 40))
    events.append(_event("joint_cmd", away, NOW + 41))
    node, _ = _node(tmp_path, events)
    out = _drive(node)
    np.testing.assert_array_equal(_values(out[39]), away)
    expected, _ = clamp_joint_cmd(away, HOME, LIMITS, False)
    np.testing.assert_array_equal(_values(out[-1]), expected)
    assert not np.array_equal(expected, away), "the stale command must be limited"


@pytest.mark.parametrize(
    "env",
    [{"AISLE_EMBODIMENT": "mobile"}, {"AISLE_N_ENVS": "2"}, {"AISLE_LOCKSTEP": "0"}],
    ids=["mobile", "two_envs", "free_running"],
)
def test_unsupported_configurations_are_refused_at_start(env):
    """THR-5 / THR-7: the gateway keeps one rate reference, has no base
    channel, and decides where the lockstep bridge reads a command, so it
    refuses a mobile base, several environments or a free-running bridge
    instead of limiting them wrongly."""
    with pytest.raises(SystemExit):
        check_supported({"AISLE_LOCKSTEP": "1", **env})
    with pytest.raises(SystemExit):
        check_supported({})
    check_supported({"AISLE_LOCKSTEP": "1"})
    check_supported({"AISLE_EMBODIMENT": "so101", "AISLE_N_ENVS": "1", "AISLE_LOCKSTEP": "1"})


def test_every_receipt_has_a_gateway_decision(tmp_path):
    """THR-8: the audit and the receipts reconcile by correlation id; no
    command is applied without a prior gateway decision on disk."""
    events = [_event("joint_cmd", _near_home(0.001 * (i + 1)), NOW + i) for i in range(5)]
    events.append(_event("gripper_cmd", [0.0], NOW + 5))
    events.append(_event("joint_cmd", np.zeros(3), NOW + 6))  # refused: no receipt
    node, _ = _node(tmp_path, events)
    _drive(node)
    audit, receipts = _rows(tmp_path, AUDIT_NAME), _rows(tmp_path, RECEIPTS_NAME)
    decided = {r["correlation_id"] for r in audit if r["decision"] in ("pass", "clamp")}
    assert len(receipts) == 6 and all(r["decision"] == "receipt" for r in receipts)
    assert {r["correlation_id"] for r in receipts} == decided
    assert any(r["decision"] in ("refuse", "hold") for r in audit)


def _turn_event(topic, values, seq, stamp):
    return _event(
        topic, values, stamp.sim_time_ns, turn_epoch=stamp.epoch, turn_id=stamp.turn_id, seq=seq
    )


def _commit(turn, node=None, shutdown=False, **counts):
    """Commit a turn the way the bridge does. With `node`, the commit goes
    through the wrapper first, as every bridge input does."""
    names = sorted(counts)
    metadata = {
        **turn.stamp.metadata(),
        "expected_inputs": names,
        "expected_counts": [counts[n] for n in names],
    }
    if shutdown:
        metadata["shutdown"] = True
    if node is not None:
        node.admit({"type": "INPUT", "id": "turn_commit", "value": None, "metadata": metadata})
    return turn.commit(metadata)


def test_two_commands_in_one_turn_advance_the_limit_once(tmp_path):
    """THR-5 / THR-8: the bridge's own turn logic keeps the newest command per
    channel. Only that one is limited, signed and receipted, so the target
    the simulator receives is one legal step from the last applied target,
    and the superseded request is on record as never forwarded."""
    stamp = TurnStamp(1, 5, NOW)
    wild = HOME.copy()
    wild[0] += 2.0
    events = [_turn_event("joint_cmd", wild, 1, stamp), _turn_event("joint_cmd", wild, 2, stamp)]
    node, _ = _node(tmp_path, [])
    turn = BridgeTurn(stamp)
    for event in map(node.admit, events):
        turn.accept(event["id"], event, event["metadata"])
    ((kind, survivor),) = _commit(turn, joint_cmd=2)
    assert kind == "joint_cmd" and survivor["metadata"]["seq"] == 2
    one_step, _ = clamp_joint_cmd(wild, HOME, LIMITS, False)
    np.testing.assert_array_equal(_values(survivor), one_step)
    _close_turn(node)
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert [(r["decision"], r["arrival"]) for r in receipts] == [
        ("receipt", 2),
        ("not_forwarded", 1),
    ]
    audit = _rows(tmp_path, AUDIT_NAME)
    assert [r["decision"] for r in audit].count("arrival") == 2
    assert [r["decision"] for r in audit].count("clamp") == 1


def test_motion_in_a_reset_turn_is_recorded_as_not_forwarded(tmp_path):
    """THR-8: a reset turn discards its motion inputs; they get no receipt
    and do not move the rate reference."""
    stamp = TurnStamp(1, 5, NOW)
    reset = _turn_event("reset", [3.0, 0.0], 1, stamp)
    events = [_turn_event("joint_cmd", _near_home(), 1, stamp), reset]
    node, _ = _node(tmp_path, [])
    turn = BridgeTurn(stamp)
    for event in map(node.admit, events):
        turn.accept(event["id"], event, event["metadata"])
    ((kind, forwarded),) = _commit(turn, joint_cmd=1, reset=1)
    assert kind == "reset" and _values(forwarded).tolist() == [3.0, 0.0]
    _close_turn(node)
    assert [r["decision"] for r in _rows(tmp_path, RECEIPTS_NAME)] == ["reset", "not_forwarded"]
    assert not any(r["decision"] in ("pass", "clamp") for r in _rows(tmp_path, AUDIT_NAME))


def test_commands_dropped_while_the_arm_settles_are_checked_as_the_guard_checks_them(tmp_path):
    """THR-5 / THR-8: for some ticks after a reset the bridge drops what it
    reads. `budget-guard` cannot see that and advances its rate reference on
    every command it sends. The gateway checks the dropped commands the same
    way, gives the bridge the home hold and writes no receipt. The first
    command the simulator receives is then the guard's own output,
    unchanged, as in the graph without the gateway; that it is several
    allowances from home is put on record."""
    settle = 3
    away = HOME.copy()
    away[0] += 2.0
    node, _ = _node(tmp_path, [], settle_ticks=settle)
    _values(node.admit(_event("reset", [3.0, 0.0])))
    _close_turn(node)  # the reset turn itself steps no physics
    guard = HOME
    for i in range(settle):
        guard, _ = clamp_joint_cmd(away, guard, LIMITS, False)
        out = node.admit(_event("joint_cmd", guard, NOW + i + 1))
        np.testing.assert_array_equal(_values(out), HOME)
        _close_turn(node)
    guard, _ = clamp_joint_cmd(away, guard, LIMITS, False)
    out = node.admit(_event("joint_cmd", guard, NOW + settle + 1))
    np.testing.assert_array_equal(_values(out), guard)
    _close_turn(node)
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert [(r["decision"], r["reason"]) for r in receipts] == [
        ("reset", "ok"),
        *[("not_forwarded", "reset_settling")] * settle,
        ("receipt", "ok"),
        ("step_over_allowance", "after_reset"),
    ]
    assert receipts[-1]["allowances"] == pytest.approx(settle + 1, rel=1e-3)
    decisions = [r["decision"] for r in _rows(tmp_path, AUDIT_NAME)]
    assert decisions.count("arrival") == settle + 1 and decisions.count("clamp") == 0
    assert decisions.count("unforwarded") == settle and decisions.count("released") == 1


def test_a_step_inside_an_episode_is_never_over_one_allowance(tmp_path):
    """THR-5 / THR-8: while the gateway's reference is the applied target, no
    step is recorded as over the allowance, however far the request
    reaches: before any reset, and after a reset once the settle is over."""
    away = HOME.copy()
    away[0] += 2.0
    node, _ = _node(tmp_path, [], settle_ticks=1)
    for turn_id in range(1, 4):
        _run_turn(node, turn_id, [("joint_cmd", away)])
    _run_turn(node, 4, [("reset", [3.0, 0.0])])
    _run_turn(node, 5, [])  # the settle tick passes with no command
    for turn_id in range(6, 9):
        ((_, applied),) = _run_turn(node, turn_id, [("joint_cmd", away)])
    assert applied[0] > HOME[0]
    kinds = [r["decision"] for r in _rows(tmp_path, RECEIPTS_NAME)]
    assert kinds == ["receipt"] * 3 + ["reset"] + ["receipt"] * 3


def test_the_reference_stays_ahead_until_the_arm_has_caught_up(tmp_path):
    """THR-5 / THR-8: commands dropped while the arm settles leave the rate
    reference ahead of the applied target. A first applied turn with only a
    gripper command moves only the fingers: the arm stays at home, as in the
    graph without the gateway, even when a dropped joint command had parted
    the reference's fingers. The joint command that follows is the large
    step, and it is still recorded as one after a reset."""
    node, _ = _node(tmp_path, [], settle_ticks=3)
    _run_turn(node, 1, [("reset", [3.0, 0.0])])
    guard = HOME
    for turn_id in (2, 3, 4):
        ahead = _apart()
        ahead[0] += 2.0
        guard, _ = clamp_joint_cmd(ahead, guard, LIMITS, False)
        _run_turn(node, turn_id, [("joint_cmd", guard)])
    assert node._gateway.folding and not node._verifier.fingers_apart
    ((kind, value),) = _run_turn(node, 5, [("gripper_cmd", [0.0])])
    assert kind == "gripper_cmd" and float(value[0]) == 0.0
    np.testing.assert_array_equal(node._verifier.hold("joint_cmd"), HOME)
    ((kind, applied),) = _run_turn(node, 6, [("joint_cmd", guard)])
    np.testing.assert_array_equal(applied[: LIMITS.n_arm_dof], guard[: LIMITS.n_arm_dof])
    steps = [r for r in _rows(tmp_path, RECEIPTS_NAME) if r["decision"] == "step_over_allowance"]
    assert [r["reason"] for r in steps] == ["after_reset"]
    ((_, applied),) = _run_turn(node, 7, [("joint_cmd", ahead)])
    steps = [r for r in _rows(tmp_path, RECEIPTS_NAME) if r["decision"] == "step_over_allowance"]
    assert len(steps) == 1, "caught up: the next step is within one allowance"


class LockstepBridge:
    """The pinned bridge's lockstep turn handling, reduced to what decides
    which command reaches the simulator: the real `BridgeTurn`, the real
    `ResetQuarantine`, and the order `dora_genesis` uses them in (committed
    events are read, a turn without a reset then ticks, the next turn opens
    with `sim_turn`)."""

    def __init__(self, node):
        self.node = node
        self.quarantine = ResetQuarantine(RESET_SETTLE_TICKS)
        self.turn_id = 0
        self.sim_time_ns = NOW
        self.applied = []  # one entry per tick: the joint target applied, or None when held

    def stamp(self):
        return TurnStamp(1, self.turn_id, self.sim_time_ns)

    def run_turn(self, inputs, shutdown=False):
        """`inputs` is a list of (topic, values); returns what the tick applied."""
        stamp, turn = self.stamp(), BridgeTurn(self.stamp())
        counts = {}
        for topic, values in inputs:
            counts[topic] = counts.get(topic, 0) + 1
            event = self.node.admit(_turn_event(topic, values, counts[topic], stamp))
            turn.accept(topic, event, event["metadata"])
        actions = _commit(turn, self.node, shutdown, **counts)
        self.turn_id += 1
        queued, was_reset = None, False
        for kind, event in actions:
            values = _values(event)
            if kind == "reset":
                self.quarantine.arm()
                was_reset = True
            elif kind == "joint_cmd":
                queued = values
        if shutdown:
            return None
        if not was_reset:
            held = self.quarantine.held(0)
            self.quarantine.tick()
            self.applied.append(None if held else queued)
            self.sim_time_ns += 10_000_000
        self.node.send_output("sim_turn", pa.array([self.turn_id], type=pa.uint64()), metadata={})
        return self.applied[-1] if not was_reset else None


def test_the_settle_mirror_matches_the_bridge_quarantine(tmp_path):
    """THR-5 / THR-8: run beside the bridge's own turn and quarantine logic,
    over several resets, turns without commands, and a reset in mid-settle,
    the wrapper says "settling" exactly when the bridge is about to drop
    what it reads. A receipt is written exactly for the commands the bridge
    applies, and each applied target is one legal step from the last command
    the bridge read, applied or dropped (home after a reset)."""
    node, _ = _node(tmp_path, [], settle_ticks=RESET_SETTLE_TICKS)
    bridge = LockstepBridge(node)
    away = HOME.copy()
    away[0] += 2.0
    reset = ("reset", [3.0, 0.0])
    plan = (
        [[reset]]
        + [[("joint_cmd", away)]] * 5
        + [[]] * 3  # turns with no command still tick
        + [[reset]]  # a reset in mid-settle starts the countdown again
        + [[("joint_cmd", away), ("joint_cmd", away)]] * (RESET_SETTLE_TICKS + 4)
        + [[("joint_cmd", away), reset]]
        + [[("joint_cmd", away)]] * (RESET_SETTLE_TICKS + 2)
    )
    reference, applied_count = HOME, 0
    for inputs in plan:
        if any(topic == "reset" for topic, _ in inputs):
            bridge.run_turn(inputs)
            reference = HOME
            continue
        assert node.settling == bridge.quarantine.held(0)
        target = bridge.run_turn(inputs)
        if inputs:  # the bridge read one command, applied or dropped
            reference, _ = clamp_joint_cmd(away, reference, LIMITS, False)
        if target is None:
            continue
        np.testing.assert_array_equal(target, reference)
        applied_count += 1
    assert applied_count == 4 + 2
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert sum(r["decision"] == "receipt" for r in receipts) == applied_count
    settled = [r for r in receipts if r["reason"] == "reset_settling"]
    assert len(settled) == 5 + RESET_SETTLE_TICKS + RESET_SETTLE_TICKS
    arrivals = [r["arrival"] for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] == "arrival"]
    accounted = sorted(r["arrival"] for r in receipts if "arrival" in r)
    assert accounted == arrivals, "every arrival ends as a receipt or a not_forwarded row"


def test_the_last_turn_is_closed_when_the_bridge_stops(tmp_path):
    """THR-8: the bridge ends its last turn without opening another. An
    input it never read is still recorded as not forwarded."""
    stamp = TurnStamp(1, 5, NOW)
    events = [_turn_event("joint_cmd", _near_home(), 1, stamp)]
    node, _ = _node(tmp_path, events)
    assert len(list(node)) == 1
    assert [(r["decision"], r["arrival"]) for r in _rows(tmp_path, RECEIPTS_NAME)] == [
        ("not_forwarded", 1)
    ]


def test_a_decision_can_be_joined_to_its_arrival_in_the_audit_file(tmp_path):
    """THR-8: the arrival number is in the arrival row and in the source of
    every later audit row for that request."""
    node, _ = _node(tmp_path, [_event("joint_cmd", _near_home()), _event("gripper_cmd", [0.0])])
    _drive(node)
    audit = _rows(tmp_path, AUDIT_NAME)
    for row in (r for r in audit if r["decision"] == "arrival"):
        decided = [r for r in audit if r["source"] == row["source"] and r["decision"] == "pass"]
        assert len(decided) == 1 and row["source"].endswith(f"#{row['arrival']}")


def test_no_motion_when_the_gateway_cannot_record_its_receipt(tmp_path):
    """THR-7 / THR-8: the gateway records the arrival and its decision, then
    fails to record its own receipt. The bridge is given the hold, the
    driver side writes no receipt, and every later command holds too."""
    events = [_event("joint_cmd", _near_home()), _event("joint_cmd", _near_home(), NOW + 1)]
    node, _ = _node(tmp_path, events, audit=AuditStream(fail_after=2))
    first, second = _drive(node)
    np.testing.assert_array_equal(_values(first), HOME)
    np.testing.assert_array_equal(_values(second), HOME)
    assert _rows(tmp_path, RECEIPTS_NAME) == []


def test_a_profile_without_a_home_pose_is_refused():
    """THR-8: the bridge does not settle after a reset without a home pose,
    so the wrapper's record of what was forwarded would be wrong."""
    with pytest.raises(SystemExit):
        require_home({"gripper_open_m": 0.04}, "franka")
    require_home({"home_qpos": [0.0]}, "franka")


def test_a_held_joint_command_keeps_the_gripper_where_it_was_put(tmp_path):
    """THR-7: a joint command carries the finger joints. After the gripper
    was moved, a refused joint command holds the arm with the fingers at the
    gripper's committed position, not at the older joint array's."""
    events = [
        _event("joint_cmd", _near_home()),
        _event("gripper_cmd", [1.0], NOW + 1),
        _event("joint_cmd", np.zeros(3), NOW + 2),
        _event("gripper_cmd", [np.nan], NOW + 3),
    ]
    node, _ = _node(tmp_path, events)
    out = _drive(node)
    closed = float(_values(out[1])[0])
    assert closed > 0.0
    held = _values(out[2])
    n_arm = LIMITS.n_arm_dof
    np.testing.assert_array_equal(held[:n_arm], _near_home()[:n_arm])
    np.testing.assert_allclose(held[n_arm:], gripper_to_fingers(closed, LIMITS), atol=1e-7)
    assert not np.array_equal(held[n_arm:], _near_home()[n_arm:])
    assert _values(out[3]).tolist() == [closed]


def test_a_gripper_command_with_extra_values_is_held(tmp_path):
    """THR-7: a gripper request is exactly one value. One with more is
    malformed: nothing is signed, the gripper holds, and the reason is on
    record."""
    node, _ = _node(tmp_path, [_event("gripper_cmd", [0.5, 0.5, 0.5])])
    (out,) = _drive(node)
    assert _values(out).tolist() == [0.0]
    decided = [r for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] != "arrival"]
    assert [(r["decision"], r["reason"]) for r in decided] == [("hold", "malformed_request")]
    assert _rows(tmp_path, RECEIPTS_NAME) == []


def test_the_bridge_refuses_to_start_without_a_place_for_its_records():
    """THR-7 / THR-8: no run directory, no gateway, no motion."""
    with pytest.raises(SystemExit):
        record_dir({})
    assert record_dir({"AISLE_RESULTS": "/runs/x/results.jsonl"}) == Path("/runs/x")
    assert record_dir({"AISLE_GATEWAY_RECORDS": "/tmp/r"}) == Path("/tmp/r")


def _manifest(name):
    return yaml.safe_load((REPO_ROOT / "registry" / "manifests" / f"{name}.yaml").read_text())


def test_the_gated_bridge_manifest_matches_the_bridge(tmp_path):
    """THR-5: the gated bridge declares the same capabilities and ports as
    `dora-genesis`; only its identity, source and evalcard differ."""
    gated, plain = _manifest("gated-genesis"), _manifest("dora-genesis")
    differing = {"id", "source", "origin", "eval"}
    assert {k: v for k, v in gated.items() if k not in differing} == {
        k: v for k, v in plain.items() if k not in differing
    }
    assert gated["source"] == "src/aisle/nodes/gated_genesis.py"
    assert gated["origin"] == "agent-authored" and gated["eval"]["pass_rate"] == 1.0


def _graph(name):
    return yaml.safe_load((REPO_ROOT / "graphs" / name).read_text())


def test_the_gated_graph_is_the_expert_graph_with_the_bridge_swapped():
    """THR-5: `gated_t0.yaml` differs from the frozen `expert_t0.yaml` only
    in the bridge's id and path and the turn plan's name, so a difference in
    behaviour between the two is the gateway's."""
    text = json.dumps(_graph("expert_t0.yaml"))
    text = text.replace("dora-genesis", "gated-genesis").replace(
        "../src/aisle/nodes/dora_genesis.py", "../src/aisle/nodes/gated_genesis.py"
    )
    text = text.replace("turn_plans/expert_t0.json", "turn_plans/gated_t0.json")
    assert json.loads(text) == _graph("gated_t0.yaml")


def test_the_gated_graph_validates():
    """VAL-2 / VAL-5: the gated graph passes the unchanged validator, with
    its committed turn plan."""
    report = validate(REPO_ROOT / "graphs" / "gated_t0.yaml", REPO_ROOT, "franka", False)
    assert report["ok"] is True, report["errors"]


def _closing(amount):
    out = HOME.copy()
    out[LIMITS.n_arm_dof :] = gripper_to_fingers(amount, LIMITS)
    return out


def _finger_target(actions):
    """The finger target the bridge has after applying a turn's commands in
    the order it reads them: a joint command sets every joint, a gripper
    command then sets every finger."""
    fingers = None
    for kind, event in actions:
        values = _values(event)
        if kind == "joint_cmd":
            fingers = values[LIMITS.n_arm_dof :]
        elif kind == "gripper_cmd":
            fingers = gripper_to_fingers(float(values[0]), LIMITS)
    return fingers


def test_a_turn_with_both_channels_moves_the_fingers_one_allowance(tmp_path):
    """THR-5: the bridge reads `joint_cmd` and then `gripper_cmd` before one
    physics step. With both closing the fingers, the target the simulator is
    left with is one gripper step from the target before the turn, and the
    next turn adds one more."""
    one_step, _ = clamp_gripper_cmd(1.0, 0.0, LIMITS, False)
    node, _ = _node(tmp_path, [])
    reached = []
    for turn_id in (5, 6):
        stamp = TurnStamp(1, turn_id, _at(turn_id))
        turn = BridgeTurn(stamp)
        for topic, values in (("gripper_cmd", [1.0]), ("joint_cmd", _closing(1.0))):
            event = node.admit(_turn_event(topic, values, 1, stamp))
            turn.accept(topic, event, event["metadata"])
        actions = _commit(turn, node, joint_cmd=1, gripper_cmd=1)
        assert [kind for kind, _ in actions] == ["joint_cmd", "gripper_cmd"]
        reached.append(_finger_target(actions))
        _close_turn(node)
    np.testing.assert_allclose(reached[0], gripper_to_fingers(one_step, LIMITS), atol=1e-7)
    np.testing.assert_allclose(reached[1], gripper_to_fingers(2 * one_step, LIMITS), atol=1e-7)


def _apart(by=0.0004):
    out = HOME.copy()
    out[LIMITS.n_arm_dof] -= by
    return out


def _run_turn(node, turn_id, inputs, commit_first=False):
    """One lockstep turn as the bridge runs it: every raw input goes through
    the wrapper, what the wrapper hands on goes to the real `BridgeTurn`,
    the turn's actions are read in order, and the next turn opens. Returns
    [(kind, values)]."""
    stamp = TurnStamp(1, turn_id, _at(turn_id))
    turn, counts, raw = BridgeTurn(stamp), {}, []
    for topic, values in inputs:
        counts[topic] = counts.get(topic, 0) + 1
        raw.append(_turn_event(topic, values, counts[topic], stamp))
    names = sorted(counts)
    metadata = {
        **stamp.metadata(),
        "expected_inputs": names,
        "expected_counts": [counts[name] for name in names],
    }
    commit = {"type": "INPUT", "id": "turn_commit", "value": None, "metadata": metadata}
    actions = None
    for event in [commit, *raw] if commit_first else [*raw, commit]:
        for handed in node.route(node.admit(event)):
            if handed["id"] == "turn_commit":
                actions = turn.commit(handed["metadata"])
            else:
                turn.accept(handed["id"], handed, handed["metadata"])
                if turn.ready_to_commit:
                    actions = turn.finish()
    assert actions is not None, "the bridge's turn never closed"
    read = [(kind, _values(event)) for kind, event in actions]
    _close_turn(node)
    return read


def _spread(node, turns=8):
    """Close one finger a joint step per turn, so the two end well over one
    gripper allowance apart. Returns the applied target and the next turn."""
    target = HOME.copy()
    for turn_id in range(1, turns + 1):
        target = target.copy()
        target[LIMITS.n_arm_dof] -= 0.0005
        ((kind, applied),) = _run_turn(node, turn_id, [("joint_cmd", target)])
        assert kind == "joint_cmd"
        np.testing.assert_array_equal(applied, target)
    return applied, turns + 1


def test_fingers_set_apart_are_applied_and_a_refused_gripper_request_moves_neither(tmp_path):
    """THR-5 / THR-7: a joint command that places the two fingers differently
    is applied, as the bridge alone applies it. The bridge would put both
    fingers at any gripper value it reads, so in the next turn it is given
    no gripper command at all: the refused gripper request reaches it as one
    joint command that repeats the applied target exactly."""
    node, _ = _node(tmp_path, [])
    assert _run_turn(node, 1, [("joint_cmd", _apart())])[0][1].tolist() == _apart().tolist()
    ((kind, held),) = _run_turn(node, 2, [("gripper_cmd", [np.nan])])
    assert kind == "joint_cmd"
    np.testing.assert_array_equal(held, _apart())
    assert [r["decision"] for r in _rows(tmp_path, RECEIPTS_NAME)] == ["receipt"]
    held_rows = [r for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] == "hold"]
    assert [r["source"] for r in held_rows] == ["dataflow/gripper_cmd#2"]


@pytest.mark.parametrize("commit_first", [False, True])
def test_with_the_fingers_apart_the_turn_reaches_the_bridge_as_one_joint_command(
    tmp_path, commit_first
):
    """THR-5 / THR-8: with the fingers apart, a turn's joint command and
    gripper command reach the bridge as one joint command, whichever of the
    commit and the commands arrives first. Each finger moves by at most one
    gripper allowance; the one command gets one receipt, which names both
    requests and carries the hash the gateway recorded for each; and no step
    is over the allowance."""
    node, _ = _node(tmp_path, [])
    stood, turn_id = _spread(node)
    n = LIMITS.n_arm_dof
    move = stood.copy()
    move[0] += 0.001
    inputs = [("gripper_cmd", [0.0]), ("joint_cmd", move), ("gripper_cmd", [1.0])]
    ((kind, applied),) = _run_turn(node, turn_id, inputs, commit_first)
    assert kind == "joint_cmd"
    np.testing.assert_array_equal(applied[:n], move[:n])
    allowance = LIMITS.gripper_rate_max * LIMITS.gripper_dt_s * float(HOME[n] - LIMITS.q_min[n])
    assert np.all(applied[n:] < stood[n:]), "both fingers close toward the newest request"
    assert np.max(stood[n:] - applied[n:]) <= allowance * 1.0001
    before = sum(r["decision"] == "receipt" for r in _rows(tmp_path, RECEIPTS_NAME)[:-2])
    receipt, unread = _rows(tmp_path, RECEIPTS_NAME)[-2:]
    assert before == turn_id - 1, "one receipt for this turn's one bridge command"
    assert (receipt["decision"], receipt["channel"], receipt["folded"]) == (
        "receipt",
        "joint_cmd",
        True,
    )
    assert (unread["decision"], unread["channel"]) == ("not_forwarded", "gripper_cmd")
    assert [r["channel"] for r in receipt["requests"]] == ["joint_cmd", "gripper_cmd"]
    assert receipt["correlation_id"] == receipt["requests"][0]["correlation_id"]
    released = {
        r["correlation_id"]: r["payload_hash"]
        for r in _rows(tmp_path, AUDIT_NAME)
        if r["decision"] == "released"
    }
    for request in receipt["requests"]:
        assert released[request["correlation_id"]] == receipt["payload_hash"]
    assert sorted(r["arrival"] for r in [*receipt["requests"], unread]) == [
        unread["arrival"] + i for i in range(3)
    ]
    assert not any(r["decision"] == "step_over_allowance" for r in _rows(tmp_path, RECEIPTS_NAME))


def test_a_gripper_command_alone_closes_fingers_that_stand_apart_and_then_travels_as_itself(
    tmp_path,
):
    """THR-5: with the fingers apart and no joint command in the turn, the
    gripper command reaches the bridge as a joint command that keeps the arm
    still. Once the fingers are a pair again, the bridge is given gripper
    commands as before."""
    node, _ = _node(tmp_path, [])
    stood, first = _spread(node)
    kinds = []
    for turn_id in range(first, first + 6):
        ((kind, applied),) = _run_turn(node, turn_id, [("gripper_cmd", [0.0])])
        kinds.append(kind)
        if kind == "joint_cmd":
            np.testing.assert_array_equal(applied[: LIMITS.n_arm_dof], stood[: LIMITS.n_arm_dof])
    assert kinds[0] == "joint_cmd" and kinds[-1] == "gripper_cmd"
    assert kinds == sorted(kinds, reverse=True), "folded turns first, then plain gripper turns"
    np.testing.assert_array_equal(node._gateway.reference()[0], HOME)
    arrivals = [r["arrival"] for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] == "arrival"]
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert sorted(r["arrival"] for r in receipts if r["decision"] == "receipt") == arrivals


def test_a_gripper_hold_after_a_joint_command_that_parts_the_fingers_is_tracked(tmp_path):
    """THR-5 / THR-7: in one turn a joint command parts the fingers and the
    gripper request is refused. The bridge applies the gripper hold to both
    fingers, so they are a pair, within one allowance of where they stood;
    the gateway's reference and the driver side's target say the same. The
    hold changed the target the joint command's receipt describes, so it is
    recorded against the refused request with the hash of what was sent
    (THR-8)."""
    node, _ = _node(tmp_path, [])
    actions = _run_turn(node, 1, [("joint_cmd", _apart()), ("gripper_cmd", [np.nan])])
    receipt, hold = _rows(tmp_path, RECEIPTS_NAME)
    refused = [r for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] == "hold"]
    assert (receipt["decision"], hold["decision"], hold["reason"]) == (
        "receipt",
        "hold_applied",
        "fingers_paired",
    )
    assert hold["payload_hash"] == payload_hash("gripper_cmd", actions[1][1])
    assert hold["arrival"] == 2 and hold["channel"] == "gripper_cmd"
    assert [r["correlation_id"] for r in refused] == [hold["correlation_id"]]
    assert [kind for kind, _ in actions] == ["joint_cmd", "gripper_cmd"]
    fingers = gripper_to_fingers(float(actions[1][1][0]), LIMITS)
    np.testing.assert_allclose(fingers, HOME[LIMITS.n_arm_dof :] - 0.0002, atol=1e-6)
    moved = HOME.copy()
    moved[LIMITS.n_arm_dof :] = fingers
    assert step_ratio(HOME, moved, LIMITS) <= 1.0
    np.testing.assert_array_equal(node._gateway.reference()[0][LIMITS.n_arm_dof :], fingers)
    np.testing.assert_array_equal(node._verifier.hold("joint_cmd")[LIMITS.n_arm_dof :], fingers)
    assert not node._gateway.folding


def test_a_reset_in_a_turn_with_the_fingers_apart_discards_its_gripper_command(tmp_path):
    """THR-8: the bridge executes a reset and discards the turn's motion. The
    gripper command kept from it is recorded as not forwarded, and the next
    turn starts from home with the fingers together."""
    node, _ = _node(tmp_path, [])
    _, turn_id = _spread(node, turns=2)
    ((kind, _),) = _run_turn(node, turn_id, [("gripper_cmd", [0.0]), ("reset", [3.0, 0.0])])
    assert kind == "reset"
    tail = _rows(tmp_path, RECEIPTS_NAME)[-2:]
    assert [(r["decision"], r["reason"]) for r in tail] == [
        ("reset", "ok"),
        ("not_forwarded", "superseded_or_discarded"),
    ]
    assert not node._gateway.folding
    ((kind, _),) = _run_turn(node, turn_id + 1, [("gripper_cmd", [0.0])])
    assert kind == "gripper_cmd"


def test_a_gripper_command_kept_from_the_bridge_is_still_checked_against_the_turn(tmp_path):
    """THR-7: the wrapper closes the turn for a gripper command it keeps
    from the bridge, so it applies the bridge's own protocol checks: a
    command stamped for another turn stops the bridge."""
    node, _ = _node(tmp_path, [])
    _, turn_id = _spread(node, turns=2)
    stamp, other = TurnStamp(1, turn_id, _at(turn_id)), TurnStamp(1, turn_id + 7, _at(turn_id + 7))
    assert node.route(node.admit(_turn_event("gripper_cmd", [0.0], 1, other))) == []
    commit = {
        "type": "INPUT",
        "id": "turn_commit",
        "value": None,
        "metadata": {
            **stamp.metadata(),
            "expected_inputs": ["gripper_cmd"],
            "expected_counts": [1],
        },
    }
    with pytest.raises(ProtocolError, match="open turn"):
        node.route(node.admit(commit))


def test_the_fingers_are_not_folded_while_the_arm_settles(tmp_path):
    """THR-8: while the arm settles the bridge drops everything it reads, so
    the wrapper keeps nothing from it, even when a dropped joint command
    left the guard-side reference with its fingers apart. Folding starts
    with the first turn the bridge applies."""
    node, _ = _node(tmp_path, [], settle_ticks=2)
    _run_turn(node, 1, [("reset", [3.0, 0.0])])
    ((kind, held),) = _run_turn(node, 2, [("joint_cmd", _apart())])
    np.testing.assert_array_equal(held, HOME)
    ((kind, _),) = _run_turn(node, 3, [("gripper_cmd", [0.0])])
    assert kind == "gripper_cmd", "still settling: passed through and dropped by the bridge"
    assert not node._gateway.folding
    _run_turn(node, 4, [("joint_cmd", _apart())])
    ((kind, _),) = _run_turn(node, 5, [("gripper_cmd", [np.nan])])
    assert kind == "joint_cmd"


def test_commands_in_the_shutdown_turn_are_recorded_as_not_forwarded(tmp_path):
    """THR-8: on a turn committed with the shutdown flag the bridge reads its
    commands and exits without stepping. They get no decision and no
    receipt, are given the hold, and are on record as not forwarded."""
    node, _ = _node(tmp_path, [], settle_ticks=RESET_SETTLE_TICKS)
    bridge = LockstepBridge(node)
    bridge.run_turn([("reset", [3.0, 0.0])])
    for _ in range(RESET_SETTLE_TICKS):
        bridge.run_turn([])
    assert bridge.run_turn([("joint_cmd", _near_home())]) is not None
    stamp, turn = bridge.stamp(), BridgeTurn(bridge.stamp())
    event = node.admit(_turn_event("joint_cmd", _near_home(0.002), 1, stamp))
    turn.accept("joint_cmd", event, event["metadata"])
    ((_, last),) = _commit(turn, node, shutdown=True, joint_cmd=1)
    np.testing.assert_array_equal(_values(last), _near_home())
    rows = [r for r in _rows(tmp_path, RECEIPTS_NAME) if r["decision"] != "reset"]
    assert [(r["decision"], r["reason"]) for r in rows] == [
        ("receipt", "ok"),
        ("not_forwarded", "bridge_shutdown"),
    ]
    decisions = [r["decision"] for r in _rows(tmp_path, AUDIT_NAME)]
    assert decisions.count("arrival") == 2 and decisions.count("pass") == 1


def test_the_shutdown_flag_does_not_outlive_its_turn(tmp_path):
    """THR-8: the flag belongs to the turn its commit closes, as in the
    bridge; a later turn's commands are decided normally."""
    node, _ = _node(tmp_path, [])
    node.admit(
        {"type": "INPUT", "id": "turn_commit", "value": None, "metadata": {"shutdown": True}}
    )
    _close_turn(node)
    np.testing.assert_array_equal(
        _values(node.admit(_event("joint_cmd", _near_home()))), _near_home()
    )


def test_a_relaunch_into_the_same_run_directory_keeps_its_rows_apart(tmp_path):
    """THR-8: the rollout harness relaunches the bridge into the same run
    directory with the next turn epoch. Both files then hold two launches;
    every row names its launch, each launch opens with its turn epoch, and
    sequence and arrival numbers restart with the launch."""
    for launch, epoch in (("one", "1"), ("two", "2")):
        capability = mint_capability("env-test")
        audit, receipts = open_records(tmp_path, launch, epoch)
        node = GatedNode(
            FakeNode([_event("joint_cmd", _near_home()), _event("gripper_cmd", [0.0])]),
            LiveGateway(capability, LIMITS, audit),
            DriverVerifier(capability, LIMITS),
            receipts,
            settle_ticks=0,
        )
        _drive(node)
        audit.close()
        receipts.close()
    for name in (AUDIT_NAME, RECEIPTS_NAME):
        rows = _rows(tmp_path, name)
        assert {r["launch"] for r in rows} == {"one", "two"}
        for launch, epoch in (("one", "1"), ("two", "2")):
            mine = [r for r in rows if r["launch"] == launch]
            assert (mine[0]["decision"], mine[0]["reason"]) == ("launch", f"turn_epoch {epoch}")
            assert [r["seq"] for r in mine] == list(range(len(mine)))
            assert sorted(r["arrival"] for r in mine if "arrival" in r) == [1, 2]


def test_a_held_gripper_request_keeps_the_fingers_of_the_same_turns_joint_command(tmp_path):
    """THR-7: the bridge applies a turn's joint command and then its gripper
    command. When the gripper request is refused, the hold it is given is
    the finger position the joint command just set, so nothing moves back."""
    node, _ = _node(tmp_path, [])
    stamp = TurnStamp(1, 5, NOW)
    turn = BridgeTurn(stamp)
    for topic, values in (("joint_cmd", _closing(1.0)), ("gripper_cmd", [np.nan])):
        event = node.admit(_turn_event(topic, values, 1, stamp))
        turn.accept(topic, event, event["metadata"])
    actions = _commit(turn, node, joint_cmd=1, gripper_cmd=1)
    joint = _values(actions[0][1])
    assert joint[-1] < HOME[-1], "the joint command closed the fingers one step"
    np.testing.assert_allclose(_finger_target(actions), joint[LIMITS.n_arm_dof :], atol=1e-7)


def test_a_command_the_driver_side_refuses_is_not_the_next_rate_reference(tmp_path):
    """THR-5 / THR-6: a command the gateway released and the driver side
    then refused was never applied. The bridge gets the hold, and the next
    turn is limited against the target that was applied, not the refused
    one."""
    wild = HOME.copy()
    wild[0] += 2.0
    node, _ = _node(tmp_path, [])
    node._verifier._nonce = "another-epoch"  # the driver side no longer accepts this gateway
    np.testing.assert_array_equal(_values(node.admit(_event("joint_cmd", wild))), HOME)
    _close_turn(node)
    np.testing.assert_array_equal(node._gateway.reference()[0], HOME)
    rows = _rows(tmp_path, RECEIPTS_NAME)
    assert [(r["decision"], r["reason"]) for r in rows] == [
        ("driver_rejected", "wrong_epoch_nonce")
    ]


def test_a_shutdown_commit_that_arrives_before_its_commands_still_applies(tmp_path):
    """THR-8: the commit may arrive first and wait for the turn's commands.
    The bridge keeps the shutdown flag until the turn finishes, and so does
    the wrapper."""
    node, _ = _node(tmp_path, [])
    stamp = TurnStamp(1, 5, NOW)
    turn = BridgeTurn(stamp)
    assert _commit(turn, node, shutdown=True, joint_cmd=1) is None
    event = node.admit(_turn_event("joint_cmd", _near_home(), 1, stamp))
    turn.accept("joint_cmd", event, event["metadata"])
    assert turn.ready_to_commit
    ((_, last),) = turn.finish()
    np.testing.assert_array_equal(_values(last), HOME)
    assert [r["reason"] for r in _rows(tmp_path, RECEIPTS_NAME)] == ["bridge_shutdown"]


def _fold_commit(stamp, names, counts):
    metadata = {**stamp.metadata(), "expected_inputs": names, "expected_counts": counts}
    return {"type": "INPUT", "id": "turn_commit", "value": None, "metadata": metadata}


@pytest.mark.parametrize(
    ("names", "counts"),
    [
        (["foo"], [1]),
        (["gripper_cmd"], [-1]),
        (["joint_cmd", "joint_cmd"], [1, 1]),
        (["joint_cmd", "gripper_cmd"], [0, 0]),
        (["gripper_cmd"], [1, 1]),
        ("gripper_cmd", [1]),
    ],
    ids=["unknown", "negative", "repeated", "unsorted", "lengths", "not_lists"],
)
def test_a_malformed_commit_in_a_turn_with_the_fingers_apart_stops_the_bridge(
    tmp_path, names, counts
):
    """THR-7: the wrapper holds the commit of a turn that opens with the
    fingers apart, so it refuses a malformed one as the bridge's own turn
    does. It never waits for inputs that cannot come."""
    node, _ = _node(tmp_path, [])
    _, turn_id = _spread(node, turns=2)
    with pytest.raises(ProtocolError):
        node.route(node.admit(_fold_commit(TurnStamp(1, turn_id, _at(turn_id)), names, counts)))


@pytest.mark.parametrize("late", ["gripper_cmd", "turn_commit", "joint_cmd"])
def test_nothing_is_accepted_after_a_folded_turn_is_complete(tmp_path, late):
    """THR-7: once the wrapper has handed the bridge the commit of a folded
    turn, a further command or commit for that turn stops the bridge, as it
    does in the bridge's own turn."""
    node, _ = _node(tmp_path, [])
    _, turn_id = _spread(node, turns=2)
    stamp = TurnStamp(1, turn_id, _at(turn_id))
    assert node.route(node.admit(_turn_event("gripper_cmd", [0.0], 1, stamp))) == []
    handed = node.route(node.admit(_fold_commit(stamp, ["gripper_cmd"], [1])))
    assert [event["id"] for event in handed] == ["joint_cmd", "turn_commit"]
    extra = (
        _fold_commit(stamp, ["gripper_cmd"], [1])
        if late == "turn_commit"
        else _turn_event(late, [0.0] if late == "gripper_cmd" else HOME, 2, stamp)
    )
    with pytest.raises(ProtocolError, match="after the turn's commit"):
        node.route(node.admit(extra))


@pytest.mark.parametrize("with_joint", [True, False], ids=["mixed", "gripper_only"])
@pytest.mark.parametrize("env_id", [7, 0.0, True, "0"])
def test_a_gripper_command_kept_from_the_bridge_has_its_environment_checked_as_the_bridge_does(
    tmp_path, env_id, with_joint
):
    """THR-7: the bridge's turn takes an environment id only as a plain
    integer inside the range, so 0.0 and True are refused although Python
    counts them equal to 0. The wrapper refuses the same values for a
    gripper command it keeps from the bridge, with or without a joint
    command in the turn."""
    stamp = TurnStamp(1, 9, NOW)
    reference = _turn_event("gripper_cmd", [0.0], 1, stamp)
    reference["metadata"]["env_id"] = env_id
    with pytest.raises(ProtocolError, match="env_id"):
        BridgeTurn(stamp).accept("gripper_cmd", reference, reference["metadata"])
    node, _ = _node(tmp_path, [])
    stood, turn_id = _spread(node, turns=2)
    stamp = TurnStamp(1, turn_id, _at(turn_id))
    gripper = _turn_event("gripper_cmd", [0.0], 1, stamp)
    gripper["metadata"]["env_id"] = env_id
    node.route(node.admit(gripper))
    names = ["gripper_cmd"]
    if with_joint:
        node.route(node.admit(_turn_event("joint_cmd", stood, 1, stamp)))
        names.append("joint_cmd")
    with pytest.raises(ProtocolError, match="env_id"):
        node.route(node.admit(_fold_commit(stamp, names, [1] * len(names))))


def test_a_gripper_command_kept_from_the_bridge_may_name_environment_zero(tmp_path):
    """THR-7: the plain integer 0 is the one environment there is."""
    node, _ = _node(tmp_path, [])
    _, turn_id = _spread(node, turns=2)
    stamp = TurnStamp(1, turn_id, _at(turn_id))
    gripper = _turn_event("gripper_cmd", [0.0], 1, stamp)
    gripper["metadata"]["env_id"] = 0
    node.route(node.admit(gripper))
    handed = node.route(node.admit(_fold_commit(stamp, ["gripper_cmd"], [1])))
    assert [event["id"] for event in handed] == ["joint_cmd", "turn_commit"]


@pytest.mark.parametrize("failure", ["driver", "record"])
def test_a_folded_command_that_is_not_admitted_moves_nothing(tmp_path, failure):
    """THR-6 / THR-7 / THR-8: when the driver side refuses a folded command,
    or its receipt cannot be written, the bridge is given the applied target
    again, exactly, and the rate reference stays there."""
    node, receipts = _node(tmp_path, [])
    stood, turn_id = _spread(node)
    if failure == "driver":
        node._verifier._nonce = "another-epoch"
    else:
        receipts.close()
    move = stood.copy()
    move[0] += 0.001
    ((kind, applied),) = _run_turn(node, turn_id, [("joint_cmd", move), ("gripper_cmd", [0.0])])
    assert kind == "joint_cmd"
    np.testing.assert_array_equal(applied, stood)
    np.testing.assert_array_equal(node._gateway.reference()[0], stood)
    if failure == "driver":
        rejected = _rows(tmp_path, RECEIPTS_NAME)[-1]
        assert (rejected["decision"], rejected["channel"]) == ("driver_rejected", "joint_cmd")
        assert [r["channel"] for r in rejected["requests"]] == ["joint_cmd", "gripper_cmd"]


def _settled_with_a_finger_ahead(node):
    """Reset, then two commands the bridge drops while the arm settles, each
    closing one finger by a joint allowance. Returns the guard's reference:
    home with that finger two joint allowances (1.0 mm) closed."""
    _run_turn(node, 1, [("reset", [3.0, 0.0])])
    guard = HOME
    for turn_id in (2, 3):
        guard, _ = clamp_joint_cmd(_apart(1.0), guard, LIMITS, False)
        _run_turn(node, turn_id, [("joint_cmd", guard)])
    return guard


def test_a_finger_moved_by_a_joint_command_is_measured_with_the_joint_allowance(tmp_path):
    """THR-8: the first joint command applied after a settle moves one
    finger 1.0 mm, with no gripper command in the turn. The joint channel
    allows a finger 0.5 mm a step, so the step is recorded as two
    allowances. Measured with the gripper channel's larger allowance it
    would pass unrecorded."""
    node, _ = _node(tmp_path, [], settle_ticks=2)
    guard = _settled_with_a_finger_ahead(node)
    ((kind, applied),) = _run_turn(node, 4, [("joint_cmd", guard)])
    assert kind == "joint_cmd"
    np.testing.assert_array_equal(applied, guard)
    assert step_ratio(HOME, guard, LIMITS, gripper=True) < 1.0
    (step,) = [r for r in _rows(tmp_path, RECEIPTS_NAME) if r["decision"] == "step_over_allowance"]
    assert (step["reason"], step["fingers"]) == ("after_reset", "joint_cmd")
    assert step["allowances"] == pytest.approx(2.0, rel=1e-3)


class _LosesStepRows:
    """A receipts file that cannot take a `step_over_allowance` row."""

    def __init__(self, inner):
        self._inner = inner

    def write(self, row):
        return row.get("decision") != "step_over_allowance" and self._inner.write(row)


def test_a_lost_step_row_on_the_last_turn_is_on_record_without_another_command(tmp_path):
    """THR-7 / THR-8: the over-allowance row is written after the physics
    step. When that write fails on the session's last motion, no later
    command would show the stop, so the stop is written to the audit file
    at once, and the safety report fails on it."""
    from aisle.harness.safety_report import build_report, read_session

    node, receipts = _node(tmp_path, [], settle_ticks=2)
    node._receipts = _LosesStepRows(receipts)
    guard = _settled_with_a_finger_ahead(node)
    _run_turn(node, 4, [("joint_cmd", guard)])
    assert not [r for r in _rows(tmp_path, RECEIPTS_NAME) if r["decision"] == "step_over_allowance"]
    last = _rows(tmp_path, AUDIT_NAME)[-1]
    assert (last["decision"], last["reason"]) == ("stop", "receipt_sink_failure")
    (tmp_path / "results.jsonl").write_text("{}\n")
    report = build_report(read_session(tmp_path), "development_check")
    assert not report["ok"] and report["gateway"]["stopped"] is True
    assert any("receipts row could not be written" in p for p in report["problems"])


def test_the_bridge_stops_when_neither_record_can_be_written(tmp_path):
    """THR-7 / THR-8: with the receipts file and the audit file both
    unwritable, nothing can say the session failed, so the bridge stops."""
    node, receipts = _node(tmp_path, [], audit=AuditStream(fail_after=0))
    receipts.close()
    with pytest.raises(RuntimeError, match="neither gateway record"):
        _run_turn(node, 1, [("reset", [3.0, 0.0])])


def test_an_error_that_ends_the_stream_is_not_replaced_by_a_record_failure(tmp_path):
    """THR-8: when the bridge's event stream ends on an error and the
    records cannot be written either, the stream's error is the one raised."""

    class Broken:
        def __iter__(self):
            yield _event("joint_cmd", _near_home())
            raise ProtocolError("the stream broke")

    node, receipts = _node(tmp_path, [], audit=AuditStream(fail_after=0))
    node._raw = Broken()
    receipts.close()
    with pytest.raises(ProtocolError, match="the stream broke"):
        list(node)
