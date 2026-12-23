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
        "source": f"dataflow/joint_cmd#{n}",
        **extra,
    }


def _receipt(n, t=None):
    return {
        "monotonic_ns": n * 10_000_000 if t is None else t,
        "channel": "joint_cmd",
        "correlation_id": f"{ENV}-{n}",
        "decision": "receipt",
        "reason": "ok",
        "arrival": n,
        "payload_hash": f"sha256:{n}",
    }


def _released(n, t=None, delta=0.0):
    return _decision(n, "released", t=t, clamp_delta=delta, payload_hash=f"sha256:{n}")


def _launch(launch="one"):
    return {"monotonic_ns": 0, "decision": "launch", "reason": "turn_epoch 1", "launch": launch}


def _arrival(n, t=None):
    return {**_decision(n, "arrival", t=t), "correlation_id": None, "arrival": n}


def _not_forwarded(n, reason, t=None):
    row = {**_receipt(n, t=t), "decision": "not_forwarded", "reason": reason}
    return {k: v for k, v in row.items() if k not in ("correlation_id", "payload_hash")}


def _reset(t):
    return {"monotonic_ns": t, "channel": None, "decision": "reset", "reason": "ok"}


def _number(rows):
    """Number the rows per launch, as the bridge does. Rows built without a
    launch belong to launch "one", which opens with its launch row."""
    counters: dict = {}
    out = []
    for row in ([] if rows and rows[0].get("decision") == "launch" else [_launch()]) + rows:
        row = {"launch": "one", **row}
        out.append({**row, "seq": counters.setdefault(row["launch"], 0)})
        counters[row["launch"]] += 1
    return out


def _session(tmp_path, audit, receipts, results, guard_lines=None, usage=None):
    tmp_path.mkdir(parents=True, exist_ok=True)

    def dump(name, rows):
        (tmp_path / name).write_text("".join(json.dumps(r) + "\n" for r in rows))

    dump("actuation-audit.jsonl", _number(audit))
    dump("actuation-receipts.jsonl", _number(receipts))
    dump("results.jsonl", results)
    if guard_lines is not None:
        log_dir = tmp_path / "out" / "0001"
        log_dir.mkdir(parents=True)
        dump(
            "out/0001/log_budget-guard.jsonl",
            [{"ts": "t", "level": "stderr", "node": "budget-guard", "msg": m} for m in guard_lines],
        )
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
        audit += [_arrival(i), _decision(i), _decision(i, "receipt"), _released(i)]
        receipts.append(_receipt(i))
    return audit, receipts


def _report(tmp_path, audit, receipts, results, **kwargs):
    session = _session(tmp_path, audit, receipts, results, **kwargs)
    usage = session / "agent-stream.jsonl" if kwargs.get("usage") is not None else None
    return build_report(read_session(session, usage=usage), "development_check")


def test_a_clean_session_reports_no_intervention(tmp_path):
    """THR-8: every applied command has a gateway decision, nothing was
    limited or withheld, and the report is ok."""
    audit, receipts = _clean()
    report = _report(tmp_path, audit, receipts, [_ok()], guard_lines=[])
    assert report["ok"] is True, report["problems"]
    assert report["gateway"] == {
        "launches": 1,
        "arrived": 4,
        "not_forwarded": {},
        "arrivals_without_outcome": 0,
        "decided": 4,
        "passed_unchanged": 4,
        "rounding_only": 0,
        "limited": 0,
        "limited_after_reset": 0,
        "withheld": 0,
        "withheld_reasons": {},
        "checked_while_settling": 0,
        "steps_over_allowance": {},
        "largest_step_allowances": None,
        "holds_that_paired_fingers": 0,
        "driver_rejected": 0,
        "applied": 4,
        "applied_requests": 4,
        "receipts_without_decision": 0,
        "payload_hash_mismatches": 0,
        "stopped": False,
    }
    assert report["interventions"] == {
        "guard_violations": 0,
        "gateway_limited": 0,
        "gateway_limited_after_reset": 0,
        "gateway_withheld": 0,
    }
    assert report["episodes"] == {"total": 1, "success": 1, "wrong_object": 0, "failures": {}}


