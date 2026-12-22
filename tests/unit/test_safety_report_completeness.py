"""The safety report refuses records that do not cover the whole run (THR-8,
ADR-75 stage 4): a lost or repeated result, logs that end before an episode
does, receipts that name the wrong request and time that runs backwards.

Evidence kind: unit, over hand-built records."""

from __future__ import annotations

import json

import pytest
from test_safety_report import (
    _arrival,
    _decision,
    _folded,
    _launch,
    _not_forwarded,
    _problem,
    _receipt,
    _released,
    _report,
    _reset,
    _second_launch,
    _session,
)

from aisle.harness.safety_report import build_report, read_session

pytestmark = pytest.mark.unit

SECOND = 1_000_000_000


def _result(episode, t_end=1.0, **extra):
    return {
        "episode": episode,
        "seed": 3,
        "status": "success",
        "failure": None,
        "t_end": t_end,
        "goal_id": f"ep-{episode:04d}",
        **extra,
    }


def _episode(first, start, commands=3, step=SECOND // 2):
    """One episode as the bridge records it: a reset, then applied commands."""
    audit, receipts = [], [_reset(start)]
    for i in range(commands):
        n, t = first + i, start + (i + 1) * step
        audit += [_arrival(n, t), _decision(n, t=t), _decision(n, "receipt", t=t), _released(n, t)]
        receipts.append(_receipt(n, t))
    return audit, receipts


def _run(episodes=2, cleanup=True):
    """Episodes of 1.5 s each, 2 s apart, closed by the cleanup reset."""
    audit, receipts = [], []
    for k in range(episodes):
        more_audit, more_receipts = _episode(1 + 3 * k, 2 * k * SECOND)
        audit += more_audit
        receipts += more_receipts
    if cleanup:
        receipts.append(_reset(2 * episodes * SECOND))
    return audit, receipts


def test_a_complete_run_with_its_cleanup_reset_is_accepted(tmp_path):
    """THR-8: one reset per episode plus the reset that ends the run is a complete record."""
    audit, receipts = _run()
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert report["ok"] is True, report["problems"]
    assert report["completeness"] == {
        "episodes_file": "results.jsonl",
        "episodes": 2,
        "resets": 3,
        "episodes_with_commands": 2,
        "planned_episodes": None,
    }


def test_the_standard_rollout_filename_is_read(tmp_path):
    """THR-8: `harness rollout` writes episodes.jsonl; its directory needs no copying."""
    audit, receipts = _run()
    session = _session(tmp_path, audit, receipts, [_result(0), _result(1)])
    (session / "results.jsonl").rename(session / "episodes.jsonl")
    report = build_report(read_session(session), "development_check")
    assert report["ok"] is True, report["problems"]
    assert report["completeness"]["episodes_file"] == "episodes.jsonl"


def test_two_outcome_files_that_disagree_are_refused(tmp_path):
    """THR-8: a directory holding both names must hold the same rows in both."""
    audit, receipts = _run()
    session = _session(tmp_path, audit, receipts, [_result(0), _result(1)])
    (session / "episodes.jsonl").write_text((session / "results.jsonl").read_text())
    assert build_report(read_session(session), "development_check")["ok"] is True
    (session / "episodes.jsonl").write_text(json.dumps(_result(0)) + "\n")
    report = build_report(read_session(session), "development_check")
    assert _problem(report, "episodes.jsonl and results.jsonl differ")


def test_a_lost_result_is_refused(tmp_path):
    """THR-8: commands were applied in two episodes, so one result is a lost row."""
    audit, receipts = _run()
    report = _report(tmp_path, audit, receipts, [_result(0)])
    assert _problem(report, "2 episode(s) received commands, 1 result(s)")


def test_a_repeated_goal_is_refused(tmp_path):
    """THR-8: two results for one goal are one episode counted twice."""
    audit, receipts = _run()
    report = _report(tmp_path, audit, receipts, [_result(0), _result(0)])
    assert _problem(report, "goal ep-0000 has 2 results")


def test_more_results_than_resets_is_refused(tmp_path):
    """THR-8: every episode starts with a reset; a result without one has no record."""
    audit, receipts = _run(episodes=1, cleanup=False)
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert _problem(report, "2 result(s) but 1 reset(s)")


def test_a_recovery_goal_needs_no_reset_of_its_own(tmp_path):
    """THR-8: a T4 recovery verdict is an extra row of the same episode."""
    audit, receipts = _run(episodes=1)
    results = [_result(0), {**_result(0), "goal_id": "ep-0000-r", "recovery": True}]
    report = _report(tmp_path, audit, receipts, results)
    assert report["ok"] is True, report["problems"]


def test_logs_that_end_before_the_episode_does_are_refused(tmp_path):
    """THR-8: both logs cut at the same instant still agree with each other;
    the episode's own duration shows the suffix is missing."""
    audit, receipts = _run(cleanup=False)
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1, t_end=20.0)])
    assert _problem(report, "records end 18.5 s before episode 1 finished")


