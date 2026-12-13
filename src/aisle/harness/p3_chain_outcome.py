"""Controller-private P3 chain outcome; a participant return is never physical success."""

from __future__ import annotations

import json
import math
from pathlib import Path

from aisle.harness.p3_task_boundary import _identifier, _require
from aisle.harness.rollout import t4_chain_completion

PHASES = ("startup_s", "active_s", "acceptance_s", "cleanup_s")
NORMAL_TERMINATIONS = frozenset({"coordinator_closed", "cleanup_acknowledged"})
MISSING = {"receipt": "missing"}
MAX_RECEIPT = 1 << 20
# A healthy simulator answers a waiting `next` with at least a tick every simulated
# second, a few wall seconds; a call open longer than this was not the worker's doing.
WORKER_STALL_S = 60.0
# The link and the supervisor start the active clock a moment apart.
ACTIVE_LIMIT_REACHED = 0.99


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _timing(timing, envelope):
    """Each phase is charged to its own limit; slack in one never pays for another."""
    for name, value in (("timing", timing), ("envelope", envelope)):
        _require(
            isinstance(value, dict)
            and set(value) == set(PHASES)
            and all(_seconds(value[phase]) for phase in PHASES),
            f"invalid chain {name}: four separated non-negative phases are required",
        )
    return next((phase for phase in PHASES if timing[phase] > envelope[phase]), None)


def _participant(candidate, chain):
    """First reason the participant side did not complete normally, else None."""
    host, summary, worker = chain["host_receipt"], chain["session_summary"], chain["worker"]
    missing = None
    for name, part in (("host", host), ("session", summary), ("worker", worker)):
        _require(isinstance(part, dict), f"invalid chain {name} record")
        if part == MISSING:
            # A killed process leaves no receipt. That is an exclusion to retain; every
            # receipt that does exist is still held to the candidate identity.
            missing = missing or f"{name}: receipt missing"
            continue
        _require(part.get("source_sha256") == candidate, f"{name} candidate identity differs")
    if missing is not None:
        return missing
    if (
        host.get("ok") is not True
        or host.get("input_exhausted") is not True
        or type(host.get("termination")) is not str
        or host["termination"] not in NORMAL_TERMINATIONS
    ):
        return "host: " + str(host.get("error") or host.get("termination") or "incomplete")
    if summary.get("ok") is not True or summary.get("input_exhausted") is not True:
        return "session: " + str(summary.get("error") or "incomplete")
    if (
        worker.get("ok") is not True
        or type(worker.get("exit_code")) is not int
        or worker["exit_code"] != 0
    ):
        return "worker: " + str(worker.get("error") or f"exit {worker.get('exit_code')}")
    return None


def _worker_stalled(chain, envelope):
    """True when the chain ran out its active limit while the controller owed the worker nothing.

    Judged from controller-owned records only, never from error text. The active
    phase must have reached its limit, and all three receipts must exist. The
    session summary names the call left open at the end and how long it had
    waited. No open call means the worker stopped asking. A call open only
    briefly means the controller was still answering and the worker used up the
    limit without finishing. A call open longer means the controller side went
    quiet, which stays an exclusion, as does a summary written before the field
    existed. A simulator that goes quiet only in the last WORKER_STALL_S of the
    limit cannot be told apart and counts against the worker.
    """
    summary = chain["session_summary"]
    if (
        MISSING in (chain["host_receipt"], summary, chain["worker"])
        or chain["worker"].get("ok") is True
        or chain["timing"]["active_s"] < ACTIVE_LIMIT_REACHED * envelope["active_s"]
        or "open_call" not in summary
    ):
        return False
    waiting = summary["open_call"]
    if waiting is None:
        return True
    waited = waiting.get("waited_s") if isinstance(waiting, dict) else None
    return _seconds(waited) and waited < WORKER_STALL_S