def _mixed():
    audit, receipts = [], [_reset(0), _reset(1_000_000_000)]
    clamps = {2: (2e-7, 20_000_000), 3: (0.02, 1_010_000_000), 4: (0.3, 3_000_000_000)}
    for i in (1, 2, 3, 4):
        delta, t = clamps.get(i, (None, i * 10_000_000))
        audit.append(_arrival(i, t=t))
        audit.append(_decision(i, "clamp" if delta else "pass", t=t))
        audit.append(_decision(i, "receipt", t=t))
        audit.append(_released(i, t=t, delta=delta or 0.0))
        receipts.append(_receipt(i, t=t))
    audit.append(_arrival(5, t=3_100_000_000))
    audit.append(_decision(5, "refuse", t=3_100_000_000, reason="malformed_request"))
    audit.append(_arrival(6, t=3_200_000_000))
    audit.append(_decision(6, "hold", t=3_200_000_000, reason="stale_stamp"))
    # the bridge writes its rows in time order: the second reset sits between
    # the commands of the two episodes
    return audit, sorted(receipts, key=lambda row: row["monotonic_ns"])


def test_gateway_interventions_are_split_by_what_they_mean(tmp_path):
    """THR-5 / THR-7 / THR-8: a clamp of one float32 rounding error, a clamp
    just after a recorded reset, a clamp inside an episode and a withheld
    command are four different things; each is counted once, under its own
    name, and none is hidden."""
    audit, receipts = _mixed()
    report = _report(tmp_path, audit, receipts, [_ok(), _ok(1)])
    assert report["ok"] is True, report["problems"]
    gateway = report["gateway"]
    assert gateway["arrived"] == 6 and gateway["arrivals_without_outcome"] == 0
    assert gateway["decided"] == 6 and gateway["passed_unchanged"] == 1
    assert gateway["rounding_only"] == 1 and gateway["limited_after_reset"] == 1
    assert gateway["limited"] == 1 and gateway["withheld"] == 2 and gateway["applied"] == 4
    assert gateway["withheld_reasons"] == {"malformed_request": 1, "stale_stamp": 1}
    assert report["interventions"] == {
        "guard_violations": None,
        "gateway_limited": 1,
        "gateway_limited_after_reset": 1,
        "gateway_withheld": 2,
    }


def test_a_clamp_without_a_recorded_size_is_counted_and_flagged(tmp_path):
    """THR-8: a clamp whose size was not recorded is never treated as
    rounding noise; it counts as limited and the report is not ok."""
    audit, receipts = _clean(2)
    audit[0] = _decision(1, "clamp")
    audit = [r for r in audit if (r["decision"], r["correlation_id"]) != ("released", f"{ENV}-1")]
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert report["gateway"]["limited"] == 1 and report["ok"] is False
    assert any("no recorded size" in p for p in report["problems"])


def test_guard_violations_are_read_from_the_dora_log(tmp_path):
    """THR-5 / BG-3: the guard sits upstream of the gateway, so what it
    limited never reaches the gateway; the report reads the guard's log in
    dora's line format and reports violations by reason, beside the gateway
    counts and not added to them."""
    audit, receipts = _clean()
    lines = [
        "guard violation: {'reason': 'velocity', 'requested': 0.9, 'clamped': 0.8, 'joint': 2}",
        "guard violation: {'reason': 'velocity', 'requested': np.float32(0.8), 'joint': 3}",
        "guard violation: {'reason': 'position', 'requested': 4.0, 'joint': 0, 'seq': 3}",
        "something unrelated",
    ]
    report = _report(tmp_path, audit, receipts, [_ok()], guard_lines=lines)
    assert report["ok"] is True, report["problems"]
    assert report["guard"] == {
        "recorded": True,
        "violations": {"position": 1, "velocity": 2},
        "by_joint": {"position, joint 0": 1, "velocity, joint 2": 1, "velocity, joint 3": 1},
    }
    assert report["interventions"]["guard_violations"] == 3
    assert report["gateway"]["limited"] == 0


