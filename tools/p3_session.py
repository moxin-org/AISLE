#!/usr/bin/env python3
"""One P3 session: a participant writes a worker, then that worker runs the held-out chains.

The participant and the chain launcher are passed in, so the same sequence
serves the mock participant and a real front end. `run_session` applies no
acceptance rule: it retains what happened, one record per assigned chain, for
an analyzer that is not frozen yet (ADR-p3-codex-participant).

The command line binds the confined launch (`p3_participant_launch.py`) and
the real chain launcher. It executes the front end, a provider and the
simulator, so running it needs the owner's authorization; it reports no
measured session.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from p3_chain_run import ACCEPTANCE_S, CLEANUP_S, run_chain  # noqa: E402
from p3_isolated_mock import capture_generated_source  # noqa: E402

from aisle.harness.p3_task_boundary import _identifier, write_once  # noqa: E402

MAX_WALL_S = 9000  # the draft's 2.5 hours, participant and acceptance together
MAX_CHAINS = 8  # the draft's held-out chains per session
PILOT_CHAINS = 4  # the owner's even split of the session (2026-12-03)
#: per chain, outside its four phases: preparing it and exporting its policy bundle
OVERHEAD_S = 60.0


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _canonical(path):
    path = Path(path).absolute()
    return path.parent.resolve() / path.name


def run_session(
    *,
    root,
    out,
    socket_dir,
    workspace,
    bundle,
    arm,
    session_id,
    seeds,
    participant,
    chain=run_chain,
    wall_s=MAX_WALL_S,
    timeout_s=300,
    startup_timeout_s=480,
    clock=time.monotonic,
):
    """Run one session and return its record, also written to `out/session.json`.

    `participant(work=, private=, bundle=, arm=, session_id=)` returns the
    participant record (`tools/p3_participant.run_participant` bound to its
    launch). Each seed is one chain, attempted at most once and never replaced,
    and every seed ends with exactly one row. One wall budget covers the
    participant and every chain: a chain is not started unless its whole
    envelope still fits.

    Invalid bindings raise before anything is created. After `out` exists every
    outcome is written; only an interrupt is raised again, after the record.
    The caller must not put the arm in `out`, `workspace` or `session_id`.
    """
    out, workspace, bundle = _canonical(out), _canonical(workspace), Path(bundle)
    _require(
        arm in ("history", "trace") and _identifier(session_id) and len(session_id) <= 60,
        "invalid session binding",
    )
    _require(
        type(seeds) is list
        and 0 < len(seeds) <= MAX_CHAINS
        and all(type(seed) is int and seed >= 0 for seed in seeds)
        and len(set(seeds)) == len(seeds),
        "held-out seeds must be distinct and at most eight",
    )
    _require(type(wall_s) in (int, float) and 0 < wall_s <= MAX_WALL_S, "invalid session deadline")
    started = clock()
    out.mkdir(parents=True, exist_ok=False)
    record = dict(
        schema_version="aisle.p3-session.v1",
        session_id=session_id,
        arm=arm,
        seeds=seeds,
        wall_budget_s=wall_s,
        stop=None,
        participant=None,
        worker_sha256=None,
        chains=[],
        measured_session=False,
    )
    raised = None
    try:
        work = out / "participant"
        workspace.mkdir(parents=True, exist_ok=False)
        work.mkdir()
        (out / "chains").mkdir()
        made = participant(
            work=work, private=out / "private", bundle=bundle, arm=arm, session_id=session_id
        )
        _require(type(made) is dict, "participant returned no record")
        record["participant"] = {
            k: made.get(k) for k in ("ok", "stop", "error", "worker_sha256", "problems", "evidence")
        }
        if made.get("ok") is not True:
            record["stop"] = "participant_" + str(made.get("stop"))
        else:
            # Read the bytes the chains will run, and require they are the ones captured.
            source = capture_generated_source(work)
            if hashlib.sha256(source).hexdigest() != made.get("worker_sha256"):
                record["stop"] = "worker_changed_after_capture"
            else:
                record["worker_sha256"] = made["worker_sha256"]
                envelope = chain_envelope_s(startup_timeout_s, timeout_s)
                record["stop"] = _chains(
                    record,
                    lambda index, seed: chain(
                        root=root,
                        work=out / "chains" / f"c{index}",
                        socket_dir=socket_dir,
                        workspace=workspace / f"c{index}",
                        bundle=bundle,
                        arm=arm,
                        seed=seed,
                        session_id=f"{session_id}-c{index}",
                        timeout_s=timeout_s,
                        startup_timeout_s=startup_timeout_s,
                        source=source,
                    ),
                    lambda: wall_s - (clock() - started) >= envelope,
                )
    except BaseException as exc:  # retained below; only an interrupt is raised again
        raised = exc
        record["stop"] = "failure" if isinstance(exc, Exception) else "interrupted"
        record["error"] = f"{type(exc).__name__}: {exc}"
    rows = {row["seed"] for row in record["chains"]}
    for index, seed in enumerate(seeds):
        if seed not in rows:
            record["chains"].append(dict(index=index, seed=seed, classification="not_run"))
    record["classifications"] = dict(Counter(row["classification"] for row in record["chains"]))
    record["wall_s"] = clock() - started
    try:
        text = json.dumps(record, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        record.update(participant=None, stop="failure", error="session record was not retainable")
        record["chains"] = [
            dict(index=r["index"], seed=r["seed"], classification=r["classification"])
            for r in record["chains"]
        ]
        text = json.dumps(record, sort_keys=True, allow_nan=False)
    write_once(out / "session.json", text + "\n")
    if raised is not None and not isinstance(raised, Exception):
        raise raised
    return record


def _chains(record, launch, fits):
    """Attempt each assigned chain once, in order.

    A chain's outcome never stops the session, whatever the worker did: skipping
    the remaining seeds because a candidate failed would leave the arms with
    different numbers of scored chains. Only a launcher that raises halts, since
    that chain has no outcome at all and the fault is not the candidate's.
    """
    for index, seed in enumerate(record["seeds"]):
        if not fits():
            return "wall_budget"
        row = dict(index=index, seed=seed)
        record["chains"].append(row)
        try:
            done = launch(index, seed)
        except Exception as exc:
            row.update(classification="not_closed", error=f"{type(exc).__name__}: {exc}")
            return "halted"
        if type(done) is not dict or type(done.get("classification")) is not str:
            row.update(classification="not_closed", error="chain returned no outcome")
            return "halted"
        traversal = done.get("guard_traversal")
        row.update(
            classification=done["classification"],
            reached_task=done.get("reached_task"),
            worker_ok=done.get("worker_ok"),
            guard_traversal_verified=(
                traversal.get("guard_traversal_verified") if type(traversal) is dict else None
            ),
        )
    return "complete"


def chain_envelope_s(startup_timeout_s, timeout_s):
    """The wall time one chain must be able to use before it is started."""
    return startup_timeout_s + timeout_s + ACCEPTANCE_S + CLEANUP_S + OVERHEAD_S


def main(argv=None):
    """Run one session from the shell; JSON on stdout, exit 0 iff every chain was attempted."""
    from p3_participant_launch import ARMS, add_launch_arguments, bound_launch

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--out", required=True, help="new directory for the session")
    parser.add_argument("--socket-dir", required=True, help="short caller-owned directory")
    parser.add_argument("--workspace-dir", required=True, help="new worker-visible directory")
    parser.add_argument("--bundle", required=True, help="exported policy evidence bundle")
    parser.add_argument("--arm", required=True, choices=ARMS)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--seeds", required=True, help="comma-separated held-out seeds")
    parser.add_argument("--wall-s", type=float, default=MAX_WALL_S)
    parser.add_argument("--timeout-s", type=float, default=300)
    parser.add_argument("--startup-timeout-s", type=float, default=480)
    add_launch_arguments(parser)
    args = parser.parse_args(argv)
    report = dict(ok=False, session_id=args.session_id, measured_session=False)
    try:
        names = args.seeds.split(",")
        _require(
            all(re.fullmatch(r"[0-9]+", name) for name in names),
            "seeds must be comma-separated non-negative integers",
        )
        seeds = [int(name) for name in names]
        _require(len(seeds) <= PILOT_CHAINS, "a pilot session has at most four held-out chains")
        needed = len(seeds) * chain_envelope_s(args.startup_timeout_s, args.timeout_s)
        _require(
            0 < args.participant_wall_s <= args.wall_s - needed,
            "the participant's share and every chain's envelope must fit the session deadline",
        )
        out = _canonical(args.out)
        record = run_session(
            root=args.root,
            out=out,
            socket_dir=args.socket_dir,
            workspace=args.workspace_dir,
            bundle=Path(args.bundle).resolve(strict=True),
            arm=args.arm,
            session_id=args.session_id,
            seeds=seeds,
            participant=bound_launch(
                args, scratch=out / "participant-scratch", launch=out / "participant-launch"
            ),
            wall_s=args.wall_s,
            timeout_s=args.timeout_s,
            startup_timeout_s=args.startup_timeout_s,
        )
        report.update(
            ok=record["stop"] == "complete",
            out=str(out),
            stop=record["stop"],
            error=record.get("error"),
            worker_sha256=record["worker_sha256"],
            classifications=record["classifications"],
        )
    except KeyboardInterrupt:
        report["error"] = "interrupted"
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
