#!/usr/bin/env python3
"""Launch one prepared P3 chain: staged graph, private host, confined worker, private outcome.

This is the step between `prepare_chain` and `close_chain`. It starts a real
dataflow, so with the staged T4 graph it starts the simulator. It never calls a
provider and never counts as a measured session (ADR-p3-chain-launch).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from p3_evidence import digest, export_policy
from p3_isolated_mock import launch_client
from p3_task_mock import WORKER_SOURCE

from aisle.harness.matched_runtime import capture_runtime
from aisle.harness.p3_chain_outcome import PHASES
from aisle.harness.p3_chain_runner import PhaseTimer, _records, close_chain, prepare_chain
from aisle.harness.p3_dora_host import TaskLink
from aisle.harness.p3_task_boundary import TaskSession, _require, write_once
from aisle.harness.reaper import reap_orphans
from aisle.harness.rollout import (
    EPISODE_TIMEOUT_S,
    _spawn_dora,
    _terminate,
    resolve_sim_identity,
    scrub_bringup_env,
    t4_chain_completion,
)
from aisle.scenes.pharmacy import MED_NAMES

ARMS = ("history", "trace")
# Engineering limits for this launcher, one per phase. They are not the measured
# session envelope, which is still unset (#646).
ACCEPTANCE_S = 90.0
CLEANUP_S = 60.0


def chain_env(plan, seed, ambient=None):
    """Process environment for `dora run`, built the way a T4 rollout builds it."""
    _require(type(seed) is int and seed >= 0, "invalid chain seed")
    identity = resolve_sim_identity("sim", "genesis")
    _require(identity.get("ok") is True, "simulator identity: " + str(identity.get("detail")))
    env = scrub_bringup_env(
        {
            **(os.environ if ambient is None else ambient),
            "AISLE_SEEDS": str(seed),
            "AISLE_TIER": "T4",
            "AISLE_EMBODIMENT": "franka",
            "AISLE_TIMEOUT_S": str(EPISODE_TIMEOUT_S),
            "AISLE_RESULTS": plan["results"],
            "AISLE_RESET_MODE": "teleport",
        }
    )
    # applied after the scrub, as in rollout(): never taken from the caller's shell
    env["AISLE_TURN_EPOCH"] = str(plan["turn_epoch"])
    env["AISLE_SIM_BACKEND"] = identity["sim_backend"]
    env["AISLE_SIM_ENGINE"] = identity["sim_engine"]
    return env


class _Timed:
    """The link as TaskSession's transport; ends the startup phase at the first event."""

    def __init__(self, link, timer, graph):
        self.link, self.timer, self.graph = link, timer, graph

    def next_event(self):
        event = self.link.next_event()
        if "startup_s" not in self.timer.spans:
            self.timer.end("startup_s")
            self.graph["first_event"] = True
        return event

    def send(self, topic, payload, metadata):
        self.link.send(topic, payload, metadata)


def _end_through(timer, phase):
    """End every phase up to and including `phase`; a skipped phase has zero length."""
    for name in PHASES[len(timer.spans) : PHASES.index(phase) + 1]:
        timer.end(name)


def verdicts_complete(plan, seed):
    """True once the rollout client has written every private verdict this chain owes."""
    try:
        return t4_chain_completion(_records(plan["results"]), [seed])["ok"] is True
    except ValueError:  # a row is still being written
        return False


def _stop_graph(
    process,
    plan,
    timer,
    *,
    acceptance_s,
    complete,
    terminate=_terminate,
    reap=reap_orphans,
    sleep=time.sleep,
):
    """Wait for the private verdicts, then stop and reap the graph.

    The graph does not end by itself: the guard and the recorder outlive every
    participant. Acceptance therefore ends when the verdicts are complete (or the
    process is gone, or the window runs out), and stopping the graph afterwards is
    the normal end, not a fault.
    """
    _end_through(timer, "active_s")
    deadline = timer.clock() + acceptance_s
    while not (done := complete()) and process.poll() is None and timer.clock() < deadline:
        sleep(0.5)
    timer.end("acceptance_s")
    exited = process.poll()
    if exited is None:
        terminate(process)
    reap(Path(plan["reap_cwd"]), tuple(plan["reap_patterns"]))
    timer.end("cleanup_s")
    return dict(returncode=exited, terminated=exited is None, verdicts_complete=done or complete())


