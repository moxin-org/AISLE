"""Any retained trace tree can be audited for rows that never reached the recorder (HAR-4)."""

import json
import sys
from pathlib import Path

import pyarrow as pa
import pytest

from aisle.harness.trace_recorder import TRACE_SCHEMA

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import trace_gaps_audit as audit  # noqa: E402

pytestmark = pytest.mark.unit


def write(trace_dir, endpoint, seqs):
    trace_dir.mkdir(parents=True, exist_ok=True)
    rows = len(seqs)
    batch = pa.record_batch(
        [
            pa.array([s * 10 for s in seqs], pa.int64()),
            pa.array([0] * rows, pa.int32()),
            pa.array(seqs, pa.int64()),
            pa.array([None] * rows, pa.list_(pa.float64())),
            pa.array([None] * rows, pa.string()),
        ],
        schema=TRACE_SCHEMA,
    )
    with pa.ipc.new_stream(trace_dir / f"{endpoint}.arrow", TRACE_SCHEMA) as writer:
        writer.write_batch(batch)


def run(capsys, *roots):
    code = audit.main([str(root) for root in roots])
    return code, json.loads(capsys.readouterr().out)


def test_complete_trace_trees_pass_with_their_row_count(tmp_path, capsys):
    """HAR-4, CON-8: every trace directory under a root is read; complete ones exit 0."""
    write(tmp_path / "a/traces", "sim__joint_state", [1, 2, 3])
    write(tmp_path / "b/run/traces", "sim__joint_state", [5, 6])
    code, report = run(capsys, tmp_path)
    assert code == 0
    assert report == dict(
        ok=True, trace_dirs=2, rows=5, dirs_with_gaps=0, missing_rows=0, unreadable=0, gaps=[]
    )


def test_a_missing_row_is_named_with_its_directory_and_stream(tmp_path, capsys):
    """HAR-4: the directory, stream and sequence number of a lost row are reported; exit 1."""
    write(tmp_path / "good/traces", "sim__joint_state", [1, 2, 3])
    write(tmp_path / "bad/traces", "sim__joint_state", [1, 2, 4])
    write(tmp_path / "bad/traces", "sim__gripper_state", [1, 2, 4])
    code, report = run(capsys, tmp_path)
    assert code == 1 and report["ok"] is False
    assert (report["dirs_with_gaps"], report["missing_rows"]) == (1, 2)
    assert report["gaps"] == [
        dict(
            traces=str(tmp_path / "bad/traces"),
            streams={
                "sim/gripper_state": dict(env_id=0, missing=[3], missing_count=1),
                "sim/joint_state": dict(env_id=0, missing=[3], missing_count=1),
            },
        )
    ]


def test_an_unreadable_trace_fails_the_audit_without_counting_as_a_lost_row(tmp_path, capsys):
    """HAR-4: a file that cannot be read is reported as such, never as complete."""
    write(tmp_path / "traces", "sim__joint_state", [1, 2])
    (tmp_path / "traces/sim__broken.arrow").write_bytes(b"not arrow")
    code, report = run(capsys, tmp_path)
    assert code == 1
    assert (report["unreadable"], report["missing_rows"], report["rows"]) == (1, 0, 2)
    assert "error" in report["gaps"][0]["streams"]["sim/broken"]


def test_a_root_without_traces_is_not_reported_as_complete(tmp_path, capsys):
    """CON-8: nothing audited is not a pass."""
    code, report = run(capsys, tmp_path, tmp_path / "absent")
    assert code == 1 and report["ok"] is False and report["trace_dirs"] == 0


def test_a_directory_reached_from_two_roots_is_audited_once(tmp_path, capsys):
    """HAR-4: overlapping roots do not double the counts."""
    write(tmp_path / "a/traces", "sim__joint_state", [1, 3])
    code, report = run(capsys, tmp_path, tmp_path / "a")
    assert code == 1 and (report["trace_dirs"], report["missing_rows"]) == (1, 1)
