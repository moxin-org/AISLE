"""The G1 driver behind the budget guard in a live, free-running dataflow with
no simulator (HWP-8, BG-1, G1H-3; ADR-g1-driver). The arm is the driver's
loopback double: these are `hardware_dry_run` checks, not robot evidence."""

import json
from pathlib import Path

import numpy as np
import pytest
import yaml

from aisle.nodes.budget_guard import load_limits

pytestmark = pytest.mark.graph

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_NODES = REPO_ROOT / "tests" / "fixtures" / "nodes"
NODES = REPO_ROOT / "src" / "aisle" / "nodes"
LIMITS = load_limits("g1_right")
HOLD_TICKS = 200


def _q(source: str) -> dict:
    return {"source": source, "queue_size": 100}


def with_operator(nodes: list[dict], rearm_s: float = 1000.0) -> list[dict]:
    """The graph with somebody who is there and arms the driver (HLT-5, HLT-6)."""
    driver = next(node for node in nodes if node["id"] == "g1-driver")
    driver["inputs"]["operator_present"] = {"source": "operator/operator_present", "queue_size": 1}
    driver["inputs"]["operator_arm"] = _q("operator/operator_arm")
    operator = {
        "id": "operator",
        "path": str(FIXTURE_NODES / "g1_operator.py"),
        "inputs": {"tick": "dora/timer/millis/50", "bridge_info": _q("g1-driver/bridge_info")},
        "outputs": ["operator_present", "operator_arm"],
        "env": {"OPERATOR_REARM_S": str(rearm_s)},
    }
    return [*nodes, operator]


def _graph(tmp_path: Path, record_out: Path, driver: str, start: str = "", operator=True) -> Path:
    recorded = {
        "joint_state": "g1-driver/joint_state",
        "bridge_info": "g1-driver/bridge_info",
        "reset_refused": "g1-driver/reset_refused",
        "joint_cmd_safe": "budget-guard/joint_cmd_safe",
        "violation": "budget-guard/violation",
    }
    nodes = [
        {
            "id": "script",
            "path": str(FIXTURE_NODES / "g1_script.py"),
            "inputs": {"tick": "dora/timer/millis/10", "joint_state": "g1-driver/joint_state"},
            "outputs": ["joint_cmd", "gripper_cmd", "reset"],
            "env": {
                "SCRIPT_HOLD_TICKS": str(HOLD_TICKS),
                "SCRIPT_POSE": ",".join(str(v) for v in LIMITS.fallback_qpos),
            },
        },
        {
            "id": "budget-guard",
            "path": str(NODES / "budget_guard.py"),
            "inputs": {
                "tick": "dora/timer/millis/5000",
                "joint_cmd": _q("script/joint_cmd"),
                "gripper_cmd": _q("script/gripper_cmd"),
                "joint_state": "g1-driver/joint_state",
            },
            "outputs": ["joint_cmd_safe", "gripper_cmd_safe", "violation", "guard_stats"],
            "env": {"AISLE_EMBODIMENT": "g1_right", "AISLE_GUARD_START": start},
        },
        {
            "id": "g1-driver",
            "path": str(NODES / driver),
            "inputs": {
                "tick": "dora/timer/millis/10",
                "joint_cmd": _q("budget-guard/joint_cmd_safe"),
                "gripper_cmd": _q("budget-guard/gripper_cmd_safe"),
                "reset": _q("script/reset"),
            },
            "outputs": ["joint_state", "gripper_state", "bridge_info", "reset_refused"],
            "env": {
                "AISLE_G1_NETWORK_INTERFACE": "loopback",
                "AISLE_G1_GRIPPER_PORT": "loopback",
                "AISLE_GATEWAY_RECORDS": str(tmp_path),  # read by gated_g1.py only
            },
        },
        {
            "id": "recorder",
            "path": str(FIXTURE_NODES / "recorder.py"),
            "inputs": {topic: _q(source) for topic, source in recorded.items()},
            "env": {"RECORDER_OUT": str(record_out), "RECORDER_DURATION_S": "6"},
        },
    ]
    if operator:
        nodes = with_operator(nodes, rearm_s=0.8)  # after the script's reset
    graph = tmp_path / "dataflow.yaml"
    graph.write_text(yaml.safe_dump({"nodes": nodes}, sort_keys=False))
    return graph