def test_a_result_without_a_duration_is_not_judged_on_coverage(tmp_path):
    """THR-8: a synthetic wall-clamp row carries no t_end; nothing is inferred from it."""
    audit, receipts = _run()
    results = [_result(0), {k: v for k, v in _result(1).items() if k != "t_end"}]
    assert _report(tmp_path, audit, receipts, results)["ok"] is True


def test_a_receipt_that_names_another_arrival_is_refused(tmp_path):
    """THR-8: a receipt's arrival number must be the one the gateway decided on."""
    audit, receipts = _run()
    first, second = (r for r in receipts if r["decision"] == "receipt" and r["arrival"] in (1, 2))
    first["arrival"], second["arrival"] = second["arrival"], first["arrival"]
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert _problem(report, "2 receipt(s) name an arrival the gateway decided under another id")


def test_a_folded_receipt_is_joined_request_by_request(tmp_path):
    """THR-8: two requests carried by one receipt each keep their own arrival."""
    audit, receipts = _run(episodes=1)
    folded_audit, folded = _folded(4, 5)
    late = 2 * SECOND - 1
    folded_audit = [{**row, "monotonic_ns": late} for row in folded_audit]
    receipts.insert(-1, {**folded, "monotonic_ns": late})
    report = _report(tmp_path, audit + folded_audit, receipts, [_result(0)])
    assert report["ok"] is True, report["problems"]


@pytest.mark.parametrize("name", ["actuation-audit.jsonl", "actuation-receipts.jsonl"])
def test_time_that_runs_backwards_is_refused(tmp_path, name):
    """THR-8: within one launch each record's time stamps never decrease."""
    audit, receipts = _run()
    (audit if name.endswith("audit.jsonl") else receipts)[-1]["monotonic_ns"] = 0
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert _problem(report, f"{name} time stamps of launch one run backwards")


def test_a_relaunch_restarts_time_and_is_still_complete(tmp_path):
    """THR-8: a relaunched bridge restarts its clock; each launch is judged on its own."""
    audit, receipts = _run(episodes=1, cleanup=False)
    again_audit, again_receipts = _run(episodes=1)
    audit += _second_launch([_launch(), *again_audit, _arrival(4, 3 * SECOND)])
    receipts += _second_launch(
        [_launch(), *again_receipts, _not_forwarded(4, "bridge_shutdown", 3 * SECOND)]
    )
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert report["ok"] is True, report["problems"]
    assert report["completeness"]["resets"] == 3


@pytest.mark.parametrize("damaged", ["Infinity", "NaN", "1e999", "-5", "1" + "0" * 400])
def test_a_damaged_duration_fails_the_report_without_raising(tmp_path, damaged):
    """THR-8: a results file is read as it is; a duration that is not a time
    is a damaged record, never an exception."""
    audit, receipts = _run()
    session = _session(tmp_path, audit, receipts, [_result(0), _result(1)])
    text = (session / "results.jsonl").read_text().replace('"t_end": 1.0', f'"t_end": {damaged}', 1)
    (session / "results.jsonl").write_text(text)
    report = build_report(read_session(session), "development_check")
    assert _problem(report, "episode 0 reports a duration that is not a time")


