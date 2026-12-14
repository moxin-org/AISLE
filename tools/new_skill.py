#!/usr/bin/env python3
"""Scaffold an agent-authored node as a skill directory (ADR-75 stage 3).

    uv run python tools/new_skill.py --id shelf-gap-finder \\
        --provides stock_detection \\
        --input poses:posearray7d_f32:30 \\
        --output stock_report:json_utf8:best_effort \\
        --safety-class perception \\
        --eval-graph graphs/eval_shelf_gap_finder.yaml --tier T1 --seeds 0..7

Writes skills/<id>/{skill.yaml,<id with underscores>.py,eval.yaml} and nothing else. Register
it afterwards with `harness skill register skills/<id>`. One JSON report on
stdout; exit 0 iff ok (CON-8).
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

from aisle.harness.skill_scaffold import ScaffoldError, scaffold, write_scaffold

DEFAULT_ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--id", required=True, dest="skill_id")
    parser.add_argument("--provides", action="append", default=[])
    parser.add_argument("--requires", action="append", default=[])
    parser.add_argument("--input", action="append", default=[], dest="inputs")
    parser.add_argument("--output", action="append", default=[], dest="outputs")
    parser.add_argument("--safety-class", required=True)
    parser.add_argument("--arm", action="append", default=[], dest="arms")
    parser.add_argument("--gripper", default="any")
    parser.add_argument("--eval-graph", required=True)
    parser.add_argument("--tier", required=True)
    parser.add_argument("--seeds", required=True)
    parser.add_argument("--min-pass-rate", type=float, default=0.75)
    return parser


def main() -> int:
    args = vars(build_parser().parse_args())
    root = args.pop("root")
    args["arms"] = args["arms"] or ["franka"]
    try:
        written = write_scaffold(root, scaffold(root, **args))
    except (ScaffoldError, OSError, ValueError, tomllib.TOMLDecodeError) as refused:
        print(json.dumps({"ok": False, "error": str(refused)}))
        print(f"refused: {refused}", file=sys.stderr)
        return 1
    files = [path.relative_to(root).as_posix() for path in written]
    print(json.dumps({"ok": True, "skill": args["skill_id"], "files": files}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
