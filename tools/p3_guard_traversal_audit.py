"""Read-only guard-traversal audit of retained capture runs (BG-1, HAR-4, CON-8).

Reads each run's retained instrumented graph, capture journal and raw traces.
Launches nothing. A retained launch graph is instrumented (recorder, absolute
paths), so it is not re-validated here: pass --validation with the validator
report retained for the authored or staged graph. Without it only evidence
consistency is reported and no run counts as traversal-verified.
One JSON object on stdout; exit 0 iff every run is evidence-consistent and,
when --validation is given, traversal-verified.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from p3_evidence import GUARD  # noqa: E402

from aisle.harness.execution_capture import verify_capture  # noqa: E402
from aisle.harness.p3_guard_traversal import guard_traversal  # noqa: E402

UNEVALUATED = dict(ok=False, errors=[])


def audit_run(run, validation=None):
    """Summary for one run directory's first launch; refusals become a retained error."""
    run = Path(run).resolve()
    try:
        raw = (run / "graph.yaml").read_bytes()
        node = next(n for n in yaml.safe_load(raw)["nodes"] if n["id"] == "ik-trajectory")
        config = json.loads(node["env"]["AISLE_EXECUTION_CAPTURE_CONFIG"])
        traces = run / "traces"
        journal = verify_capture(
            traces / "executions/ik-trajectory.jsonl", traces, config, guard_endpoints=GUARD
        )
        result = guard_traversal(
            journal,
            traces,
            guard_endpoints=GUARD,
            static_validation=UNEVALUATED if validation is None else validation,
        )
    except (OSError, ValueError, KeyError, StopIteration, TypeError) as exc:
        result = dict(
            evidence_consistent=False,
            guard_traversal_verified=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    return dict(run=run.name, static_evaluated=validation is not None, **result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--validation", type=Path, help="retained validator report (JSON)")
    args = parser.parse_args(argv)
    validation = None if args.validation is None else json.loads(args.validation.read_text())
    rows = [audit_run(run, validation) for run in args.runs]
    keys = ("emitted_commands", "forwarded_commands", "withheld_commands")
    keys += ("duplicate_forwards", "unattributed_guard_rows")
    report = dict(
        ok=all(
            row["evidence_consistent"] if validation is None else row["guard_traversal_verified"]
            for row in rows
        ),
        runs=rows,
        totals={key: sum(row.get(key, 0) for row in rows) for key in keys},
        launched=False,
        physical_completion="unknown",
    )
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