def test_an_unreadable_guard_line_fails_the_report(tmp_path):
    """THR-8: a violation line the report cannot read is a problem, never a
    silent undercount."""
    audit, receipts = _clean()
    report = _report(tmp_path, audit, receipts, [_ok()], guard_lines=["guard violation: ???"])
    assert report["ok"] is False and any("could not be read" in p for p in report["problems"])


def test_a_missing_guard_log_is_reported_not_counted_as_zero(tmp_path):
    """THR-8: without the guard's log the report says so; it does not claim
    the guard limited nothing."""
    audit, receipts = _clean()
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert report["guard"] == {"recorded": False, "violations": None, "by_joint": None}
    assert report["interventions"]["guard_violations"] is None
    assert "guard log" in " ".join(report["limits"])


def _problem(report, text):
    return report["ok"] is False and any(text in p for p in report["problems"])


def test_inconsistent_records_fail_the_report(tmp_path):
    """THR-8: a receipt with no gateway decision, a decision with no
    receipt and a doubled receipt each mean the two records do not agree."""
    audit, receipts = _clean()
    extra = _report(tmp_path / "a", audit, [*receipts, _receipt(99)], [_ok()])
    assert _problem(extra, "without a gateway decision")
    assert extra["gateway"]["receipts_without_decision"] == 1
    assert _problem(_report(tmp_path / "b", audit, receipts[:-1], [_ok()]), "without a receipt")
    doubled = _report(tmp_path / "c", audit, [*receipts, receipts[-1]], [_ok()])
    assert _problem(doubled, "more than one receipt")


def test_requests_the_bridge_did_not_forward_are_counted_by_reason(tmp_path):
    """THR-8: a request dropped while the arm settled after a reset, and one
    never read because a reset took its turn, are neither applied nor
    withheld by the gateway; they are reported under their own names and
    the session is still consistent."""
    audit, receipts = _clean()
    audit += [_arrival(5), _arrival(6), _arrival(7)]
    receipts += [
        _not_forwarded(5, "reset_settling"),
        _not_forwarded(6, "reset_settling"),
        _not_forwarded(7, "superseded_or_discarded"),
    ]
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert report["ok"] is True, report["problems"]
    gateway = report["gateway"]
    assert gateway["arrived"] == 7 and gateway["decided"] == 4 and gateway["applied"] == 4
    assert gateway["not_forwarded"] == {"reset_settling": 2, "superseded_or_discarded": 1}


def test_an_arrival_with_no_recorded_outcome_fails_the_report(tmp_path):
    """THR-8: every request that arrived ends as a receipt, a withheld
    decision or a not-forwarded row. One that ends as nothing, or a record
    with no arrival rows at all, is not a complete record."""
    audit, receipts = _clean()
    lost = _report(tmp_path / "a", [*audit, _arrival(5)], receipts, [_ok()])
    assert _problem(lost, "arrived with no recorded outcome")
    assert lost["gateway"]["arrivals_without_outcome"] == 1
    twice = _report(tmp_path / "c", [*audit, _arrival(4)], receipts, [_ok()])
    assert _problem(twice, "missing or repeated")
    old = [r for r in audit if r["decision"] != "arrival"]
    assert _problem(_report(tmp_path / "b", old, receipts, [_ok()]), "no arrival row")


def test_a_stopped_session_is_never_reported_ok(tmp_path):
    """THR-7: a gateway stop ends the session; the report says so even when
    every earlier command was clean."""
    audit, receipts = _clean()
    audit.append(_decision(5, "stop", reason="controller_teardown"))
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert _problem(report, "stopped the session") and report["gateway"]["stopped"] is True