@pytest.fixture(params=["g1_driver.py", "gated_g1.py"])
def records(request, tmp_path, dataflow):
    """The same graph with the plain driver and with the gateway in front."""
    out = tmp_path / "records.jsonl"
    dataflow.run_until_settled(_graph(tmp_path, out, request.param), out, deadline_s=60)
    return dataflow.read(out)


def _arm(records) -> tuple[np.ndarray, np.ndarray]:
    rows = [r for r in records if r["id"] == "joint_state"]
    times = np.array([r["metadata"]["sim_time_ns"] for r in rows]) / 1e9
    return times, np.array([r["values"][:7] for r in rows])


def test_the_arm_reaches_the_commanded_pose_through_the_guard(records):
    """HWP-8, BG-1: guard output drives the driver with no simulator."""
    _, arm = _arm(records)
    assert np.abs(arm - LIMITS.fallback_qpos[:7]).max(axis=1).min() < 1e-3


def test_an_arm_that_starts_away_from_home_keeps_the_speed_limit(records):
    """BG-2, G1H-3: without BG-6 the guard limits speed from the home pose it
    assumes, not from where the arm is. The driver limits the way there anyway."""
    times, arm = _arm(records)
    assert np.abs(arm[0] - LIMITS.fallback_qpos[:7]).max() > 0.5  # it does start away
    window = 10  # 0.1 s, so timer jitter does not count as speed
    speed = np.abs(arm[window:] - arm[:-window]) / (times[window:] - times[:-window])[:, None]
    assert speed.max() <= max(LIMITS.qdot_max[:7]) * 1.1


def test_silence_ends_the_lease_and_only_the_operator_brings_the_arm_back(records):
    """G1H-3, TC-6, HLT-6: the reason leaves the process and the reset is refused."""
    infos = [json.loads(r["text"]) for r in records if r["id"] == "bridge_info"]
    states = [(info["armed"], (info["reason"] or "").partition(":")[0]) for info in infos]
    changes = [s for s, before in zip(states, [None, *states], strict=False) if s != before]
    assert changes == [(False, "disarmed"), (True, ""), (False, "lease_expired"), (True, "")]
    (refused,) = [r["metadata"] for r in records if r["id"] == "reset_refused"]
    assert refused["request_id"] == "r1" and "operator_arm" in refused["reason"]


@pytest.mark.parametrize("driver", ["g1_driver.py", "gated_g1.py"])
def test_without_an_operator_nothing_moves(tmp_path, dataflow, driver):
    """HLT-5, HLT-6, HLT-7: whatever the graph sends, plain reset included."""
    out = tmp_path / "records.jsonl"
    path = _graph(tmp_path, out, driver, operator=False)
    dataflow.run_until_settled(path, out, deadline_s=60)
    records = dataflow.read(out)
    assert len([r for r in records if r["id"] == "joint_cmd_safe"]) > HOLD_TICKS
    assert [r for r in records if r["id"] == "reset_refused"]
    _, arm = _arm(records)
    assert np.abs(arm - arm[0]).max() < 1e-6


