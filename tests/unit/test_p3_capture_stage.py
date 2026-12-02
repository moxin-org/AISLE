"""The staged participant graph composes with executor capture; nothing is launched."""

import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests/unit"))

pytestmark = pytest.mark.unit
PRIVATE = {"verifier-oracle", "rollout-client"}


@pytest.fixture
def instrumented(tmp_path, monkeypatch):
    from test_p3_graph_stage import config

    from aisle.harness.p3_graph_stage import stage_graph
    from aisle.harness.rollout import instrumented_graph

    path, digest = config(tmp_path)
    stage = tmp_path / "staged"
    stage_graph(root=ROOT, output=stage, config=path, config_sha256=digest)
    staged = yaml.safe_load((stage / "graph.yaml").read_text())
    monkeypatch.setenv("AISLE_EXECUTION_CAPTURE", "1")
    run = tmp_path / "run"
    run.mkdir()
    launch = yaml.safe_load(instrumented_graph(stage / "graph.yaml", ROOT, run).read_text())
    return staged, {node["id"]: node for node in launch["nodes"]}


def _sources(node):
    return {
        edge["source"] if isinstance(edge, dict) else edge
        for edge in (node.get("inputs") or {}).values()
    }


def test_capture_binds_the_fixed_library_executor_and_nothing_else(instrumented):
    """HAR-4, CON-5: only the fixed-library executor is captured, under its staged inputs."""
    _, nodes = instrumented
    bound = [
        i for i, n in nodes.items() if "AISLE_EXECUTION_CAPTURE_CONFIG" in (n.get("env") or {})
    ]
    assert bound == ["ik-trajectory"]
    capture = json.loads(nodes["ik-trajectory"]["env"]["AISLE_EXECUTION_CAPTURE_CONFIG"])
    assert capture["node_id"] == "ik-trajectory"
    assert set(capture["inputs"].values()) == _sources(nodes["ik-trajectory"])
    assert capture["skill"]["sources"]


def test_instrumentation_changes_no_participant_or_motion_edge(instrumented):
    """VAL-5, BG-1: capture adds a recorder only; host inputs and guard routes are unchanged."""
    staged, nodes = instrumented
    before = {node["id"]: _sources(node) for node in staged["nodes"]}
    assert set(nodes) == set(before) | {"trace-recorder"}
    for node_id, sources in before.items():
        assert _sources(nodes[node_id]) == sources, node_id
    assert not any(s.startswith("trace-recorder/") for n in nodes.values() for s in _sources(n))
    # every command-bearing input of the simulator comes from the guard, none from the executor
    simulator = _sources(nodes["dora-genesis"])
    assert {s for s in simulator if "cmd" in s} == {
        "budget-guard/joint_cmd_safe",
        "budget-guard/gripper_cmd_safe",
    }
    assert not {s for s in simulator if s.split("/")[0] in {"ik-trajectory", "p3-task-host"}}
    assert not {s.split("/")[0] for s in _sources(nodes["p3-task-host"])} & PRIVATE


def test_recorder_retains_host_and_guard_streams_for_both_arms(instrumented):
    """HAR-4, VAL-5: the raw record holds the host's public topics and both guard outputs."""
    from p3_evidence import ALLOWED, GUARD

    _, nodes = instrumented
    recorded = _sources(nodes["trace-recorder"])
    host = {"robot_msg", "target_request", "return_request", "episode_feedback"}
    assert {"p3-task-host/" + topic for topic in host} <= recorded
    assert GUARD <= recorded and "ik-trajectory/joint_cmd" in recorded
    # the policy projection admits the host's public topics and no private producer
    assert {"p3-task-host__" + topic for topic in host} <= ALLOWED
    assert not any(name.split("__")[0] in PRIVATE for name in ALLOWED)
    assert "dora-genesis__oracle_state" not in ALLOWED


def test_policy_projection_of_the_staged_run_excludes_private_streams(instrumented):
    """VAL-5: private streams are recorded for the controller and never projected.

    The projection is a fixed allowlist with no arm parameter, so it cannot differ
    between arms; this test pins what it keeps out for the staged graph.
    """
    from p3_evidence import ALLOWED

    _, nodes = instrumented
    recorded = {s.replace("/", "__") for s in _sources(nodes["trace-recorder"])}
    visible = recorded & ALLOWED
    assert visible and not any(name.split("__")[0] in PRIVATE for name in visible)
    assert {
        "verifier-oracle__episode_result",
        "rollout-client__episode_goal",
        "dora-genesis__oracle_state",
    } <= recorded - visible