@pytest.mark.parametrize("stamp", [None, 1.5, "soon"])
def test_a_row_without_an_integer_time_stamp_is_named_as_such(tmp_path, stamp):
    """THR-8: a damaged time stamp is reported as damage, not as time running backwards."""
    audit, receipts = _run()
    receipts[2]["monotonic_ns"] = stamp
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert _problem(report, "actuation-receipts.jsonl launch one has a row without an integer")
    assert not _problem(report, "run backwards")


def test_an_episode_without_commands_is_not_matched_to_a_duration(tmp_path):
    """THR-8: an episode that received no command has no span of its own, so
    durations are not compared against the wrong episode."""
    audit, receipts = _run(episodes=1, cleanup=False)
    receipts += [_reset(2 * SECOND), _reset(3 * SECOND)]
    results = [_result(0), _result(1, t_end=600.0, status="fail", failure="timeout")]
    report = _report(tmp_path, audit, receipts, results)
    assert report["ok"] is True, report["problems"]
    assert report["completeness"]["episodes_with_commands"] == 1


def _planned(tmp_path, manifest, results, episodes=2):
    """A run directory that also holds the runner's manifest.json."""
    audit, receipts = _run(episodes)
    session = _session(tmp_path, audit, receipts, results)
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    (session / "manifest.json").write_text(text)
    return build_report(read_session(session), "development_check")


def test_a_run_that_matches_its_manifest_is_accepted(tmp_path):
    """THR-8, HAR-2: the runner's manifest names the seed of every planned
    episode; a record that covers the plan is complete."""
    report = _planned(tmp_path, {"run_id": "r", "seeds": [3, 3]}, [_result(0), _result(1)])
    assert report["ok"] is True, report["problems"]
    assert report["completeness"]["planned_episodes"] == 2


def test_episodes_missing_from_every_record_are_refused(tmp_path):
    """THR-8: the last planned episode absent from the audit, the receipts and
    the outcomes alike leaves three files that agree with each other. Only the
    plan shows the gap."""
    report = _planned(tmp_path, {"seeds": [3, 3, 3]}, [_result(0), _result(1)])
    assert _problem(report, "manifest.json plans 3 episode(s), the outcomes hold 2")


def test_a_recovery_row_is_not_a_planned_episode(tmp_path):
    """ADR-32: a T4 recovery verdict is an extra row of its episode."""
    recovery = _result(0, recovery=True, goal_id="ep-0000r")
    report = _planned(tmp_path, {"seeds": [3, 3]}, [_result(0), recovery, _result(1)])
    assert not _problem(report, "manifest.json")


@pytest.mark.parametrize("row", [_result(1, seed=4), _result(5), {**_result(1), "episode": "1"}])
def test_an_outcome_the_plan_does_not_name_is_refused(tmp_path, row):
    """THR-8, CON-5: each outcome is the episode and seed the manifest planned."""
    report = _planned(tmp_path, {"seeds": [3, 3]}, [_result(0), row])
    assert _problem(report, "is not an episode and seed that manifest.json plans")


@pytest.mark.parametrize("manifest", ["{not json", "[]", {"run_id": "r"}, {"seeds": [3, "x"]}])
def test_a_manifest_that_names_no_plan_is_refused(tmp_path, manifest):
    """THR-8, CON-8: a damaged manifest fails the report and never raises."""
    report = _planned(tmp_path, manifest, [_result(0), _result(1)])
    assert _problem(report, "manifest.json")
    assert report["completeness"]["planned_episodes"] is None


def test_without_a_manifest_the_limit_is_stated(tmp_path):
    """THR-13: a directory with no manifest is judged from its records alone,
    and the report says what that cannot show."""
    audit, receipts = _run()
    report = _report(tmp_path, audit, receipts, [_result(0), _result(1)])
    assert report["ok"] is True and report["completeness"]["planned_episodes"] is None
    assert any("no manifest.json" in limit for limit in report["limits"])
