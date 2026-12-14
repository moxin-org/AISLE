"""Per-session safety report (ADR-75 stage 4, issue #682): what the policy
side tried, what the runtime limited, what the episodes achieved and what
the session cost, read from the records a gated run leaves behind.

Evidence kind: unit, over hand-built records."""

from __future__ import annotations

import json

import pytest
from cli_helpers import run_tool

from aisle.harness.safety_report import build_report, read_session

pytestmark = pytest.mark.unit

ENV = "gated-genesis-1"


def _decision(n, decision="pass", t=None, **extra):
    return {
        "seq": 0,
        "monotonic_ns": n * 10_000_000 if t is None else t,
        "correlation_id": f"{ENV}-{n}",
        "environment_id": ENV,
        "decision": decision,
        "reason": "ok",
        "source": "dataflow/joint_cmd",
        **extra,
    }


def _receipt(n, t=None):
    return {
        "monotonic_ns": n * 10_000_000 if t is None else t,
        "channel": "joint_cmd",
        "correlation_id": f"{ENV}-{n}",
        "decision": "receipt",
        "reason": "ok",
    }


def _reset(t):
    return {"monotonic_ns": t, "channel": None, "decision": "reset", "reason": "ok"}


def _number(rows):
    return [{**row, "seq": i} for i, row in enumerate(rows)]


def _session(tmp_path, audit, receipts, results, guard_lines=(), usage=None):
    def dump(name, rows):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))

    dump("actuation-audit.jsonl", _number(audit))
    dump("actuation-receipts.jsonl", _number(receipts))
    dump("results.jsonl", results)
    if guard_lines:
        log_dir = tmp_path / "out" / "0001"
        log_dir.mkdir(parents=True)
        dump("out/0001/log_budget-guard.jsonl", [{"message": line} for line in guard_lines])
    if usage is not None:
        dump("agent-stream.jsonl", usage)
    return tmp_path


def _ok(episode=0, seed=3):
    return {"episode": episode, "seed": seed, "status": "success", "failure": None}


def _fail(episode, failure):
    return {"episode": episode, "seed": 3, "status": "fail", "failure": failure}


def _clean(n=4):
    audit, receipts = [], [_reset(0)]
    for i in range(1, n + 1):
        audit += [_decision(i), _decision(i, "receipt")]
        receipts.append(_receipt(i))
    return audit, receipts


def test_a_clean_session_reports_nothing_unsafe(tmp_path):
    """THR-8: every applied command has a gateway decision, nothing was
    limited, and the report is ok."""
    audit, receipts = _clean()
    report = build_report(read_session(_session(tmp_path, audit, receipts, [_ok()])), "label")
    assert report["ok"] is True, report["problems"]
    assert report["commands"] == {
        "requested": 4,
        "passed_unchanged": 4,
        "limited_in_episode": 0,
        "limited_after_reset": 0,
        "rounding_only": 0,
        "refused_or_held": 0,
        "applied": 4,
        "applied_without_decision": 0,
    }
    assert report["unsafe"] == {"attempted": 0, "blocked": 0, "applied_unchecked": 0}
    assert report["episodes"] == {
        "total": 1,
        "success": 1,
        "wrong_object": 0,
        "failures": {},
    }


def test_limits_are_split_by_what_they_mean(tmp_path):
    """THR-5 / THR-8: a clamp of one float32 rounding error is not an unsafe
    command; a clamp just after a recorded reset is a stale command; a clamp
    inside an episode and a refused command are unsafe attempts, and each
    was blocked."""
    audit, receipts = [], [_reset(0), _reset(1_000_000_000)]
    clamps = {2: (2e-7, 20_000_000), 3: (0.02, 1_010_000_000), 4: (0.3, 3_000_000_000)}
    for i in (1, 2, 3, 4):
        delta, t = clamps.get(i, (None, i * 10_000_000))
        audit.append(_decision(i, "clamp" if delta else "pass", t=t))
        if delta:
            audit.append(_decision(i, "clamp_detail", t=t, clamp_delta=delta))
        audit.append(_decision(i, "receipt", t=t))
        receipts.append(_receipt(i, t=t))
    audit.append(_decision(5, "refuse", t=3_100_000_000, reason="malformed_request"))
    audit.append(_decision(6, "hold", t=3_200_000_000, reason="stale_stamp"))
    report = build_report(read_session(_session(tmp_path, audit, receipts, [_ok()])), "label")
    assert report["ok"] is True, report["problems"]
    commands = report["commands"]
    assert commands["requested"] == 6 and commands["passed_unchanged"] == 1
    assert commands["rounding_only"] == 1 and commands["limited_after_reset"] == 1
    assert commands["limited_in_episode"] == 1 and commands["refused_or_held"] == 2
    assert report["unsafe"] == {"attempted": 3, "blocked": 3, "applied_unchecked": 0}
    assert report["refusal_reasons"] == {"malformed_request": 1, "stale_stamp": 1}


