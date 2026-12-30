"""The G1 calibration end to end in real time: motion node, guard, driver and
its log, then the fit (HWP-8, BG-1; ADR-g1-driver). The arm is simulated:
`hardware_dry_run`, not robot evidence. The motion alone takes 117 s."""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml
from test_g1_loopback_graph import with_operator

from aisle.hardware.sysid_rehearsal import random_truth

pytestmark = pytest.mark.graph

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_NODES = REPO_ROOT / "tests" / "fixtures" / "nodes"
SRC = REPO_ROOT / "src" / "aisle"


def _q(source: str) -> dict:
    return {"source": source, "queue_size": 100}


def _run(
    tmp_path: Path, dataflow, start_offset=0.0, blocked=False, gated=False
) -> tuple[dict, Path]:
    """The motion node's own verdict, and the driver's log."""
    out, log = tmp_path / "records.jsonl", tmp_path / "bus.jsonl"
    nodes = [
        {
            "id": "g1-sysid",
            "path": str(SRC / "hardware" / "sysid_node.py"),
            "inputs": {
                "tick": "dora/timer/millis/10",
                "joint_state": "g1-driver/joint_state",
                "bridge_info": _q("g1-driver/bridge_info"),
                "violation": _q("budget-guard/violation"),
            },
            "outputs": ["joint_cmd", "result"],
        },
        {
            "id": "budget-guard",
            "path": str(SRC / "nodes" / "budget_guard.py"),
            "inputs": {
                "tick": "dora/timer/millis/5000",
                "joint_cmd": _q("g1-sysid/joint_cmd"),
                "joint_state": "g1-driver/joint_state",
            },
            "outputs": ["joint_cmd_safe", "gripper_cmd_safe", "violation", "guard_stats"],
            "env": {"AISLE_EMBODIMENT": "g1_right", "AISLE_GUARD_START": "measured"},
        },
        {
            "id": "g1-driver",
            "path": str(FIXTURE_NODES / "g1_rehearsal_driver.py"),
            "inputs": {
                "tick": "dora/timer/millis/10",
                "joint_cmd": _q("budget-guard/joint_cmd_safe"),
            },
            "outputs": ["joint_state", "gripper_state", "bridge_info", "reset_refused"],
            "env": {
                "AISLE_G1_BUS_LOG": str(log),
                "REHEARSAL_START_OFFSET": str(start_offset),
                "REHEARSAL_BLOCKED": str(int(blocked)),
                "REHEARSAL_GATED": str(int(gated)),
                "AISLE_GATEWAY_RECORDS": str(tmp_path),
            },
        },
        {
            "id": "recorder",
            "path": str(FIXTURE_NODES / "recorder.py"),
            "inputs": {
                "result": _q("g1-sysid/result"),
                "gripper_state": _q("g1-driver/gripper_state"),
            },
            "env": {
                "RECORDER_OUT": str(out),
                "RECORDER_DURATION_S": "2",
                "RECORDER_AWAIT": "result:1",
            },
        },
    ]
    graph = tmp_path / "dataflow.yaml"
    graph.write_text(yaml.safe_dump({"nodes": with_operator(nodes)}, sort_keys=False))
    dataflow.run_until_settled(graph, out, deadline_s=240)
    result = next(r for r in dataflow.read(out) if r["id"] == "result")
    return json.loads(result["text"]), log


def test_the_calibration_recovers_the_arm_it_was_not_told(tmp_path, dataflow):
    """HWP-8: the tolerances of the offline rehearsal, with real timer jitter and
    with the actuation gateway in the driver, which refuses unstamped commands."""
    result, log = _run(tmp_path, dataflow, gated=True)
    assert result == {"ok": True, "reason": None}
    run = subprocess.run(
        [sys.executable, REPO_ROOT / "tools" / "g1_sysid.py", "fit", log],
        capture_output=True,
        text=True,
    )
    found = json.loads(run.stdout)
    assert found["ok"], found
    assert found["evidence"] == "hardware_dry_run"
    joints, truth = list(found["joints"].values()), random_truth(1)
    for name, real in (("inertia_kg_m2", truth.inertia), ("coulomb_nm", truth.coulomb)):
        assert [j[name] for j in joints] == pytest.approx(real.tolist(), rel=0.15), name
    latency = np.array([j["latency_s"] for j in joints])
    assert latency == pytest.approx(np.full(7, truth.round_trip_s), abs=0.003)


def test_an_arm_away_from_home_is_never_moved(tmp_path, dataflow):
    """#712, G1H-3: refused before the first command, so the log has none."""
    result, log = _run(tmp_path, dataflow, start_offset=0.3)
    assert not result["ok"] and "home" in result["reason"]
    assert [json.loads(line)["source"] for line in log.read_text().splitlines()] == ["simulated"]


def test_a_blocked_arm_ends_the_motion_and_is_released(tmp_path, dataflow):
    """HWP-8, G1H-3: the node falls silent and the driver lets go gradually."""
    result, log = _run(tmp_path, dataflow, blocked=True)
    assert not result["ok"] and "does not follow" in result["reason"]
    weights = np.array([json.loads(line)["weight"] for line in log.read_text().splitlines()[1:]])
    assert len(weights) < 1000 and weights.max() == 1.0
    assert weights[-1] < 0.05 and np.abs(np.diff(weights)).max() < 0.05
