"""Controller-side preparation and closing of one P3 chain.

Preparation builds everything a launch needs and launches nothing: a private work
tree, a fresh host token, a verified stage, and a capture-bound launch graph.
Closing turns the files a finished (or dead) chain left behind into one private
outcome. The step in between, starting the graph and the worker, is deliberately
not in this module yet (ADR-p3-chain-runner).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path

import yaml

from aisle.harness.execution_capture import verify_capture
from aisle.harness.p3_chain_outcome import PHASES, chain_outcome, load_chain
from aisle.harness.p3_dora_host import _startup, _timeout, source_hashes
from aisle.harness.p3_graph_stage import stage_graph, verify_stage
from aisle.harness.p3_guard_traversal import guard_traversal
from aisle.harness.p3_task_boundary import _identifier, _require
from aisle.harness.rollout import instrumented_graph

GUARD = frozenset({"budget-guard/joint_cmd_safe", "budget-guard/gripper_cmd_safe"})
EXECUTOR = "ik-trajectory"
RECORDER = "trace-recorder"


_ENV_LOCK = threading.Lock()
# instrumented_graph reads these from the process environment. They are pinned for
# the one call so the launch graph cannot depend on the controller's shell.
PINNED_ENV = {"AISLE_EXECUTION_CAPTURE": "1", "AISLE_FRAME_CAPTURE_PERIOD_S": "0"}


@contextlib.contextmanager
def _pinned_env():
    with _ENV_LOCK:
        previous = {name: os.environ.get(name) for name in PINNED_ENV}
        os.environ.update(PINNED_ENV)
        try:
            yield
        finally:
            for name, value in previous.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def _edges(graph):
    return {
        node["id"]: sorted(
            edge["source"] if isinstance(edge, dict) else edge
            for edge in (node.get("inputs") or {}).values()
        )
        for node in graph["nodes"]
    }


def _write_private(path, raw):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(raw)


def _reap_patterns(graph):
    """One distinctive program path per node, so cleanup never depends on a fixed list."""
    patterns = set()
    for node in graph["nodes"]:
        program = str(node.get("path") or "")
        tail = "/".join(Path(program).parts[-2:]) if program.endswith(".py") else ""
        _require(len(tail) > 8, "launch graph node has no reapable program: " + str(node["id"]))
        patterns.add(tail)
    return sorted(patterns)


def prepare_chain(
    *,
    root,
    work,
    socket_dir,
    session_id,
    candidate_sha256,
    timeout_s,
    startup_timeout_s,
    turn_epoch,
    token_factory=secrets.token_hex,
):
    """Create the private tree, stage and launch graph for one chain. Launches nothing."""
    _require(_identifier(session_id), "invalid session identity")
    _require(
        type(candidate_sha256) is str and re.fullmatch("[0-9a-f]{64}", candidate_sha256),
        "invalid candidate identity",
    )
    _timeout(timeout_s)
    _startup(startup_timeout_s)
    _require(type(turn_epoch) is int and turn_epoch >= 0, "invalid turn epoch")
    root, work, socket_dir = (Path(p).absolute() for p in (root, work, socket_dir))
    _require(
        work.resolve() == work and not work.exists() and not work.is_symlink(),
        "chain work directory must be a fresh canonical path",
    )
    _require(
        socket_dir.is_dir()
        and socket_dir.resolve() == socket_dir
        and socket_dir.stat().st_uid == os.geteuid()
        and not socket_dir.stat().st_mode & 0o022
        and not socket_dir.is_relative_to(work)
        and not work.is_relative_to(socket_dir),
        "socket directory must be caller-owned, not group/world writable, outside the work tree",
    )
    socket = socket_dir / (session_id + ".s")
    _require(
        len(str(socket).encode()) <= 100 and not socket.exists(), "host socket path is unusable"
    )
    token = token_factory(32)
    _require(type(token) is str and re.fullmatch("[0-9a-f]{64}", token), "invalid host token")
    work.mkdir(mode=0o700)
    try:
        # The worker launcher creates the controller directory itself and refuses an
        # existing one, so only its path is reserved here.
        controller, run = work / "controller", work / "run"
        run.mkdir(mode=0o700)
        raw = json.dumps(
            dict(
                version=2,
                session_id=session_id,
                source_sha256=candidate_sha256,
                token=token,
                socket=str(socket),
                timeout_s=timeout_s,
                startup_timeout_s=startup_timeout_s,
                turn_epoch=turn_epoch,
                source_hashes=source_hashes(),
                output=str(controller / "host-result.json"),
            ),
            sort_keys=True,
        ).encode()
        host_config = work / "host-config.json"
        _write_private(host_config, raw)
        stage = work / "stage"
        report = stage_graph(
            root=root,
            output=stage,
            config=host_config,
            config_sha256=hashlib.sha256(raw).hexdigest(),
        )
        _require(report["ok"] is True, "staged graph did not validate")
        verify_stage(root=root, output=stage, report_sha256=report["report_sha256"])
        with _pinned_env():
            launch_graph = instrumented_graph(stage / "graph.yaml", root, run)
        launch_raw = launch_graph.read_bytes()
        graph = yaml.safe_load(launch_raw)
        staged = _edges(yaml.safe_load((stage / "graph.yaml").read_text()))
        launched = _edges(graph)
        # The stage validation covers the launch graph only if instrumentation added
        # the recorder and nothing else: same nodes, same input edges, no consumer of it.
        _require(
            {k: v for k, v in launched.items() if k != RECORDER} == staged
            and RECORDER in launched
            and not any(e.startswith(RECORDER + "/") for v in launched.values() for e in v),
            "instrumentation changed the validated topology",
        )
        bound = [
            n["id"]
            for n in graph["nodes"]
            if "AISLE_EXECUTION_CAPTURE_CONFIG" in (n.get("env") or {})
        ]
        _require(bound == [EXECUTOR], "execution capture is not bound to the executor alone")
        patterns = _reap_patterns(graph)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return dict(
        version=1,
        session_id=session_id,
        candidate_sha256=candidate_sha256,
        work=str(work),
        socket=str(socket),
        host_config=str(host_config),
        stage=str(stage),
        stage_report=report,
        stage_verified=True,
        run=str(run),
        launch_graph=str(launch_graph),
        launch_graph_sha256=hashlib.sha256(launch_raw).hexdigest(),
        reap_cwd=str(run),
        traces=str(run / "traces"),
        results=str(run / "episodes.jsonl"),
        controller=str(controller),
        host_result=str(controller / "host-result.json"),
        session_summary=str(controller / "task/summary.json"),
        worker_result=str(controller / "result.json"),
        reap_patterns=patterns,
        hidden_roots=[str(work), str(socket_dir)],
        timeout_s=timeout_s,
        startup_timeout_s=startup_timeout_s,
        turn_epoch=turn_epoch,
        launched=False,
        runtime_admitted=False,
        measured_sessions=0,
        provider_calls=0,
    )


class PhaseTimer:
    """Four separated phases, each ended exactly once and in order."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.spans = clock, {}
        self.last = clock()

    def end(self, phase):
        _require(
            len(self.spans) < len(PHASES) and phase == PHASES[len(self.spans)],
            "chain phase ended out of order: " + str(phase),
        )
        now = self.clock()
        _require(
            type(now) in (int, float) and math.isfinite(now) and now >= self.last,
            "chain phase clock went backwards",
        )
        self.spans[phase], self.last = now - self.last, now

    def timing(self):
        _require(len(self.spans) == len(PHASES), "incomplete chain phase timing")
        return dict(self.spans)


