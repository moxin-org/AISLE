"""g1_sysid: fit the G1 arm's dynamics from a bus log (ADR-g1-driver
amendment on system identification; HWP-8).

  rehearse --seed N --out LOG   run the excitation on the simulated arm
  fit LOG                       latency, inertia, friction, static offset per joint;
                                refuses a log it cannot vouch for

A log is JSON lines: a header with `source`, `kp` and `kd`, then one record
per command. No command here reaches a robot: on hardware the excitation has
to come through the guard, from a graph.

CON-8: JSON stdout, logs stderr, exit 0 iff ok."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

#: what a log may say it is, and what a fit of it counts as (HWP-8)
EVIDENCE = {"simulated": "hardware_dry_run"}
HOME = (-1.2, -0.1, 0.0, 0.3, 0.0, 1.5, 0.0)


def rehearse(seed: int, out: Path, amplitude: float) -> dict:
    from aisle.hardware.sysid_rehearsal import random_truth, record
    from aisle.nodes.g1_driver import ARM_KD, ARM_KP

    truth = random_truth(seed)
    records = record(truth, np.array(HOME), amplitude, seed)
    header = {"source": "simulated", "kp": ARM_KP, "kd": ARM_KD, "seed": seed}
    out.write_text("".join(json.dumps(row) + "\n" for row in [header, *records]))
    known = {k: v.tolist() if isinstance(v, np.ndarray) else v for k, v in asdict(truth).items()}
    return {
        "ok": True,
        "source": "simulated",
        "log": str(out),
        "records": len(records),
        "truth": known,
    }


def fit_log(path: Path) -> dict:
    from aisle.embodiment import G1_RIGHT_ARM_JOINTS
    from aisle.hardware.sysid import fit

    header, *records = [json.loads(line) for line in path.read_text().splitlines()]
    if header["source"] not in EVIDENCE:
        raise ValueError(f"unknown source {header['source']!r}; known: {sorted(EVIDENCE)}")
    joints = fit(records, header["kp"], header["kd"])
    return {
        "ok": True,
        "source": header["source"],
        "evidence": EVIDENCE[header["source"]],
        "joints": dict(zip(G1_RIGHT_ARM_JOINTS, joints, strict=True)),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    simulated = commands.add_parser("rehearse")
    simulated.add_argument("--seed", type=int, default=0)
    simulated.add_argument("--amplitude", type=float, default=0.1)
    simulated.add_argument("--out", type=Path, required=True)
    commands.add_parser("fit").add_argument("log", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "rehearse":
            result = rehearse(args.seed, args.out, args.amplitude)
        else:
            result = fit_log(args.log)
    except (OSError, ValueError, KeyError, TypeError) as error:
        result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    print(json.dumps(result, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
