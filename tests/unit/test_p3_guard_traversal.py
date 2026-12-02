"""Guard traversal is concluded from retained evidence plus static topology, never assumed."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests/unit"))

pytestmark = pytest.mark.unit


GATED = dict(ok=True, errors=[], warnings=[])


def emitted(invocation, topic, seq):
    return dict(
        kind="command_emitted",
        invocation_id=invocation,
        source=dict(endpoint=f"ik-trajectory/{topic}", seq=seq, sim_time_ns=seq, env_id=0),
    )


def forward(invocation, topic, seq, guard_seq=None):
    seq_out = seq if guard_seq is None else guard_seq
    return dict(
        invocation_id=invocation,
        origin=dict(endpoint=f"ik-trajectory/{topic}", seq=seq, sim_time_ns=seq, env_id=0),
        source=dict(
            endpoint=f"budget-guard/{topic}_safe", seq=seq_out, sim_time_ns=seq_out, env_id=0
        ),
    )


def guard(topic, seq):
    return (f"budget-guard/{topic}_safe", seq, 0, seq)


def journal(events, forwarded):
    return dict(events=[dict(kind="started", invocation_id="i1"), *events], forwarded=forwarded)


def summary(events, forwarded, rows, validation=GATED):
    from aisle.harness.p3_guard_traversal import traversal_summary

    return traversal_summary(journal(events, forwarded), set(rows), static_validation=validation)


def test_every_guard_output_traced_to_one_captured_command_is_verified():
    """BG-1, HAR-4: one forwarded row per emitted command and no other guard motion."""
    events = [emitted("i1", "joint_cmd", 1), emitted("i1", "gripper_cmd", 2)]
    forwards = [forward("i1", "joint_cmd", 1), forward("i1", "gripper_cmd", 2)]
    result = summary(events, forwards, [guard("joint_cmd", 1), guard("gripper_cmd", 2)])
    assert result["guard_traversal_verified"] is True
    assert result["emitted_commands"] == result["forwarded_commands"] == 2
    assert result["unattributed_guard_rows"] == result["withheld_commands"] == 0


def test_guard_motion_without_captured_ancestry_is_not_verified():
    """BG-1: a guard output no fixed-library invocation explains is unexplained motion."""
    rows = [guard("joint_cmd", 1), guard("joint_cmd", 7)]
    result = summary([emitted("i1", "joint_cmd", 1)], [forward("i1", "joint_cmd", 1)], rows)
    assert result["guard_traversal_verified"] is False
    assert result["unattributed_guard_rows"] == 1


def test_a_command_forwarded_twice_is_not_verified():
    """BG-1, CON-5: duplicated forwarding of one command is refused, not averaged away."""
    twice = [forward("i1", "joint_cmd", 1), forward("i1", "joint_cmd", 1, guard_seq=2)]
    rows = [guard("joint_cmd", 1), guard("joint_cmd", 2)]
    result = summary([emitted("i1", "joint_cmd", 1)], twice, rows)
    assert result["guard_traversal_verified"] is False
    assert result["duplicate_forwards"] == 1


def test_a_withheld_command_is_reported_and_is_not_delivery():
    """BG-1, HAR-4: a command the guard never forwarded is retained as withheld."""
    events = [emitted("i1", "joint_cmd", 1), emitted("i1", "joint_cmd", 2)]
    result = summary(events, [forward("i1", "joint_cmd", 1)], [guard("joint_cmd", 1)])
    assert result["withheld_commands"] == 1
    # no unexplained motion reached the simulator, so traversal itself still holds
    assert result["guard_traversal_verified"] is True
    assert result["physical_completion"] == "unknown"


@pytest.mark.parametrize(
    "validation",
    [
        dict(ok=False, errors=[]),
        dict(ok=False, errors=[dict(code="MOTION_UNGATED")]),
        dict(ok=True, errors=[dict(code="MOTION_UNGATED")]),
    ],
)
def test_evidence_without_a_passing_static_report_is_not_verified(validation):
    """VAL-5, BG-1: a clean journal cannot show there was no route around the guard."""
    result = summary(
        [emitted("i1", "joint_cmd", 1)],
        [forward("i1", "joint_cmd", 1)],
        [guard("joint_cmd", 1)],
        validation,
    )
    assert result["guard_traversal_verified"] is False
    assert result["evidence_consistent"] is True and result["static_motion_gated"] is False


def test_no_motion_evidence_is_not_a_verified_traversal():
    """HAR-4: an empty capture proves nothing about motion."""
    assert summary([], [], [])["guard_traversal_verified"] is False


def test_a_journal_from_another_trace_directory_is_refused():
    """HAR-2, CON-5: forwards must be rows of the retained guard streams being counted."""
    with pytest.raises(ValueError, match="retained guard rows"):
        summary(
            [emitted("i1", "joint_cmd", 1)],
            [forward("i1", "joint_cmd", 1)],
            [guard("joint_cmd", 9)],
        )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        dict(events=[]),
        dict(forwarded=[]),
        dict(events=[dict(kind="command_emitted")], forwarded=[]),
        dict(events=[], forwarded=[dict(invocation_id="i1")]),
        dict(events=[7], forwarded=[]),
    ],
)
def test_malformed_journal_is_refused(bad):
    """CON-5: the summary takes only a verified capture journal."""
    from aisle.harness.p3_guard_traversal import traversal_summary

    with pytest.raises(ValueError, match="journal"):
        traversal_summary(bad, set(), static_validation=GATED)


@pytest.mark.parametrize("validation", [None, True, dict(ok=1, errors=[]), dict(ok=True)])
def test_static_result_must_be_a_validator_report(validation):
    """VAL-5: a bare boolean is not accepted as the static result."""
    with pytest.raises(ValueError, match="static validation"):
        summary([], [], [], validation)


def _bundle(tmp_path):
    from p3_evidence import export_policy
    from test_p3_evidence import run_fixture

    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    return bundle


def test_exported_fixture_bundle_verifies_from_retained_files(tmp_path):
    """BG-1, HAR-4: the conclusion is reproducible from a retained policy bundle alone."""
    from p3_evidence import GUARD, read_policy

    from aisle.harness.p3_guard_traversal import guard_traversal

    bundle = _bundle(tmp_path)
    result = guard_traversal(
        read_policy(bundle)["journal"],
        bundle / "traces",
        guard_endpoints={"budget-guard/joint_cmd_safe"},
        static_validation=GATED,
    )
    assert result["guard_traversal_verified"] is True
    assert result["emitted_commands"] == result["forwarded_commands"] == result["guard_rows"] == 1
    assert json.dumps(result) and result["physical_completion"] == "unknown"
    # the fixture retains no gripper stream; a declared guard stream must be present
    with pytest.raises(ValueError, match="missing guard trace stream"):
        guard_traversal(
            read_policy(bundle)["journal"],
            bundle / "traces",
            guard_endpoints=GUARD,
            static_validation=GATED,
        )


def test_missing_or_unreadable_guard_stream_is_refused(tmp_path):
    """HAR-4: rows are counted from the raw guard streams, and each must be present."""
    from aisle.harness.p3_guard_traversal import retained_guard_rows

    with pytest.raises(ValueError, match="missing guard trace stream"):
        retained_guard_rows(tmp_path, {"budget-guard/joint_cmd_safe"})
    (tmp_path / "budget-guard__joint_cmd_safe.arrow").write_bytes(b"not arrow")
    with pytest.raises(ValueError, match="unreadable guard trace stream"):
        retained_guard_rows(tmp_path, {"budget-guard/joint_cmd_safe"})


def test_audit_tool_reports_evidence_only_until_a_static_report_is_supplied(tmp_path, capsys):
    """CON-8, BG-1: one JSON object; without a validator report nothing is traversal-verified."""
    import p3_guard_traversal_audit as audit

    assert audit.main([str(tmp_path / "absent")]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["launched"] is False
    row = report["runs"][0]
    assert row["error"] and row["static_evaluated"] is False
    assert row["guard_traversal_verified"] is False