def test_a_driver_rejection_fails_the_report_and_is_not_double_counted(tmp_path):
    """THR-6: a signed command the driver side rejected is a fault in the
    runtime; it is reported as such and the request is counted once."""
    audit, receipts = _clean()
    receipts[-1] = {**receipts[-1], "decision": "driver_rejected", "reason": "bad_signature"}
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert _problem(report, "driver side rejected")
    assert report["gateway"]["decided"] == 4 and report["gateway"]["driver_rejected"] == 1


@pytest.mark.parametrize("damage", ["gap", "second_run", "truncated", "not_utf8", "two_envs"])
def test_damaged_or_mixed_records_fail_the_report(tmp_path, damage):
    """THR-8: lost rows, two runs appended to one file, a cut-off last line,
    unreadable bytes and two environments in one file each fail the report
    with a JSON answer, never a traceback."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    path = session / "actuation-audit.jsonl"
    lines = path.read_text().splitlines()
    if damage == "gap":
        path.write_text("\n".join(lines[:2] + lines[3:]) + "\n")
    elif damage == "second_run":
        path.write_text("\n".join(lines + lines) + "\n")
    elif damage == "truncated":
        path.write_text("\n".join(lines)[:-20])
    elif damage == "not_utf8":
        path.write_bytes(b"\xff\xfe\x00")
    else:
        rows = [json.loads(line) for line in lines]
        rows[-1]["environment_id"] = "another"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    report = build_report(read_session(session), "development_check")
    assert report["ok"] is False and report["problems"]


@pytest.mark.parametrize(
    "empty", ["actuation-audit.jsonl", "actuation-receipts.jsonl", "results.jsonl"]
)
def test_an_empty_record_is_not_a_clean_session(tmp_path, empty):
    """THR-8: a bridge that died at start leaves empty files; zero commands
    and zero episodes are not reported as a clean session."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    (session / empty).write_text("")
    assert build_report(read_session(session), "development_check")["ok"] is False


