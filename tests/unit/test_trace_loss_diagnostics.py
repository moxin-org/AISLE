"""A trace row that never arrived must name itself: recorder skips and sequence gaps (HAR-4)."""

import json

import pyarrow as pa
import pytest

from aisle.harness.p3_chain_runner import trace_gaps
from aisle.harness.trace_recorder import TRACE_SCHEMA, skipped_event_note

pytestmark = pytest.mark.unit


def write(trace_dir, endpoint, seqs, env_id=0):
    rows = len(seqs)
    batch = pa.record_batch(
        [
            pa.array([s * 10 for s in seqs], pa.int64()),
            pa.array([env_id] * rows, pa.int32()),
            pa.array(seqs, pa.int64()),
            pa.array([None] * rows, pa.list_(pa.float64())),
            pa.array([None] * rows, pa.string()),
        ],
        schema=TRACE_SCHEMA,
    )
    with pa.ipc.new_stream(trace_dir / f"{endpoint}.arrow", TRACE_SCHEMA) as writer:
        writer.write_batch(batch)


@pytest.mark.parametrize("kind", ["STOP", "INPUT_CLOSED"])
def test_routine_shutdown_events_are_not_noted(kind):
    """HAR-4: the events every run ends with do not fill the log."""
    assert skipped_event_note({"type": kind, "id": "a__b"}) is None


def test_an_input_is_never_noted_as_skipped():
    """HAR-4: only events the recorder does not write are noted."""
    assert skipped_event_note({"type": "INPUT", "id": "a__b"}) is None


def test_an_error_event_is_noted_with_its_input_and_bounded_text():
    """HAR-4: an event the recorder drops leaves one bounded JSON line naming it."""
    note = json.loads(skipped_event_note({"type": "ERROR", "id": "a__b", "error": "x" * 5000}))
    assert note["trace_recorder_skipped"] == "ERROR" and note["id"] == "a__b"
    assert len(note["error"]) == 300


def test_an_unknown_event_without_fields_is_still_noted():
    """HAR-4: an event type the recorder has never seen is named, not ignored."""
    assert json.loads(skipped_event_note({"type": "NEW"})) == {"trace_recorder_skipped": "NEW"}


def test_complete_streams_report_no_gaps(tmp_path):
    """HAR-4: contiguous, constant and single-row streams are complete."""
    write(tmp_path, "sim__joint_state", [1, 2, 3, 4])
    write(tmp_path, "node__turn_done", [0, 0, 0])
    write(tmp_path, "node__goal", [7])
    assert trace_gaps(tmp_path) == {}


def test_a_missing_sequence_number_is_named_by_stream(tmp_path):
    """HAR-4: the stream and the sequence numbers that never arrived are reported."""
    write(tmp_path, "sim__joint_state", [1, 2, 4, 5, 9])
    write(tmp_path, "sim__gripper_state", [1, 2, 3])
    assert trace_gaps(tmp_path) == {
        "sim/joint_state": dict(env_id=0, missing=[3, 6, 7, 8], missing_count=4)
    }


def test_a_long_gap_is_counted_but_listed_only_in_part(tmp_path):
    """HAR-4: the report stays bounded however many rows are missing."""
    write(tmp_path, "sim__joint_state", [1, 1000])
    report = trace_gaps(tmp_path)["sim/joint_state"]
    assert report["missing_count"] == 998 and report["missing"] == list(range(2, 10))


def test_environments_are_judged_separately(tmp_path):
    """HAR-4: two environments interleaved on one stream are not mistaken for gaps."""
    batch_dir = tmp_path
    write(batch_dir, "sim__a", [1, 2, 3], env_id=0)
    write(batch_dir, "sim__b", [1, 3], env_id=1)
    assert trace_gaps(batch_dir) == {"sim/b": dict(env_id=1, missing=[2], missing_count=1)}


def test_an_unreadable_trace_is_reported_not_raised(tmp_path):
    """HAR-4: the diagnostic never fails the chain close."""
    (tmp_path / "sim__broken.arrow").write_bytes(b"not arrow")
    assert "error" in trace_gaps(tmp_path)["sim/broken"]
    assert trace_gaps(tmp_path / "absent") == {}