@pytest.mark.parametrize("records", ["gated_g1.py"], indirect=True)
def test_the_gateway_records_every_command_the_guard_sent(records, tmp_path):
    """THR-8: none is lost before the gateway, and releases match receipts."""
    audit, receipts = (
        [json.loads(line) for line in (tmp_path / name).read_text().splitlines()]
        for name in ("actuation-audit.jsonl", "actuation-receipts.jsonl")
    )
    released = [r["payload_hash"] for r in audit if r["decision"] == "released"]
    applied = [r["payload_hash"] for r in receipts if r["decision"] == "receipt"]
    assert len(applied) > HOLD_TICKS / 2 and applied == released
    arrived = [r for r in audit if r["decision"] == "arrival"]
    sent = [r for r in records if r["id"] == "joint_cmd_safe"]
    assert len(arrived) >= len(sent) > HOLD_TICKS  # the recorder leaves first
    skipped = {r["reason"] for r in receipts if r["decision"] == "not_forwarded"}
    assert skipped <= {"superseded", "driver_released", "shutdown"}
    assert not {r["decision"] for r in audit} & {"hold", "refuse", "stop"}
    assert "reset" in {r["decision"] for r in receipts}


def test_the_guard_lets_nothing_through_to_an_arm_away_from_home(tmp_path, dataflow):
    """BG-6 (#712): as a hardware graph runs it. The arm is never taken."""
    out = tmp_path / "records.jsonl"
    graph = _graph(tmp_path, out, "gated_g1.py", start="measured")
    dataflow.run_until_settled(graph, out, deadline_s=60)
    records = dataflow.read(out)
    assert not [r for r in records if r["id"] == "joint_cmd_safe"]
    refusals = [json.loads(r["text"])["reason"] for r in records if r["id"] == "violation"]
    assert refusals == ["not_at_home"]
    _, arm = _arm(records)
    assert np.abs(arm - arm[0]).max() < 1e-6


@pytest.mark.parametrize("driver", ["g1_driver.py", "gated_g1.py"])
def test_a_halt_in_a_live_graph_holds_the_arm_after_its_producer_left(tmp_path, dataflow, driver):
    """HLT-1, HLT-2, HLT-4, HWP-23: in motion, with a broken second request, while
    the commands go on, stop for longer than the lease and ask for a plain reset."""
    out = tmp_path / "records.jsonl"
    path = _graph(tmp_path, out, driver)
    graph = yaml.safe_load(path.read_text())
    nodes = {node["id"]: node for node in graph["nodes"]}
    nodes["g1-driver"]["inputs"]["halt"] = _q("halt/halt")
    nodes["g1-driver"]["outputs"].append("halt_done")
    nodes["recorder"]["inputs"]["halt_done"] = _q("g1-driver/halt_done")
    nodes["recorder"]["env"]["RECORDER_DURATION_S"] = "4"
    nodes["script"]["env"]["SCRIPT_HOLD_TICKS"] = "150"
    halt = {
        "id": "halt",
        "path": str(FIXTURE_NODES / "g1_halt.py"),
        "inputs": {"joint_state": _q("g1-driver/joint_state")},
        "outputs": ["halt"],
        "env": {"HALT_AFTER_STATES": "70"},
    }
    path.write_text(yaml.safe_dump({"nodes": [*graph["nodes"], halt]}, sort_keys=False))
    dataflow.run_until_settled(path, out, deadline_s=60)

    records = dataflow.read(out)
    answers = [json.loads(r["text"]) for r in records if r["id"] == "halt_done"]
    assert [(a["halt_id"], a["outcome"]) for a in answers] == [("h1", "held"), (None, "held")]
    times, arm = _arm(records)
    held = arm[times * 1e9 >= answers[0]["t_at_rest_ns"]]
    assert len(held) > 100 and np.abs(held - held[0]).max() < 1e-6
    assert np.abs(held[0] - LIMITS.fallback_qpos[:7]).max() > 0.1  # it was on its way
    reasons = [json.loads(r["text"])["reason"] for r in records if r["id"] == "bridge_info"]
    refused = [r["metadata"]["reason"] for r in records if r["id"] == "reset_refused"]
    assert len(refused) == 1 and "operator_reset" in refused[0]
    assert "halted" in reasons[-1] and not any("lease" in (r or "") for r in reasons)