def _records(path):
    """Private verdict rows written by the rollout client; an absent file is no verdicts."""
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    try:
        for line in path.read_text().splitlines():
            row = json.loads(line)
            _require(isinstance(row, dict), "invalid private verdict record")
            rows.append(row)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("unreadable private verdict records") from exc
    return rows


def _traversal(plan):
    """Guard traversal from this chain's own capture, traces and stage validation."""
    try:
        raw = Path(plan["launch_graph"]).read_bytes()
        _require(
            hashlib.sha256(raw).hexdigest() == plan["launch_graph_sha256"],
            "launch graph changed after preparation",
        )
        launch = yaml.safe_load(raw)
        node = next(n for n in launch["nodes"] if n["id"] == EXECUTOR)
        config = json.loads(node["env"]["AISLE_EXECUTION_CAPTURE_CONFIG"])
        traces = Path(plan["traces"])
        journal = verify_capture(
            traces / f"executions/{EXECUTOR}.jsonl", traces, config, guard_endpoints=GUARD
        )
        validation = json.loads((Path(plan["stage"]) / "validation.json").read_text())
        return guard_traversal(journal, traces, guard_endpoints=GUARD, static_validation=validation)
    except Exception as exc:  # any unreadable evidence is retained as unverified
        return dict(
            evidence_consistent=False,
            guard_traversal_verified=False,
            physical_completion="unknown",
            error=f"{type(exc).__name__}: {exc}",
        )


def trace_gaps(traces, *, listed=8):
    """Streams whose recorded sequence numbers skip, keyed by endpoint; a diagnostic only.

    A producer numbers its messages per environment, so a number missing between
    the first and last recorded ones is a row that never reached the recorder.
    Each stream reports its first affected environment: up to `listed` missing
    numbers and their count. An unreadable file is reported, never raised.
    """
    import pyarrow as pa

    report = {}
    for source in sorted(Path(traces).glob("*.arrow")):
        endpoint = source.stem.replace("__", "/")
        try:
            _require(source.stat().st_size <= 512 * 1024 * 1024, "oversized trace source")
            with pa.memory_map(str(source), "r") as stream:
                table = pa.ipc.open_stream(stream).read_all().select(["env_id", "seq"])
            seen = {}
            columns = (table.column(n).to_pylist() for n in ("env_id", "seq"))
            for env_id, seq in zip(*columns, strict=True):
                seen.setdefault(env_id, set()).add(seq)
            for env_id, seqs in sorted(seen.items()):
                count = max(seqs) - min(seqs) + 1 - len(seqs)
                if count:
                    missing = [n for n in range(min(seqs), max(seqs)) if n not in seqs]
                    report[endpoint] = dict(
                        env_id=env_id,
                        missing=missing[:listed],
                        missing_count=count,
                    )
                    break
        except Exception as exc:
            report[endpoint] = dict(error=f"{type(exc).__name__}: {exc}")
    return report


def close_chain(plan, *, chain_id, seeds, timing, envelope):
    """Build and retain the private outcome of one chain from what is on disk."""
    stored = Path(plan["work"]) / "outcome.json"
    _require(not stored.exists(), "chain is already closed")
    record = load_chain(
        chain_id=chain_id,
        host_result=plan["host_result"],
        session_summary=plan["session_summary"],
        worker_result=plan["worker_result"],
        seeds=seeds,
        records=_records(plan["results"]),
        timing=timing,
    )
    outcome = chain_outcome(
        candidate_sha256=plan["candidate_sha256"], chain=record, envelope=envelope
    )
    outcome = dict(
        outcome,
        guard_traversal=_traversal(plan),
        trace_gaps=trace_gaps(plan["traces"]),
        measured_sessions=0,
        provider_calls=0,
    )
    partial = stored.with_name("outcome.json.partial")
    partial.unlink(missing_ok=True)
    _write_private(partial, json.dumps(outcome, sort_keys=True).encode())
    partial.rename(stored)
    return outcome