def launch_chain(
    plan,
    *,
    seed,
    arm,
    bundle,
    workspace,
    source=WORKER_SOURCE,
    acceptance_s=ACCEPTANCE_S,
    env=None,
    spawn=_spawn_dora,
    launch=launch_client,
    stop=_stop_graph,
):
    """Run the prepared chain once and return (worker result, phase timing, graph record)."""
    _require(arm in ARMS, "invalid arm")
    _require(
        hashlib.sha256(source).hexdigest() == plan["candidate_sha256"],
        "worker source is not the prepared candidate",
    )
    _require(
        type(acceptance_s) in (int, float) and 0 < acceptance_s <= 300, "invalid acceptance bound"
    )
    config = json.loads(Path(plan["host_config"]).read_text())
    env = chain_env(plan, seed) if env is None else env
    timer, graph = PhaseTimer(), {}

    @contextmanager
    def service(evidence, output, source_hash):
        _require(source_hash == plan["candidate_sha256"], "admitted source is not the candidate")
        # startup is measured on the link's clock, not from worker admission
        timer.last = timer.clock()
        with TaskLink(
            plan["socket"],
            session_id=plan["session_id"],
            source_sha256=source_hash,
            token=config["token"],
            timeout_s=plan["timeout_s"],
            startup_timeout_s=plan["startup_timeout_s"],
        ) as link:
            process = spawn(Path(plan["launch_graph"]), Path(plan["run"]), env)
            graph["pid"] = process.pid
            try:
                link.accept(alive=lambda: process.poll() is None)
                with TaskSession(
                    evidence=evidence,
                    transport=_Timed(link, timer, graph),
                    output=output,
                    source_sha256=source_hash,
                    medicines=list(MED_NAMES),
                    max_calls=1000,
                ) as session:
                    yield session
            finally:
                # the link is still open here: a live host learns why before the graph stops
                link.__exit__(*sys.exc_info())
                try:
                    graph.update(
                        stop(
                            process,
                            plan,
                            timer,
                            acceptance_s=acceptance_s,
                            complete=lambda: verdicts_complete(plan, seed),
                        )
                    )
                except Exception as exc:  # must not replace the failure that led here
                    graph["stop_error"] = f"{type(exc).__name__}: {exc}"

    result = launch(
        source=source,
        workspace=workspace,
        controller=plan["controller"],
        bundle=bundle,
        manifest_sha256=digest(Path(bundle) / "manifest.json"),
        arm=arm,
        session_id=plan["session_id"],
        runtime=capture_runtime([Path(sys.base_prefix).resolve()]),
        hidden_roots=tuple(Path(p) for p in plan["hidden_roots"]) + (Path(plan["root"]),),
        timeout_s=plan["timeout_s"],
        startup_timeout_s=plan["startup_timeout_s"],
        service_factory=service,
    )
    # a launch refused before the graph started still yields four ordered phases
    _end_through(timer, "cleanup_s")
    return result, timer.timing(), graph


def run_chain(
    *,
    root,
    work,
    socket_dir,
    workspace,
    bundle,
    arm,
    seed,
    session_id,
    timeout_s=300,
    startup_timeout_s=480,
    source=WORKER_SOURCE,
    **hooks,
):
    """Prepare, launch and close one chain. A chain that cannot be prepared or closed
    raises; the batch command records that and it has no outcome file."""
    plan = prepare_chain(
        root=root,
        work=work,
        socket_dir=socket_dir,
        session_id=session_id,
        candidate_sha256=hashlib.sha256(source).hexdigest(),
        timeout_s=timeout_s,
        startup_timeout_s=startup_timeout_s,
        turn_epoch=1,
    )
    plan["root"] = str(Path(root).resolve())
    env = hooks.pop("env", None)
    env = chain_env(plan, seed) if env is None else env
    plan["sim_engine"] = env.get("AISLE_SIM_ENGINE", "genesis")
    result, timing, graph = launch_chain(
        plan,
        seed=seed,
        arm=arm,
        bundle=bundle,
        workspace=workspace,
        source=source,
        env=env,
        **hooks,
    )
    envelope = dict(
        startup_s=startup_timeout_s,
        active_s=timeout_s,
        acceptance_s=hooks.get("acceptance_s", ACCEPTANCE_S),
        cleanup_s=CLEANUP_S,
    )
    outcome = close_chain(plan, chain_id=session_id, seeds=[seed], timing=timing, envelope=envelope)
    record = dict(
        session_id=session_id,
        arm=arm,
        seed=seed,
        work=plan["work"],
        worker_ok=result.get("ok") is True,
        reached_task=graph.pop("first_event", False),
        worker_error=result.get("error"),
        graph=graph,
        timing=timing,
        classification=outcome["classification"],
        guard_traversal=outcome["guard_traversal"],
        policy_export=_export(plan, root),
        measured_sessions=0,
        provider_calls=0,
    )
    write_once(Path(plan["work"]) / "chain.json", json.dumps(record, sort_keys=True) + "\n")
    return record