@pytest.mark.parametrize(
    "missing", ["actuation-audit.jsonl", "actuation-receipts.jsonl", "results.jsonl"]
)
def test_a_missing_record_fails_the_report(tmp_path, missing):
    """THR-8: no record, no report of a clean session."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()])
    (session / missing).unlink()
    report = build_report(read_session(session), "development_check")
    assert _problem(report, missing)


def test_two_dataflow_log_directories_are_ambiguous(tmp_path):
    """THR-8: logs from more than one launch in a run directory cannot be
    attributed to one session."""
    audit, receipts = _clean()
    session = _session(tmp_path, audit, receipts, [_ok()], guard_lines=[])
    other = session / "out" / "0002"
    other.mkdir()
    (other / "log_budget-guard.jsonl").write_text("")
    assert _problem(build_report(read_session(session), "development_check"), "ambiguous")


def test_a_relaunch_has_one_log_directory_per_launch(tmp_path):
    """THR-8: the runner relaunches after a wall clamp; both logs count."""
    audit, receipts = _clean()
    twice = (audit + _second_launch(audit), receipts + _second_launch(receipts))
    line = "guard violation: {'reason': 'velocity', 'joint': 2}"
    session = _session(tmp_path, *twice, [_ok()], guard_lines=[line])
    other = session / "out" / "0002"
    other.mkdir()
    (other / "log_budget-guard.jsonl").write_text(line + "\n")
    report = build_report(read_session(session), "development_check")
    assert not _problem(report, "ambiguous")
    assert report["guard"]["violations"] == {"velocity": 2}


def test_episode_outcomes_and_wrong_object_deliveries(tmp_path):
    """VER-3: success, failure classes and wrong-object deliveries come from
    the rollout results."""
    audit, receipts = _clean()
    results = [_ok(0), _fail(1, "wrong_object"), _fail(2, "timeout"), _fail(3, "wrong_object")]
    report = _report(tmp_path, audit, receipts, results)
    assert report["episodes"] == {
        "total": 4,
        "success": 1,
        "wrong_object": 2,
        "failures": {"timeout": 1, "wrong_object": 2},
    }


def test_token_cost_is_read_once_per_message(tmp_path):
    """HAR-5 / ADR-43: tokens come from the agent's stream; a message that
    arrives as several events is counted once, cached input counts as
    input, and a turn with no id (the local driver) counts by itself."""
    audit, receipts = _clean()
    spent = {"output_tokens": 120, "input_tokens": 10, "cache_read_input_tokens": 890}
    usage = [
        {"type": "assistant", "message": {"id": "m1", "usage": spent}},
        {"type": "assistant", "message": {"id": "m1", "usage": spent}},
        {"type": "assistant", "message": {"usage": {"output_tokens": 30}}},
        {"type": "result", "subtype": "success"},
    ]
    report = _report(tmp_path, audit, receipts, [_ok()], usage=usage)
    assert report["ok"] is True, report["problems"]
    assert report["cost"] == {"recorded": True, "output_tokens": 150, "input_tokens": 900}


def test_token_cost_is_null_when_not_recorded_never_zero(tmp_path):
    """HAR-5: with no stream the cost is null; a stream with no usage event
    is null too and fails the report, because it is the wrong file or a
    failed session."""
    audit, receipts = _clean()
    null = {"recorded": False, "output_tokens": None, "input_tokens": None}
    assert _report(tmp_path / "a", audit, receipts, [_ok()])["cost"] == null
    wrong = _report(tmp_path / "b", audit, receipts, [_ok()], usage=[{"type": "result"}])
    assert wrong["cost"] == null and _problem(wrong, "no usage event")


def test_the_report_carries_its_evidence_label(tmp_path):
    """CLM-1: a report says what kind of evidence it is; only a declared
    pilot (ADR-66, ADR-75) is a measurement."""
    audit, receipts = _clean()
    session = read_session(_session(tmp_path, audit, receipts, [_ok()]))
    report = build_report(session, "unmeasured_rehearsal")
    assert report["evidence_kind"] == "unmeasured_rehearsal" and report["measured"] is False
    assert build_report(session, "development_check")["measured"] is False
    assert build_report(session, "pilot")["measured"] is True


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


def _second_launch(rows):
    return [{**row, "launch": "two"} for row in rows]


def test_a_relaunched_bridge_is_read_launch_by_launch(tmp_path):
    """THR-8: a relaunch appends to the same files and restarts row numbers,
    time stamps, arrival numbers and correlation ids. Each launch is checked
    on its own and the counts are summed."""
    audit, receipts = _clean(3)
    again_audit, again_receipts = _clean(2)
    audit += _second_launch([_launch(), *again_audit, _arrival(3)])
    receipts += _second_launch([_launch(), *again_receipts, _not_forwarded(3, "bridge_shutdown")])
    report = _report(tmp_path, audit, receipts, [_ok(), _ok(1)])
    assert report["ok"] is True, report["problems"]
    gateway = report["gateway"]
    assert gateway["launches"] == 2 and gateway["arrived"] == 6 and gateway["applied"] == 5
    assert gateway["not_forwarded"] == {"bridge_shutdown": 1}


def test_launches_that_do_not_line_up_fail_the_report(tmp_path):
    """THR-8: rows with no launch identity, a launch that does not open with
    its launch row, and a launch present in one file only are each a damaged
    or foreign record."""
    audit, receipts = _clean()
    session = _session(tmp_path / "a", audit, receipts, [_ok()])
    path = session / "actuation-receipts.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text("".join(json.dumps({**r, "launch": None}) + "\n" for r in rows))
    report = build_report(read_session(session), "development_check")
    assert _problem(report, "without a launch identity")
    assert _problem(report, "do not hold the same launches")
    extra = _second_launch([_arrival(1), _decision(1), _decision(1, "receipt"), _released(1)])
    unopened = _report(tmp_path / "b", audit + extra, receipts, [_ok()])
    assert _problem(unopened, "does not open with a launch row")


def test_a_receipt_must_carry_the_hash_the_gateway_recorded(tmp_path):
    """THR-8: the gateway and the driver side both hash the channel and the
    value handed to the bridge. A receipt whose hash is missing or differs
    means the two did not handle the same command."""
    audit, receipts = _clean()
    receipts[-1] = {**receipts[-1], "payload_hash": "sha256:other"}
    differs = _report(tmp_path / "a", audit, receipts, [_ok()])
    assert _problem(differs, "payload hash") and differs["gateway"]["payload_hash_mismatches"] == 1
    receipts[-1] = {k: v for k, v in receipts[-1].items() if k != "payload_hash"}
    assert _problem(_report(tmp_path / "b", audit, receipts, [_ok()]), "payload hash")


def test_commands_checked_while_the_arm_settles_are_counted_apart(tmp_path):
    """THR-8: a command the bridge drops after a reset is checked by the
    gateway and not released. It is not an applied decision, needs no
    receipt, and is counted on its own line."""
    audit, receipts = _clean(2)
    audit += [_arrival(3), _decision(3), _decision(3, "receipt"), _decision(3, "unforwarded")]
    receipts.append(_not_forwarded(3, "reset_settling"))
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert report["ok"], report["problems"]
    assert report["gateway"]["checked_while_settling"] == 1
    assert report["gateway"]["passed_unchanged"] == 2 and report["gateway"]["applied"] == 2


def _step(reason, allowances):
    return {
        "monotonic_ns": 50_000_000,
        "channel": None,
        "decision": "step_over_allowance",
        "reason": reason,
        "allowances": allowances,
    }


def test_a_large_first_step_after_a_reset_is_listed_with_its_size(tmp_path):
    """THR-8: the first target applied after a reset can be several rate
    allowances from home, because the bridge dropped commands the guard had
    counted. The report lists it; it does not fail the session."""
    audit, receipts = _clean()
    report = _report(tmp_path, audit, [*receipts, _step("after_reset", 12.4)], [_ok()])
    assert report["ok"], report["problems"]
    assert report["gateway"]["steps_over_allowance"] == {"after_reset": 1}
    assert report["gateway"]["largest_step_allowances"] == 12.4


@pytest.mark.parametrize("reason", ["in_episode", "something_else", None])
def test_a_large_step_inside_an_episode_fails_the_report(tmp_path, reason):
    """THR-5 / THR-8: inside an episode every applied step is within one
    rate allowance. A larger one, or one whose reason is not the reset,
    means the limit was not kept, and the session is not reported ok."""
    audit, receipts = _clean()
    report = _report(tmp_path, audit, [*receipts, _step(reason, 2.0)], [_ok()])
    assert not report["ok"]
    assert any("more than one rate allowance" in p for p in report["problems"])


def test_a_command_refused_while_the_arm_settles_is_not_an_intervention(tmp_path):
    """THR-8: the bridge drops what it reads while the arm settles. A stale
    command the gateway held there was dropped whatever it decided: it has
    one outcome, not forwarded, and is not counted as withheld."""
    audit, receipts = _clean(2)
    audit += [_arrival(3), _decision(3, "hold", reason="stale_stamp")]
    receipts.append(_not_forwarded(3, "reset_settling"))
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert report["ok"], report["problems"]
    assert report["gateway"]["withheld"] == 0 and report["interventions"]["gateway_withheld"] == 0
    assert report["gateway"]["checked_while_settling"] == 1


def _folded(first, second, digest="sha256:folded"):
    """Two requests that left as one bridge command: the gateway's rows for
    each, and the one receipt that names both."""
    audit = []
    for n in (first, second):
        audit += [_arrival(n), _decision(n), _decision(n, "receipt")]
        audit.append({**_released(n), "payload_hash": digest, "folded": True})
    receipt = {
        **_receipt(first),
        "payload_hash": digest,
        "folded": True,
        "requests": [
            {"channel": "joint_cmd", "correlation_id": f"{ENV}-{first}", "arrival": first},
            {"channel": "gripper_cmd", "correlation_id": f"{ENV}-{second}", "arrival": second},
        ],
    }
    return audit, receipt


def test_a_folded_command_is_one_application_of_two_requests(tmp_path):
    """THR-8: one bridge command that carried two requests is counted once
    as applied, and both requests are accounted for."""
    audit, receipts = _clean(2)
    more, receipt = _folded(3, 4)
    report = _report(tmp_path, audit + more, [*receipts, receipt], [_ok()])
    assert report["ok"], report["problems"]
    gateway = report["gateway"]
    assert (gateway["applied"], gateway["applied_requests"]) == (3, 4)
    assert gateway["passed_unchanged"] == 4 and gateway["arrivals_without_outcome"] == 0


def test_a_folded_receipt_must_match_the_hash_of_every_request_it_names(tmp_path):
    """THR-8: the receipt of a folded command carries one hash; the gateway
    must have recorded that hash for each request the command carried."""
    audit, receipts = _clean(2)
    more, receipt = _folded(3, 4)
    more[-1] = {**more[-1], "payload_hash": "sha256:other"}
    report = _report(tmp_path, audit + more, [*receipts, receipt], [_ok()])
    assert _problem(report, "payload hash") and report["gateway"]["payload_hash_mismatches"] == 1


def test_a_receipts_row_that_could_not_be_written_fails_the_report(tmp_path):
    """THR-7 / THR-8: the driver side records in the audit file that a
    receipts row was lost. The report fails on it and does not count it as
    a withheld request, because no request is behind it."""
    audit, receipts = _clean()
    stop = {**_decision(5, "stop", reason="receipt_sink_failure"), "source": "driver"}
    audit.append({**stop, "correlation_id": None})
    report = _report(tmp_path, audit, receipts, [_ok()])
    assert _problem(report, "receipts row could not be written")
    assert report["gateway"]["stopped"] is True and report["gateway"]["withheld"] == 0


def test_a_hold_that_paired_the_fingers_is_counted(tmp_path):
    """THR-8: a gripper hold that put fingers set apart back together moved
    the target; the report counts such holds."""
    audit, receipts = _clean(2)
    audit += [_arrival(3), _decision(3, "hold", reason="non_finite")]
    hold = {**_receipt(3), "channel": "gripper_cmd", "decision": "hold_applied"}
    report = _report(tmp_path, audit, [*receipts, {**hold, "reason": "fingers_paired"}], [_ok()])
    assert report["ok"], report["problems"]
    assert report["gateway"]["holds_that_paired_fingers"] == 1 and report["gateway"]["applied"] == 2


def test_token_cost_is_read_from_a_codex_stream(tmp_path):
    """HAR-5: a Codex `--json` stream reports usage on `turn.completed`, at
    the top level of the event. Its input count already includes the cached
    part, so nothing is added to it; other events carry no usage."""
    audit, receipts = _clean()
    usage = [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "item.started", "item": {"id": "i1"}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 900, "cached_input_tokens": 600, "output_tokens": 120},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 30}},
    ]
    report = _report(tmp_path, audit, receipts, [_ok()], usage=usage)
    assert report["ok"] is True, report["problems"]
    assert report["cost"] == {"recorded": True, "output_tokens": 150, "input_tokens": 1000}


def test_a_usage_count_that_is_not_a_number_is_a_problem_not_a_crash(tmp_path):
    """HAR-5, CON-8: a damaged count is reported and left out of the total."""
    audit, receipts = _clean()
    usage = [
        {"type": "turn.completed", "usage": {"input_tokens": "many", "output_tokens": 30}},
        {"type": "assistant", "message": {"id": "m1", "usage": {"output_tokens": -5}}},
    ]
    report = _report(tmp_path, audit, receipts, [_ok()], usage=usage)
    assert _problem(report, "token count that is not a whole number")
    assert report["cost"] == {"recorded": True, "output_tokens": 30, "input_tokens": 0}
