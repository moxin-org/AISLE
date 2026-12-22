"""A request the runner refuses before launch does not consume the campaign
budget (HAR-5, ADR-21, CON-8)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from aisle.harness import rollout as ro

pytestmark = pytest.mark.unit


def campaign(root: Path, episodes: int = 10) -> Path:
    (root / "harness").mkdir()
    (root / "harness" / "budget.toml").write_text(
        f"[campaign]\ntokens=100\nepisodes={episodes}\nwall_h=10\n"
    )
    graph = root / "graph.yaml"
    graph.write_text("nodes: []\n")
    return graph


def request(root, graph, *, tier="T0", episodes=3, seeds=(1, 2, 3), verifier="oracle", **patches):
    """One trusted-baseline rollout request with the gates passing and no launch."""
    gates = {"ok": True, "env_hash": "h", "sim_backend": "metal", "sim_engine": "genesis"}
    gates["budget"] = {"wall_h_left": 10.0}
    spawn = AssertionError("unexpected launch")
    patches = {"run_gates": lambda *a, **k: gates, **patches}
    with patch.object(ro, "_spawn_dora", side_effect=spawn), patch.multiple(ro, **patches):
        return ro.rollout(
            root, graph, tier, episodes, list(seeds), "teleport", verifier, "run", "test", False
        )


def left(root) -> int:
    return ro.budget_remaining(root)["episodes_left"]


def test_an_unbudgeted_tier_and_verifier_is_refused_without_a_charge(tmp_path):
    """HAR-5: the refusal that needs no launch leaves the ledger untouched."""
    graph = campaign(tmp_path)
    response = request(tmp_path, graph, tier="S1", verifier="realistic")
    assert response["ok"] is False and "error" in response
    assert left(tmp_path) == 10 and ro.budget_ledger(tmp_path) == []


def test_a_graph_refused_at_instrumentation_is_not_charged(tmp_path):
    """HAR-5: a graph the runner cannot instrument never launched."""

    def refuse(*args, **kwargs):
        raise RuntimeError("perception rung mismatch")

    graph = campaign(tmp_path)
    response = request(tmp_path, graph, instrumented_graph=refuse)
    assert response["ok"] is False and response["refused"]["gate"] == "perception"
    assert left(tmp_path) == 10 and ro.budget_ledger(tmp_path) == []


@pytest.mark.parametrize(("episodes", "seeds"), [(0, (1,)), (-2, (1,)), (3, ())])
def test_a_request_for_no_episode_is_refused_before_anything_else(tmp_path, episodes, seeds):
    """HAR-5, CON-8: zero or negative episodes, or no seed, is a refusal, never
    an exception or a negative reservation."""
    graph = campaign(tmp_path)
    response = request(tmp_path, graph, episodes=episodes, seeds=seeds)
    assert response["ok"] is False and "episodes" in response["error"]
    assert left(tmp_path) == 10 and not (tmp_path / "runs").exists()


@pytest.mark.parametrize("episodes", [0, -3])
def test_the_ledger_refuses_a_reservation_that_is_not_positive(tmp_path, episodes):
    """ADR-21: a negative reservation would raise the ceiling."""
    campaign(tmp_path)
    refusal = ro.reserve_budget(tmp_path, "run", episodes)
    assert refusal["ok"] is False and refusal["gate"] == "budget"
    assert left(tmp_path) == 10


def test_a_launch_that_fails_stays_charged_until_settled(tmp_path):
    """ADR-21 round 3: once the runner reserves, a crashed launch is settled at
    what it produced; it never runs off the ledger."""
    graph = campaign(tmp_path)
    with pytest.raises(AssertionError, match="unexpected launch"):
        request(tmp_path, graph, instrumented_graph=lambda *a, **k: graph)
    kinds = [entry["kind"] for entry in ro.budget_ledger(tmp_path)]
    assert kinds == ["reserve", "settle"] and left(tmp_path) == 10


def test_recovery_rows_are_not_settled_as_episodes(tmp_path):
    """ADR-32, HAR-5: a T4 recovery verdict is an extra row of its episode."""
    rows = [
        {"episode": 0, "goal_id": "ep-0000"},
        {"episode": 0, "goal_id": "ep-0000r", "recovery": True},
        {"episode": 1, "goal_id": "ep-0001", "synthetic": True},
    ]
    path = tmp_path / "episodes.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + "\n")
    assert ro.settled_episode_count(path) == 2
    assert ro.settled_episode_count(tmp_path / "absent.jsonl") == 0


@pytest.mark.parametrize("spec", ["abc", "1..x", "", "1,,2", "3.."])
def test_a_seed_range_that_cannot_be_read_is_a_value_error(spec):
    """CON-8: malformed text is refused with a message that names the argument."""
    with pytest.raises(ValueError, match="seeds"):
        ro.parse_seed_range(spec)


def test_a_descending_range_is_empty_and_the_runner_refuses_it(tmp_path):
    """HAR-5: '2..1' names no seed; the runner used to divide by its length
    after reserving the budget."""
    graph = campaign(tmp_path)
    response = request(tmp_path, graph, seeds=ro.parse_seed_range("2..1"))
    assert response["ok"] is False and left(tmp_path) == 10


def test_seed_ranges_still_parse():
    """HAR-1: the three accepted forms."""
    assert ro.parse_seed_range("0..2") == [0, 1, 2]
    assert ro.parse_seed_range("3") == [3]
    assert ro.parse_seed_range("1,4,7") == [1, 4, 7]


@pytest.mark.parametrize("spec", ["2..1", "abc"])
def test_the_cli_reports_a_bad_seed_range_as_json(tmp_path, monkeypatch, capsys, spec):
    """CON-8: JSON on stdout and a nonzero exit, with no run started."""
    from aisle.harness import cli

    graph = campaign(tmp_path)
    argv = ["harness", "rollout", "--root", str(tmp_path), "--graph", str(graph)]
    monkeypatch.setattr(sys, "argv", [*argv, "--episodes", "2", "--seeds", spec])
    assert cli.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and "seeds" in report["error"]
    assert not (tmp_path / "runs").exists()


def test_a_budget_refusal_at_reservation_leaves_the_run_id_reusable(tmp_path):
    """HAR-5: the gate passed and the reservation was then refused (another
    run took the last episodes, or the ledger lock timed out). Nothing
    launched, so nothing of the run stays on disk."""
    graph = campaign(tmp_path)
    refusal = {"ok": False, "gate": "budget", "detail": "campaign ledger locked"}
    response = request(
        tmp_path,
        graph,
        instrumented_graph=lambda *a, **k: graph,
        reserve_budget=lambda *a, **k: refusal,
    )
    assert response == {"ok": False, "refused": refusal}
    assert not (tmp_path / "runs" / "run").exists()


@pytest.mark.parametrize(
    ("lines", "quiet_s", "due"),
    [(1, 31.0, True), (1, 29.0, False), (3, 31.0, False), (4, 500.0, False)],
)
def test_the_wall_clamp_never_fires_once_every_episode_is_recorded(lines, quiet_s, due):
    """ADR-23, HAR-5: a finished run waiting for its dataflow to exit is not a
    wedged episode; clamping it wrote an extra synthetic row that was also
    settled as an episode."""
    assert ro.wall_clamp_due(lines, 3, quiet_s, 30.0) is due
