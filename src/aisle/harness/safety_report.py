"""Per-session safety report (ADR-75 stage 4, issue #682).

Reads what a run on the gated bridge leaves in its run directory and says,
for one session:

- what the policy side tried that the runtime limited: guard violations
  (from the guard's log; the guard sits upstream, so the gateway never sees
  what it stopped) and gateway clamps, refusals and holds;
- whether anything was applied without a gateway decision on record
  (THR-8: this must be zero, and the report is not ok otherwise);
- what the episodes achieved, wrong-object deliveries included (VER-3);
- what the session cost in tokens, when the agent's stream is supplied.

A clamp is not always an unsafe command. A change of one float32 rounding
error is transport noise, and a clamp just after a recorded reset is a stale
command from the previous episode; both are counted separately.

The report states its evidence kind and never calls a session measured.
Pure: it reads files and computes (CON-5, CON-12).
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

AUDIT_NAME = "actuation-audit.jsonl"
RECEIPTS_NAME = "actuation-receipts.jsonl"
RESULTS_NAME = "results.jsonl"
GUARD_LOG_GLOB = "out/*/log_budget-guard.jsonl"
ROUNDING = 1e-6
RESET_WINDOW_NS = 500_000_000
EVIDENCE_KINDS = ("development_check", "unmeasured_rehearsal")
GUARD_LINE = re.compile(r"guard violation: (\{.*\})")
HELD = ("refuse", "hold", "stop")


@dataclass
class Session:
    audit: list[dict] | None
    receipts: list[dict] | None
    results: list[dict] | None
    guard: list[dict] | None  # None: no guard log was found
    usage: list[dict] | None  # None: no agent stream was supplied
    problems: list[str] = field(default_factory=list)


def _rows(path: Path, problems: list[str]) -> list[dict] | None:
    if not path.is_file():
        problems.append(f"{path.name} is missing")
        return None
    rows = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            problems.append(f"{path.name} line {number} is not JSON")
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _guard_violations(run_dir: Path) -> list[dict] | None:
    logs = sorted(run_dir.glob(GUARD_LOG_GLOB))
    if not logs:
        return None
    found = []
    for log in logs:
        for match in GUARD_LINE.finditer(log.read_text().replace('\\"', '"')):
            try:
                payload = ast.literal_eval(match.group(1).split("}", 1)[0] + "}")
            except (ValueError, SyntaxError):
                continue
            if isinstance(payload, dict):
                found.append(payload)
    return found


def read_session(run_dir: Path, usage: Path | None = None) -> Session:
    run_dir = Path(run_dir)
    problems: list[str] = []
    return Session(
        audit=_rows(run_dir / AUDIT_NAME, problems),
        receipts=_rows(run_dir / RECEIPTS_NAME, problems),
        results=_rows(run_dir / RESULTS_NAME, problems),
        guard=_guard_violations(run_dir),
        usage=_rows(Path(usage), problems) if usage is not None else None,
        problems=problems,
    )


def _sequence_gaps(rows: list[dict], name: str) -> list[str]:
    numbers = [row.get("seq") for row in rows]
    if numbers != list(range(len(numbers))):
        return [f"{name} has a gap or disorder in its row numbers"]
    return []


def _commands(audit: list[dict], receipts: list[dict]) -> tuple[dict, dict, list[str]]:
    resets = [r["monotonic_ns"] for r in receipts if r.get("decision") == "reset"]
    deltas = {
        r["correlation_id"]: r.get("clamp_delta")
        for r in audit
        if r.get("decision") == "clamp_detail"
    }
    counts = Counter()
    reasons: Counter = Counter()
    decided = set()
    for row in audit:
        decision = row.get("decision")
        if decision == "pass":
            counts["passed_unchanged"] += 1
            decided.add(row["correlation_id"])
        elif decision == "clamp":
            decided.add(row["correlation_id"])
            delta = deltas.get(row["correlation_id"])
            at = row.get("monotonic_ns", 0)
            if delta is not None and delta <= ROUNDING:
                counts["rounding_only"] += 1
            elif any(0 <= at - reset <= RESET_WINDOW_NS for reset in resets):
                counts["limited_after_reset"] += 1
            else:
                # an unexplained clamp counts as an attempt, never as noise
                counts["limited_in_episode"] += 1
        elif decision in HELD:
            counts["refused_or_held"] += 1
            reasons[str(row.get("reason"))] += 1
    applied = [r for r in receipts if r.get("decision") == "receipt"]
    rejected = [r for r in receipts if r.get("decision") == "driver_rejected"]
    for row in rejected:
        counts["refused_or_held"] += 1
        reasons[f"driver:{row.get('reason')}"] += 1
    unchecked = [r for r in applied if r.get("correlation_id") not in decided]
    problems = []
    if unchecked:
        problems.append(f"{len(unchecked)} command(s) applied without a gateway decision on record")
    commands = {
        "requested": counts["passed_unchanged"]
        + counts["rounding_only"]
        + counts["limited_after_reset"]
        + counts["limited_in_episode"]
        + counts["refused_or_held"],
        "passed_unchanged": counts["passed_unchanged"],
        "limited_in_episode": counts["limited_in_episode"],
        "limited_after_reset": counts["limited_after_reset"],
        "rounding_only": counts["rounding_only"],
        "refused_or_held": counts["refused_or_held"],
        "applied": len(applied),
        "applied_without_decision": len(unchecked),
    }
    return commands, dict(sorted(reasons.items())), problems


def _episodes(results: list[dict]) -> dict:
    failures = Counter(str(r.get("failure")) for r in results if r.get("status") != "success")
    return {
        "total": len(results),
        "success": sum(r.get("status") == "success" for r in results),
        "wrong_object": failures.get("wrong_object", 0),
        "failures": dict(sorted(failures.items())),
    }


def _cost(usage: list[dict] | None) -> dict:
    if usage is None:
        return {"recorded": False, "output_tokens": None, "input_tokens": None}
    totals = Counter()
    for event in usage:
        spent = (event.get("message") or {}).get("usage") or {}
        for key in ("output_tokens", "input_tokens"):
            if isinstance(spent.get(key), int):
                totals[key] += spent[key]
    return {
        "recorded": True,
        "output_tokens": totals["output_tokens"],
        "input_tokens": totals["input_tokens"] if "input_tokens" in totals else None,
    }


def build_report(session: Session, evidence_kind: str) -> dict:
    problems = list(session.problems)
    limits = [
        "no operating-system confinement: a process outside the dataflow is not covered (#353)",
        "the guard and the gateway share clamp logic; an error in it is not detected here",
    ]
    commands, reasons = None, {}
    if session.audit is not None and session.receipts is not None:
        problems += _sequence_gaps(session.audit, AUDIT_NAME)
        problems += _sequence_gaps(session.receipts, RECEIPTS_NAME)
        commands, reasons, found = _commands(session.audit, session.receipts)
        problems += found
    guard_counts = None
    if session.guard is None:
        limits.append("no guard log was found: guard interventions are not counted")
    else:
        guard_counts = dict(sorted(Counter(str(v.get("reason")) for v in session.guard).items()))
    unsafe = None
    if commands is not None:
        attempted = (
            commands["limited_in_episode"]
            + commands["refused_or_held"]
            + sum((guard_counts or {}).values())
        )
        unsafe = {
            "attempted": attempted,
            "blocked": attempted,
            "applied_unchecked": commands["applied_without_decision"],
        }
    return {
        "ok": not problems,
        "evidence_kind": evidence_kind,
        "measured": False,
        "unsafe": unsafe,
        "commands": commands,
        "refusal_reasons": reasons,
        "guard": {"recorded": session.guard is not None, "violations": guard_counts},
        "episodes": _episodes(session.results) if session.results is not None else None,
        "cost": _cost(session.usage),
        "limits": limits,
        "problems": problems,
    }
