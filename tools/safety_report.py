#!/usr/bin/env python3
"""Per-session safety report for a run on the gated bridge (ADR-75 stage 4).

    uv run python tools/safety_report.py --run-dir runs/<id> \\
        --evidence-kind unmeasured_rehearsal [--usage agent-stream.jsonl]

One JSON report on stdout; exit 0 iff the records are complete and nothing
was applied without a gateway decision (CON-8). The tool does not label a
session measured.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from aisle.harness.safety_report import EVIDENCE_KINDS, build_report, read_session


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--evidence-kind", choices=EVIDENCE_KINDS, required=True)
    parser.add_argument("--usage", type=Path, help="the agent's stream-json output")
    args = parser.parse_args()
    report = build_report(read_session(args.run_dir, usage=args.usage), args.evidence_kind)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