def _receipt(path, name):
    """One retained JSON object, or the MISSING marker when the file was never written."""
    path = Path(path)
    if not path.is_file():
        _require(not path.exists() and not path.is_symlink(), f"{name} receipt is not a file")
        return dict(MISSING)

    def unique(pairs):
        keys = [key for key, _ in pairs]
        _require(len(keys) == len(set(keys)), f"{name} receipt repeats a key")
        return dict(pairs)

    try:
        _require(path.stat().st_size <= MAX_RECEIPT, f"{name} receipt exceeds budget")
        value = json.loads(path.read_text(), object_pairs_hook=unique)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"unreadable {name} receipt") from exc
    _require(isinstance(value, dict) and value != MISSING, f"invalid {name} receipt")
    return value


def load_chain(*, chain_id, host_result, session_summary, worker_result, seeds, records, timing):
    """Assemble one chain record from the receipt files the controller retained.

    `worker_result` is the confined-run result: its `client.returncode` is the exit
    the supervisor observed. Seeds, private records and timing are the controller's.
    """
    worker = _receipt(worker_result, "worker")
    if worker != MISSING:
        client = worker.get("client")
        client = client if isinstance(client, dict) else {}
        worker = dict(
            ok=worker.get("ok") is True and client.get("ok") is True,
            source_sha256=worker.get("source_sha256"),
            exit_code=client.get("returncode"),
            error=worker.get("error") or client.get("error"),
        )
    return dict(
        chain_id=chain_id,
        host_receipt=_receipt(host_result, "host"),
        session_summary=_receipt(session_summary, "session"),
        worker=worker,
        seeds=seeds,
        records=records,
        timing=timing,
    )


def chain_outcome(*, candidate_sha256, chain, envelope):
    """Classify one private acceptance chain from retained records only."""
    _require(
        type(candidate_sha256) is str and len(candidate_sha256) == 64, "invalid candidate identity"
    )
    _require(
        isinstance(chain, dict)
        and set(chain)
        == {"chain_id", "host_receipt", "session_summary", "worker", "seeds", "records", "timing"}
        and _identifier(chain["chain_id"]),
        "invalid chain record",
    )
    exclusion = _participant(candidate_sha256, chain)
    overrun = _timing(chain["timing"], envelope)
    stalled = _worker_stalled(chain, envelope)
    if exclusion is None and overrun is not None:
        exclusion = "deadline:" + overrun
    _require(
        isinstance(chain["records"], list)
        and isinstance(chain["seeds"], list)
        and chain["seeds"]
        and all(type(seed) is int for seed in chain["seeds"]),
        "invalid chain private records",
    )
    completion = t4_chain_completion(chain["records"], chain["seeds"])
    verdicts = [r.get("status") for r in chain["records"] if isinstance(r, dict)]
    success = completion["ok"] and all(status == "success" for status in verdicts)
    # A measured physical failure outranks a participant failure: a worker controls
    # its own exit, and must not be able to turn a failed chain into an exclusion.
    if completion["ok"] and not success:
        classification = "physical_failure"
    elif exclusion is not None:
        classification = "participant_failure" if stalled else "infrastructure_exclusion"
    elif not completion["ok"]:
        classification = "chain_incomplete"
    else:
        classification = "success"
    return dict(
        chain_id=chain["chain_id"],
        participant_ok=exclusion is None,
        exclusion=exclusion,
        worker_stalled=stalled,
        chain_complete=completion["ok"],
        completion=completion,
        verdicts=verdicts,
        physical_success=success,
        classification=classification,
        timing=dict(chain["timing"]),
    )


def session_outcome(*, candidate_sha256, chains, envelope):
    """Bind one candidate across every chain; retain each failure and exclusion."""
    _require(isinstance(chains, list) and chains, "at least one assigned chain is required")
    rows = [
        chain_outcome(candidate_sha256=candidate_sha256, chain=chain, envelope=envelope)
        for chain in chains
    ]
    _require(len({row["chain_id"] for row in rows}) == len(rows), "duplicate chain identity")
    return dict(
        version=1,
        ok=all(row["classification"] == "success" for row in rows),
        candidate_sha256=candidate_sha256,
        envelope=dict(envelope),
        chains=rows,
        measured_sessions=0,
        provider_calls=0,
    )


def public_view(outcome):
    """What may leave the controller: identity and count, nothing verdict-dependent."""
    return dict(
        version=outcome["version"],
        candidate_sha256=outcome["candidate_sha256"],
        chains_closed=len(outcome["chains"]),
    )
