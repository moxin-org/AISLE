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

from aisle.harness.gateway_wire import (
    DriverVerifier,
    FileAuditStream,
    LiveGateway,
    mint_capability,
)
from aisle.harness.validate import validate
from aisle.nodes.budget_guard import clamp_joint_cmd, load_limits
from aisle.nodes.gated_genesis import (
    AUDIT_NAME,
    RECEIPTS_NAME,
    GatedNode,
    check_supported,
    record_dir,
)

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


def _node(tmp_path, events):
    capability = mint_capability("env-test")
    gateway = LiveGateway(capability, LIMITS, FileAuditStream(tmp_path / AUDIT_NAME))
    verifier = DriverVerifier(capability, home=HOME)
    receipts = FileAuditStream(tmp_path / RECEIPTS_NAME)
    return GatedNode(FakeNode(events), gateway, verifier, receipts), receipts


def _values(event):
    return event["value"].to_numpy(zero_copy_only=False)


def _rows(tmp_path, name):
    return [json.loads(line) for line in (tmp_path / name).read_text().splitlines()]


def _near_home(delta=0.001):
    out = HOME.copy()
    out[0] += delta
    return out


def test_a_safe_command_reaches_the_bridge_untouched(tmp_path):
    """THR-5: a command the gateway passes is the very event the bridge
    would have received without the gateway."""
    event = _event("joint_cmd", _near_home(), turn_id=4)
    node, _ = _node(tmp_path, [event])
    (out,) = list(node)
    assert out is event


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
    out = list(node)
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
    out = list(node)
    assert out[1] is events[1]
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
    first, second = list(node)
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
    out = list(node)
    np.testing.assert_array_equal(_values(out[39]), away)
    expected, _ = clamp_joint_cmd(away, HOME, LIMITS, False)
    np.testing.assert_array_equal(_values(out[-1]), expected)
    assert not np.array_equal(expected, away), "the stale command must be limited"


@pytest.mark.parametrize(
    "env", [{"AISLE_EMBODIMENT": "mobile"}, {"AISLE_N_ENVS": "2"}], ids=["mobile", "two_envs"]
)
def test_unsupported_configurations_are_refused_at_start(env):
    """THR-5 / THR-7: the gateway keeps one rate reference and has no base
    channel, so it refuses a mobile base or several environments instead of
    limiting them wrongly."""
    with pytest.raises(SystemExit):
        check_supported(env)
    check_supported({})
    check_supported({"AISLE_EMBODIMENT": "so101", "AISLE_N_ENVS": "1"})


def test_every_receipt_has_a_gateway_decision(tmp_path):
    """THR-8: the audit and the receipts reconcile by correlation id; no
    command is applied without a prior gateway decision on disk."""
    events = [_event("joint_cmd", _near_home(0.001 * (i + 1)), NOW + i) for i in range(5)]
    events.append(_event("gripper_cmd", [0.0], NOW + 5))
    events.append(_event("joint_cmd", np.zeros(3), NOW + 6))  # refused: no receipt
    node, _ = _node(tmp_path, events)
    list(node)
    audit, receipts = _rows(tmp_path, AUDIT_NAME), _rows(tmp_path, RECEIPTS_NAME)
    decided = {r["correlation_id"] for r in audit if r["decision"] in ("pass", "clamp")}
    assert len(receipts) == 6 and all(r["decision"] == "receipt" for r in receipts)
    assert {r["correlation_id"] for r in receipts} == decided
    assert any(r["decision"] in ("refuse", "hold") for r in audit)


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