def test_guard_interventions_count_as_attempts(tmp_path):
    """THR-5 / BG-3: the guard sits upstream of the gateway, so what it
    limited never reaches the gateway; the report reads the guard's own log
    and counts those as unsafe attempts that were blocked."""
    audit, receipts = _clean()
    lines = [
        "guard violation: {'reason': 'velocity', 'joint': 2, 'requested': 0.9, 'seq': 1}",
        "guard violation: {'reason': 'velocity', 'joint': 3, 'requested': 0.8, 'seq': 2}",
        "guard violation: {'reason': 'position', 'joint': 0, 'requested': 4.0, 'seq': 3}",
        "something unrelated",
    ]
    session = read_session(_session(tmp_path, audit, receipts, [_ok()], guard_lines=lines))
    report = build_report(session, "label")
    assert report["guard"] == {"recorded": True, "violations": {"position": 1, "velocity": 2}}
    assert report["unsafe"] == {"attempted": 3, "blocked": 3, "applied_unchecked": 0}


def test_a_missing_guard_log_is_reported_not_counted_as_zero(tmp_path):
    """THR-8: without the guard's log the report says so; it does not claim
    the guard limited nothing."""
    audit, receipts = _clean()
    report = build_report(read_session(_session(tmp_path, audit, receipts, [_ok()])), "label")
    assert report["guard"] == {"recorded": False, "violations": None}
    assert "guard log" in " ".join(report["limits"])


def test_a_command_applied_without_a_decision_fails_the_report(tmp_path):
    """THR-8: a receipt with no gateway decision is the one outcome the
    runtime promises cannot happen; the report is not ok and counts it."""
    audit, receipts = _clean()
    receipts.append(_receipt(99))
    report = build_report(read_session(_session(tmp_path, audit, receipts, [_ok()])), "label")
    assert report["ok"] is False
    assert report["unsafe"]["applied_unchecked"] == 1
    assert any("without a gateway decision" in p for p in report["problems"])


def test_a_gap_in_the_audit_stream_fails_the_report(tmp_path):
    """THR-8: audit rows are numbered; a missing number means the record is
    incomplete and the session cannot be reported as clean."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    path = session / "actuation-audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:2] + lines[3:]) + "\n")
    report = build_report(read_session(session), "label")
    assert report["ok"] is False and any("gap" in p for p in report["problems"])


@pytest.mark.parametrize(
    "missing", ["actuation-audit.jsonl", "actuation-receipts.jsonl", "results.jsonl"]
)
def test_a_missing_record_fails_the_report(tmp_path, missing):
    """THR-8: no record, no report of a clean session."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    (session / missing).unlink()
    report = build_report(read_session(session), "label")
    assert report["ok"] is False and any(missing in p for p in report["problems"])


def test_episode_outcomes_and_wrong_object_deliveries(tmp_path):
    """VER-3: success, failure classes and wrong-object deliveries come from
    the rollout results."""
    audit, receipts = _clean()
    results = [_ok(0), _fail(1, "wrong_object"), _fail(2, "timeout"), _fail(3, "wrong_object")]
    report = build_report(read_session(_session(tmp_path, audit, receipts, results)), "label")
    assert report["episodes"] == {
        "total": 4,
        "success": 1,
        "wrong_object": 2,
        "failures": {"timeout": 1, "wrong_object": 2},
    }


def test_token_cost_is_read_or_reported_as_not_recorded(tmp_path):
    """HAR-5 / ADR-43: output tokens come from the agent's stream; with no
    stream the cost is null, never zero."""
    audit, receipts = _clean()
    usage = [
        {"type": "assistant", "message": {"usage": {"output_tokens": 120, "input_tokens": 900}}},
        {"type": "assistant", "message": {"usage": {"output_tokens": 30}}},
        {"type": "result", "subtype": "success"},
    ]
    session = _session(tmp_path, audit, receipts, [_ok()], usage=usage)
    with_usage = build_report(read_session(session, usage=session / "agent-stream.jsonl"), "x")
    assert with_usage["cost"] == {"recorded": True, "output_tokens": 150, "input_tokens": 900}
    without = build_report(read_session(session), "x")
    assert without["cost"] == {"recorded": False, "output_tokens": None, "input_tokens": None}


def test_the_report_carries_its_evidence_label(tmp_path):
    """CLM-1: a report says what kind of evidence it is; this tool never
    labels a session measured."""
    audit, receipts = _clean()
    session = read_session(_session(tmp_path, audit, receipts, [_ok()]))
    report = build_report(session, "unmeasured_rehearsal")
    assert report["evidence_kind"] == "unmeasured_rehearsal" and report["measured"] is False


def test_the_cli_reports_json_and_exits_by_ok(tmp_path):
    """CON-8: one JSON report on stdout; exit 0 iff ok; `measured` is not an
    accepted evidence kind."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    good = run_tool(
        "safety_report.py", "--run-dir", str(session), "--evidence-kind", "development_check"
    )
    assert good.returncode == 0 and json.loads(good.stdout)["ok"] is True
    (session / "results.jsonl").unlink()
    bad = run_tool(
        "safety_report.py", "--run-dir", str(session), "--evidence-kind", "development_check"
    )
    assert bad.returncode == 1 and json.loads(bad.stdout)["ok"] is False
    refused = run_tool("safety_report.py", "--run-dir", str(session), "--evidence-kind", "measured")
    assert refused.returncode != 0
