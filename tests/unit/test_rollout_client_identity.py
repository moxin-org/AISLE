"""The rollout client stores a verdict only for the goal it has outstanding
(TC-6, TC-7, HAR-1): a reply or verdict that names another request, goal or
seed is ignored and never advances the run.

Evidence kind: unit, over a fake dora node."""

from __future__ import annotations

import json
import sys
import types

import numpy as np
import pyarrow as pa
import pytest
from test_rollout_client_node import FakeNode, _inp, tick

pytestmark = pytest.mark.unit


def run(events, monkeypatch, tmp_path, seeds="0"):
    node = FakeNode(events)
    fake_dora = types.ModuleType("dora")
    fake_dora.Node = lambda: node
    monkeypatch.setitem(sys.modules, "dora", fake_dora)
    monkeypatch.setenv("AISLE_SEEDS", seeds)
    monkeypatch.setenv("AISLE_TIER", "T0")
    monkeypatch.setenv("AISLE_RESULTS", str(tmp_path / "episodes.jsonl"))
    monkeypatch.setenv("AISLE_LOCKSTEP", "0")
    monkeypatch.delenv("AISLE_EPISODE_BASE", raising=False)
    monkeypatch.delenv("AISLE_TARGET_MEDS", raising=False)

    from aisle.harness.rollout_client import main

    main()
    path = tmp_path / "episodes.jsonl"
    stored = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return node, stored


def reset_done(episode=0, seed=0, **meta):
    reply = {"sim_time_ns": 7, "request_id": f"reset-{episode:04d}-{seed}", **meta}
    return _inp("reset_done", pa.array(np.array([1], dtype=np.uint32)), reply)


def verdict(goal_id="ep-0000", meta_goal=None, **body):
    result = {"goal_id": goal_id, "status": "success", "failure": None, "verifier": "oracle"}
    return _inp(
        "episode_result",
        pa.array([json.dumps({**result, **body})]),
        {"goal_id": goal_id if meta_goal is None else meta_goal},
    )


def sent(node, topic):
    return [meta for name, _, meta in node.sent if name == topic]


def test_the_verdict_for_the_outstanding_goal_is_stored(monkeypatch, tmp_path):
    """TC-7: the normal case is unchanged, and the cleanup reset follows."""
    node, stored = run([tick(), reset_done(), verdict()], monkeypatch, tmp_path)
    assert [(r["episode"], r["seed"], r["goal_id"]) for r in stored] == [(0, 0, "ep-0000")]
    assert sent(node, "reset")[-1]["request_id"] == "reset-cleanup"


@pytest.mark.parametrize(
    "stray",
    [
        verdict("ep-0123"),
        verdict("ep-0000", meta_goal="ep-0123"),
        verdict("ep-0123", meta_goal="ep-0000"),
        verdict("ep-0000", seed=9),
        _inp("episode_result", pa.array(['{"status": "success"}']), {}),
        _inp("episode_result", pa.array(["not json"]), {"goal_id": "ep-0000"}),
        _inp("episode_result", pa.array(['["ep-0000"]']), {"goal_id": "ep-0000"}),
    ],
    ids=["other-goal", "other-goal-in-metadata", "other-goal-in-body", "other-seed"]
    + ["no-goal", "not-json", "not-an-object"],
)
def test_a_verdict_that_is_not_for_the_outstanding_goal_is_ignored(monkeypatch, tmp_path, stray):
    """TC-7: a verdict naming another goal or seed, or none, is not this
    episode's outcome. Nothing is stored and the episode stays open."""
    node, stored = run([tick(), reset_done(), stray, tick()], monkeypatch, tmp_path)
    assert stored == []
    assert [m["request_id"] for m in sent(node, "reset")] == ["reset-0000-0"]


def test_the_real_verdict_still_lands_after_a_stray_one(monkeypatch, tmp_path):
    """TC-7: ignoring a stray verdict does not lose the episode's own."""
    events = [tick(), reset_done(), verdict("ep-0123"), verdict()]
    _, stored = run(events, monkeypatch, tmp_path)
    assert [r["goal_id"] for r in stored] == ["ep-0000"]


def test_a_repeated_or_late_verdict_does_not_end_the_next_episode(monkeypatch, tmp_path):
    """TC-7: a second verdict for episode 0, arriving while episode 1 runs,
    is not episode 1's outcome."""
    events = [tick(), reset_done(), verdict(), tick(), reset_done(1, 1), verdict(), tick()]
    node, stored = run(events, monkeypatch, tmp_path, seeds="0,1")
    assert [r["goal_id"] for r in stored] == ["ep-0000"]
    assert [m["goal_id"] for m in sent(node, "episode_goal")] == ["ep-0000", "ep-0001"]
    assert "reset-cleanup" not in [m["request_id"] for m in sent(node, "reset")]


def test_the_runner_owns_the_episode_and_seed_of_a_record(monkeypatch, tmp_path):
    """HAR-1: fields the verdict carries cannot overwrite the runner's numbering."""
    events = [tick(), reset_done(), verdict(episode=99, recovery=True, retries=5)]
    _, stored = run(events, monkeypatch, tmp_path)
    assert (stored[0]["episode"], stored[0]["seed"], stored[0]["retries"]) == (0, 0, 0)
    assert "recovery" not in stored[0]


@pytest.mark.parametrize("request_id", ["reset-0007-0", "reset-cleanup", None])
def test_a_reset_reply_for_another_request_starts_no_episode(monkeypatch, tmp_path, request_id):
    """TC-6: only the reply that echoes the outstanding request id counts."""
    reply = reset_done()
    reply["metadata"] = {"sim_time_ns": 7} | ({"request_id": request_id} if request_id else {})
    node, _ = run([tick(), reply, tick()], monkeypatch, tmp_path)
    assert sent(node, "episode_goal") == []


def test_a_refusal_of_another_request_does_not_end_the_run(monkeypatch, tmp_path):
    """TC-6, ADR-34: a refusal is acted on only for the outstanding request."""
    refusal = _inp(
        "reset_refused",
        pa.array(np.array([0], dtype=np.uint32)),
        {"request_id": "reset-0007-0", "error": "busy"},
    )
    node, stored = run([tick(), refusal, reset_done(), verdict()], monkeypatch, tmp_path)
    assert [r["goal_id"] for r in stored] == ["ep-0000"]
