"""The operator's keyboard and the SO-101 driver in a live dataflow (SPEC 560
HLT-1, HLT-2, HLT-4 to HLT-6). The arm is the driver's loopback double:
`hardware_dry_run`, not robot evidence."""

import json

import numpy as np
import pytest
import yaml
from test_g1_loopback_graph import FIXTURE_NODES, NODES, _q
from test_g1_operator_graph import Terminal

pytestmark = pytest.mark.graph

POSE = [1.5, 0.0, 0.0, 0.0, 0.0, 0.0]


def _run(tmp_path, dataflow, terminal: Terminal, halts: int) -> list[dict]:
    out = tmp_path / "records.jsonl"
    recorded = ("joint_state", "bridge_info", "halt_done")
    from_operator = ("halt", "operator_reset", "operator_arm")
    nodes = [
        {
            "id": "script",
            "path": str(FIXTURE_NODES / "g1_script.py"),
            "inputs": {"tick": "dora/timer/millis/10", "joint_state": "so101-driver/joint_state"},
            "outputs": ["joint_cmd", "gripper_cmd", "reset"],
            "env": {
                "SCRIPT_HOLD_TICKS": "100000",
                "SCRIPT_POSE": ",".join(map(str, POSE)),
            },
        },
        {
            "id": "budget-guard",
            "path": str(NODES / "budget_guard.py"),
            "inputs": {
                "tick": "dora/timer/millis/5000",
                "joint_cmd": _q("script/joint_cmd"),
                "gripper_cmd": _q("script/gripper_cmd"),
                "joint_state": "so101-driver/joint_state",
            },
            "outputs": ["joint_cmd_safe", "gripper_cmd_safe", "violation", "guard_stats"],
            "env": {"AISLE_EMBODIMENT": "so101"},
        },
        {
            "id": "so101-driver",
            "path": str(NODES / "so101_driver.py"),
            "inputs": {
                "tick": "dora/timer/millis/10",
                "joint_cmd": _q("budget-guard/joint_cmd_safe"),
                "gripper_cmd": _q("budget-guard/gripper_cmd_safe"),
                "reset": _q("script/reset"),
                **{port: _q(f"operator-stop/{port}") for port in from_operator},
                "operator_present": {"source": "operator-stop/operator_present", "queue_size": 1},
            },
            "outputs": [
                "joint_state",
                "gripper_state",
                "bridge_info",
                "reset_refused",
                "halt_done",
            ],
            "env": {"AISLE_SO101_PORT": "loopback"},
        },
        {
            "id": "operator-stop",
            "path": "dynamic",
            "inputs": {port: _q(f"so101-driver/{port}") for port in ("halt_done", "bridge_info")},
            "outputs": [*from_operator, "operator_present"],
        },
        {
            "id": "recorder",
            "path": str(FIXTURE_NODES / "recorder.py"),
            "inputs": {topic: _q(f"so101-driver/{topic}") for topic in recorded},
            "env": {
                "RECORDER_OUT": str(out),
                "RECORDER_DURATION_S": "1",
                "RECORDER_AWAIT": f"halt_done:{halts}",
            },
        },
    ]
    path = tmp_path / "dataflow.yaml"
    path.write_text(yaml.safe_dump({"nodes": nodes}, sort_keys=False))
    terminal.start()
    try:
        dataflow.run_until_settled(path, out, deadline_s=90)
    except AssertionError as stalled:
        raise AssertionError(f"{terminal.failure}; screen: {terminal.screen}") from stalled
    terminal.join(timeout=15)
    assert terminal.failure is None, terminal.failure
    return dataflow.read(out)


def _arm(records) -> tuple[np.ndarray, np.ndarray]:
    rows = [r for r in records if r["id"] == "joint_state"]
    times = np.array([r["metadata"]["sim_time_ns"] for r in rows])
    return times, np.array([r["values"][:5] for r in rows])


def test_the_operator_arms_halts_resets_and_halts_again_by_leaving(tmp_path, dataflow):
    """HLT-1, HLT-2, HLT-4, HLT-6: nothing moves before `arm` nor after the reset,
    although the commands never stop."""
    terminal = Terminal()
    records = _run(tmp_path, dataflow, terminal, halts=2)
    first, second = [json.loads(r["text"]) for r in records if r["id"] == "halt_done"]
    assert (first["outcome"], second["outcome"]) == ("held", "released")
    t, arm = _arm(records)
    before = arm[t < terminal.armed_ns]
    assert len(before) > 40 and np.abs(before - before[0]).max() < 1e-6
    held = arm[(t >= first["t_at_rest_ns"]) & (t <= second["t_received_ns"])]
    assert len(held) > 120 and np.abs(held - held[0]).max() < 1e-6
    assert held[0][0] > 0.1  # it had moved; a stop in full motion is a unit test


def test_a_console_that_is_killed_halts_the_arm(tmp_path, dataflow):
    """HLT-5: SIGKILL, so it can send nothing. The driver misses it."""
    terminal = Terminal(killed=True)
    records = _run(tmp_path, dataflow, terminal, halts=1)
    (answer,) = [json.loads(r["text"]) for r in records if r["id"] == "halt_done"]
    assert answer["halt_id"].startswith("operator-absent-") and answer["outcome"] == "held"
    assert 0.8e9 < answer["t_received_ns"] - terminal.killed_ns < 1.3e9
    t, arm = _arm(records)
    held = arm[t >= answer["t_at_rest_ns"]]
    assert len(held) > 50 and np.abs(held - held[0]).max() < 1e-6
