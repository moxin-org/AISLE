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
from aisle.turns import BridgeTurn, TurnStamp

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
LIMITS = load_limits("franka")
HOME = np.asarray(LIMITS.fallback_qpos, dtype=np.float32)
NOW = 1_000_000_000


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


def test_commands_dropped_while_the_arm_settles_do_not_advance_the_limit(tmp_path):
    """THR-5 / THR-8: for some ticks after a reset the bridge drops what it
    reads. Those commands are given the home hold, get no receipt, and leave
    the rate reference at home: the first command the simulator does receive
    is one legal step from home."""
    settle = 3
    away = HOME.copy()
    away[0] += 2.0
    node, _ = _node(tmp_path, [], settle_ticks=settle)
    _values(node.admit(_event("reset", [3.0, 0.0])))
    _close_turn(node)  # the reset turn itself steps no physics
    for i in range(settle):
        out = node.admit(_event("joint_cmd", away, NOW + i + 1))
        np.testing.assert_array_equal(_values(out), HOME)
        _close_turn(node)
    out = node.admit(_event("joint_cmd", away, NOW + settle + 1))
    one_step, _ = clamp_joint_cmd(away, HOME, LIMITS, False)
    np.testing.assert_array_equal(_values(out), one_step)
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert [(r["decision"], r["reason"]) for r in receipts] == [
        ("reset", "ok"),
        *[("not_forwarded", "reset_settling")] * settle,
        ("receipt", "ok"),
    ]
    decisions = [r["decision"] for r in _rows(tmp_path, AUDIT_NAME)]
    assert decisions.count("arrival") == settle + 1 and decisions.count("clamp") == 1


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
    applies, and each applied target is one legal step from the last one
    applied (home after a reset)."""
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
    last_applied, applied_count = HOME, 0
    for inputs in plan:
        if any(topic == "reset" for topic, _ in inputs):
            bridge.run_turn(inputs)
            last_applied = HOME
            continue
        assert node.settling == bridge.quarantine.held(0)
        target = bridge.run_turn(inputs)
        if target is None:
            continue
        expected, _ = clamp_joint_cmd(away, last_applied, LIMITS, False)
        np.testing.assert_array_equal(target, expected)
        last_applied, applied_count = target, applied_count + 1
    assert applied_count == 4 + 2
    receipts = _rows(tmp_path, RECEIPTS_NAME)
    assert sum(r["decision"] == "receipt" for r in receipts) == applied_count
    settled = [r for r in receipts if r["reason"] == "reset_settling"]
    assert len(settled) == 5 + RESET_SETTLE_TICKS + RESET_SETTLE_TICKS
    arrivals = [r["arrival"] for r in _rows(tmp_path, AUDIT_NAME) if r["decision"] == "arrival"]
    accounted = sorted(r["arrival"] for r in receipts if r["decision"] != "reset")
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
        stamp = TurnStamp(1, turn_id, NOW)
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


def test_a_refused_request_leaves_both_fingers_where_they_were(tmp_path):
    """THR-7: a joint command that would place the two fingers differently
    is held, so the committed fingers are always a pair. The gripper hold
    the bridge is then given for a refused gripper request commands exactly
    those finger positions: nothing moves."""
    apart = _closing(0.5)
    apart[-1] = HOME[-1]
    events = [
        _event("gripper_cmd", [1.0]),
        _event("joint_cmd", apart, NOW + 1),
        _event("gripper_cmd", [np.nan], NOW + 2),
    ]
    node, _ = _node(tmp_path, events)
    out = _drive(node)
    closed = gripper_to_fingers(float(_values(out[0])[0]), LIMITS)
    np.testing.assert_allclose(_values(out[1])[LIMITS.n_arm_dof :], closed, atol=1e-7)
    np.testing.assert_allclose(gripper_to_fingers(float(_values(out[2])[0]), LIMITS), closed)
    assert [r["decision"] for r in _rows(tmp_path, RECEIPTS_NAME)] == ["receipt"]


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