def _export(plan, root):
    """Policy bundle for this chain's own traces; a failed export is recorded, not raised."""
    run = Path(plan["run"])
    try:
        git = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=root, timeout=30
        )
        manifest = dict(
            sim_engine=plan["sim_engine"],
            perception="L1",
            git_sha=git.stdout.strip(),
            exec_graph_hashes=[plan["launch_graph_sha256"]],
        )
        write_once(run / "manifest.json", json.dumps(manifest, sort_keys=True) + "\n")
        out = Path(plan["work"]) / "policy"
        export_policy(run, out)
        return dict(ok=True, manifest_sha256=digest(out / "manifest.json"))
    except Exception as exc:  # retained as part of the chain record
        return dict(ok=False, error=f"{type(exc).__name__}: {exc}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--out", required=True, help="fresh directory for all chains")
    parser.add_argument("--socket-dir", required=True, help="short caller-owned directory")
    parser.add_argument("--workspace-dir", required=True, help="fresh worker-visible directory")
    parser.add_argument("--bundle", required=True, help="exported policy evidence bundle")
    parser.add_argument("--seeds", required=True, help="comma-separated development seeds")
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--timeout-s", type=float, default=300)
    parser.add_argument("--startup-timeout-s", type=float, default=480)
    args = parser.parse_args(argv)
    records = []
    try:
        out, spaces = Path(args.out).absolute(), Path(args.workspace_dir).absolute()
        out.mkdir(parents=True, exist_ok=False)
        spaces.mkdir(parents=True, exist_ok=False)
        seeds = [int(seed) for seed in args.seeds.split(",")]
        halted = None
        for seed in seeds:
            for arm in args.arms.split(","):
                name = f"seed{seed}-{arm}"
                # one attempt per chain; a failure is retained and the batch goes on
                try:
                    records.append(
                        run_chain(
                            root=args.root,
                            work=out / name,
                            socket_dir=args.socket_dir,
                            workspace=spaces / name,
                            bundle=Path(args.bundle).resolve(strict=True),
                            arm=arm,
                            seed=seed,
                            session_id=name,
                            timeout_s=args.timeout_s,
                            startup_timeout_s=args.startup_timeout_s,
                        )
                    )
                except Exception as exc:
                    records.append(
                        dict(
                            session_id=name,
                            arm=arm,
                            seed=seed,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )
                print(json.dumps(records[-1], sort_keys=True), file=sys.stderr, flush=True)
                if records[-1].get("reached_task") is not True:
                    # A chain that never reached a task session failed for a reason the
                    # next one would repeat (graph, host or admission). Do not spend
                    # further simulator launches on it; the rest are not attempted.
                    halted = name
                    break
            if halted:
                break
        report = dict(
            ok=halted is None
            and all(
                r.get("guard_traversal", {}).get("guard_traversal_verified") is True
                and r.get("worker_ok") is True
                and r.get("policy_export", {}).get("ok") is True
                for r in records
            ),
            chains=records,
            halted_after=halted,
            measured_sessions=0,
            provider_calls=0,
        )
        write_once(out / "report.json", json.dumps(report, sort_keys=True) + "\n")
    except Exception as exc:
        report = dict(
            ok=False, error=str(exc), chains=records, measured_sessions=0, provider_calls=0
        )
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
