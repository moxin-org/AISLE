"""The trace recorder's inputs hold their producer instead of losing a row
(HAR-4, issue #646).

Evidence kind: unit. The effect on a real rollout is measured separately with
tools/trace_gaps_audit.py."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aisle.harness.rollout import instrumented_graph, recorder_input

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def recorder_inputs(tmp_path, **options) -> dict:
    out = instrumented_graph(
        REPO_ROOT / "graphs" / "expert_t0.yaml", REPO_ROOT, tmp_path, **options
    )
    doc = yaml.safe_load(out.read_text())
    return next(n for n in doc["nodes"] if n["id"] == "trace-recorder")["inputs"]


def test_a_recorder_input_is_a_backpressure_queue():
    """HAR-4: the default policy drops the oldest message without a record."""
    assert recorder_input("dora-genesis/joint_state") == {
        "source": "dora-genesis/joint_state",
        "queue_size": 100,
        "queue_policy": "backpressure",
    }


def test_every_recorder_input_of_a_run_graph_is_backpressure(tmp_path):
    """HAR-4: every recorded endpoint, the image topics included, since the
    routing follows the producer's output."""
    inputs = recorder_inputs(tmp_path)
    assert inputs and all(spec["queue_policy"] == "backpressure" for spec in inputs.values())


def test_the_realistic_verifier_endpoints_are_recorded_the_same_way(tmp_path):
    """HAR-4, VER-5: the verdict endpoints added after the recorder exists
    get the same policy."""
    inputs = recorder_inputs(tmp_path, verifier="both", episode_timeout_s=30.0)
    added = {port: spec for port, spec in inputs.items() if port.startswith("verifier-realistic__")}
    assert added and all(spec == recorder_input(spec["source"]) for spec in added.values())
