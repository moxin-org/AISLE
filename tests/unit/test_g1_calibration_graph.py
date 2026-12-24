"""The operator's calibration graph as committed (HWP-2, BG-1, THR-5;
docs/hardware/g1/calibration-procedure.md)."""

from pathlib import Path

import pytest
import yaml
from cli_helpers import run_json

pytestmark = pytest.mark.unit

GRAPH = Path(__file__).resolve().parents[2] / "graphs" / "g1_calibration.yaml"


def _nodes() -> dict:
    return {node["id"]: node for node in yaml.safe_load(GRAPH.read_text())["nodes"]}


def test_the_committed_graph_never_names_a_real_arm():
    """HWP-8: running it as it stands moves nothing."""
    env = _nodes()["gated-g1"]["env"]
    assert env["AISLE_G1_NETWORK_INTERFACE"] == env["AISLE_G1_GRIPPER_PORT"] == "loopback"


def test_the_motion_reaches_the_arm_only_through_the_guard_and_the_gateway():
    """BG-1, THR-5: one path, and the driver at its end is the gated one."""
    nodes = _nodes()
    assert nodes["budget-guard"]["inputs"]["joint_cmd"]["source"] == "g1-sysid/joint_cmd"
    assert nodes["gated-g1"]["inputs"]["joint_cmd"]["source"] == "budget-guard/joint_cmd_safe"
    assert nodes["gated-g1"]["path"].endswith("nodes/gated_g1.py")


def test_the_graph_passes_the_validator_for_the_g1():
    """VAL-5, CAP-1: every node in it has a registry entry."""
    code, report = run_json("aisle.harness.cli", "validate", str(GRAPH), "--embodiment", "g1_right")
    assert code == 0 and report["ok"], report
