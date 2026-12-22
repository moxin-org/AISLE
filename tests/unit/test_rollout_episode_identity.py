"""The runner reconciles the stored records with its plan (HAR-1, TC-7): a
row count alone does not complete a run."""

import pytest

from aisle.harness.rollout import episode_identity

pytestmark = pytest.mark.unit

SEEDS = [7, 8, 9]


def record(episode, **extra):
    return {
        "episode": episode,
        "seed": SEEDS[episode],
        "goal_id": f"ep-{episode:04d}",
        "status": "success",
        **extra,
    }


def test_one_record_per_planned_goal_reconciles():
    """HAR-1: the planned goals, each once, with the runner's episode and seed."""
    report = episode_identity([record(0), record(1), record(2)], SEEDS)
    assert report == dict(ok=True, missing_goal_ids=[], invalid_record_indices=[])


def test_a_synthetic_wall_clamp_record_stands_for_its_goal():
    """ADR-23: the runner's own clamp row carries the goal it replaces."""
    rows = [record(0), record(1, status="fail", failure="wall_clamp", synthetic=True), record(2)]
    assert episode_identity(rows, SEEDS)["ok"] is True


def test_a_recovery_row_is_left_to_the_chain_check():
    """ADR-32: a T4 recovery verdict is an extra row of its episode."""
    rows = [record(0), {**record(0), "goal_id": "ep-0000r", "recovery": True}, record(1), record(2)]
    assert episode_identity(rows, SEEDS)["ok"] is True


@pytest.mark.parametrize(
    ("rows", "missing", "invalid"),
    [
        ([record(0), record(0), record(2)], ["ep-0001"], [1]),
        ([record(0), record(1), {**record(2), "goal_id": "ep-0123"}], ["ep-0002"], [2]),
        ([record(0), {**record(1), "seed": 99}, record(2)], ["ep-0001"], [1]),
        ([record(0), {**record(1), "episode": 2}, record(2)], ["ep-0001"], [1]),
        ([record(0), "ep-0001", record(2)], ["ep-0001"], [1]),
        ([record(0), record(1)], ["ep-0002"], []),
        ([record(0), record(1), record(2), record(2)], [], [3]),
    ],
    ids=["repeated", "unplanned", "wrong-seed", "wrong-episode", "not-a-record", "short", "extra"],
)
def test_records_that_do_not_match_the_plan_are_named(rows, missing, invalid):
    """HAR-1: enough rows is not completion; each mismatch is listed by goal or row."""
    report = episode_identity(rows, SEEDS)
    assert report == dict(ok=False, missing_goal_ids=missing, invalid_record_indices=invalid)
