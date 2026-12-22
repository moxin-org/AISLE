"""Read-only audit of retained trace trees for rows that never reached the recorder (HAR-4, CON-8).

A producer numbers its messages per environment, so a sequence number missing
between the first and last recorded ones is a row the recorder never wrote.
The P3 chain runner reports this for its own chain when it closes
(`trace_gaps` in the chain outcome); this tool applies the same check to any
retained run: every directory under the given roots that holds `*.arrow`
trace streams. Launches nothing and changes nothing.
One JSON object on stdout; exit 0 iff at least one trace directory was read
and none has a missing row or an unreadable stream. `missing_rows` counts each
stream's first affected environment only, as `trace_gaps` does.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pyarrow as pa

from aisle.harness.p3_chain_runner import trace_gaps


def trace_dirs(roots):
    """Every directory under the roots that directly holds a trace stream, once, sorted."""
    found = set()
    for root in roots:
        for directory, _, files in os.walk(Path(root).resolve()):
            if any(name.endswith(".arrow") for name in files):
                found.add(Path(directory))
    return sorted(found)


def row_count(traces):
    """Rows in the readable streams of one trace directory."""
    total = 0
    for source in traces.glob("*.arrow"):
        try:
            with pa.memory_map(str(source), "r") as stream:
                total += pa.ipc.open_stream(stream).read_all().num_rows
        except (OSError, pa.ArrowException):
            continue  # trace_gaps reports the unreadable stream
    return total


def audit(roots):
    directories = trace_dirs(roots)
    gaps = [
        dict(traces=str(directory), streams=streams)
        for directory in directories
        if (streams := trace_gaps(directory))
    ]
    entries = [entry for gap in gaps for entry in gap["streams"].values()]
    return dict(
        ok=bool(directories) and not gaps,
        trace_dirs=len(directories),
        rows=sum(row_count(directory) for directory in directories),
        dirs_with_gaps=sum(
            any("missing_count" in entry for entry in gap["streams"].values()) for gap in gaps
        ),
        missing_rows=sum(entry.get("missing_count", 0) for entry in entries),
        unreadable=sum("error" in entry for entry in entries),
        gaps=gaps,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path, help="run or archive directories")
    report = audit(parser.parse_args(argv).roots)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
