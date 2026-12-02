"""Guard traversal concluded from retained capture evidence plus static topology.

The capture journal says which commands the fixed library emitted and which guard
rows carry their ancestry. The validator says the simulator has no motion input
except the guard. Only both together support "executed motion traversed the
guard". Neither says the motion achieved anything: physical completion stays
unknown here.

One trace directory is examined per call. A run with relaunch directories needs
one call per launch, each with that launch's journal.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pyarrow as pa

from aisle.harness.p3_task_boundary import _require

ROW = ("sim_time_ns", "env_id", "seq")


def _row(ref):
    return (ref["endpoint"], *(ref[key] for key in ROW))


def _static(validation):
    """The ordinary validator's report on the launched graph, as retained by the caller."""
    _require(
        isinstance(validation, dict)
        and type(validation.get("ok")) is bool
        and isinstance(validation.get("errors"), list),
        "invalid static validation report",
    )
    codes = {e.get("code") for e in validation["errors"] if isinstance(e, dict)}
    return validation["ok"] and "MOTION_UNGATED" not in codes


def traversal_summary(journal, guard_rows, *, static_validation):
    """Pure accounting: every retained guard row against the journal's forwards."""
    _require(
        isinstance(journal, dict)
        and isinstance(journal.get("events"), list)
        and isinstance(journal.get("forwarded"), list),
        "invalid verified capture journal",
    )
    _require(isinstance(guard_rows, (set, frozenset)), "invalid retained guard rows")
    gated = _static(static_validation)
    try:
        emitted = {
            (event["invocation_id"], _row(event["source"]))
            for event in journal["events"]
            if event.get("kind") == "command_emitted"
        }
        origins = Counter(
            (row["invocation_id"], _row(row["origin"])) for row in journal["forwarded"]
        )
        sources = Counter(_row(row["source"]) for row in journal["forwarded"])
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid verified capture journal entry") from exc
    _require(set(origins) <= emitted, "forwarded row lacks an emitted command in the journal")
    _require(
        set(sources) <= guard_rows and max(sources.values(), default=1) == 1,
        "journal forwards do not match the retained guard rows",
    )
    duplicates = sum(count - 1 for count in origins.values())
    unattributed = len(guard_rows - set(sources))
    consistent = bool(emitted) and bool(origins) and not duplicates and not unattributed
    return dict(
        version=1,
        emitted_commands=len(emitted),
        forwarded_commands=len(origins),
        withheld_commands=len(emitted - set(origins)),
        duplicate_forwards=duplicates,
        guard_rows=len(guard_rows),
        unattributed_guard_rows=unattributed,
        evidence_consistent=consistent,
        static_motion_gated=gated,
        guard_traversal_verified=consistent and gated,
        physical_completion="unknown",
    )


def retained_guard_rows(trace_dir, guard_endpoints):
    """Identity of every guard motion row in the raw streams, attributed or not."""
    rows = set()
    for endpoint in sorted(guard_endpoints):
        source = Path(trace_dir) / (endpoint.replace("/", "__") + ".arrow")
        _require(source.is_file(), "missing guard trace stream: " + endpoint)
        try:
            with pa.memory_map(str(source), "r") as stream:
                table = pa.ipc.open_stream(stream).read_all().select(list(ROW))
        except (pa.ArrowInvalid, KeyError) as exc:
            raise ValueError("unreadable guard trace stream: " + endpoint) from exc
        found = {(endpoint, *(row[key] for key in ROW)) for row in table.to_pylist()}
        _require(len(found) == table.num_rows, "ambiguous guard trace row identity")
        rows |= found
    return rows


def guard_traversal(journal, trace_dir, *, guard_endpoints, static_validation):
    """Summary for one retained trace directory and the journal verified against it."""
    return traversal_summary(
        journal,
        retained_guard_rows(trace_dir, guard_endpoints),
        static_validation=static_validation,
    )
