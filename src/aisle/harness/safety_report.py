"""Per-session safety report (ADR-75 stage 4, issue #682).

Reads what one run on the gated bridge leaves in its run directory and says:

- how often the runtime intervened: guard violations (from the guard's log;
  the guard sits upstream, so the gateway never sees what it limited),
  gateway commands limited (applied in a safe form) and gateway commands
  withheld (refused, held or stopped; the arm held position);
- what became of every request that arrived: decided by the gateway, or not
  forwarded by the bridge (dropped while the arm settled after a reset,
  read on the turn that shut the bridge down, or never read because a newer
  command or a reset took its turn);
- whether the records are complete and consistent (THR-8), including
  whether they cover every episode that has a result
  (`report_completeness`);
- what the episodes achieved, wrong-object deliveries included (VER-3);
- what the session cost in tokens, when the agent's stream is supplied.

What the numbers are not. An intervention is not proof of an unsafe intent:
a stale stamp or a malformed message is withheld too. Guard violations are
counted per joint and limit, gateway interventions per command, so the two
are reported side by side and never added. A gateway clamp of one float32
rounding error is transport noise, and a clamp just after a recorded reset
is usually a stale command from the previous episode; both are listed
separately and neither is hidden.

Commands the bridge drops while the arm settles after a reset are checked by
the gateway and not released; they are counted apart from the decisions on
applied commands. The guard has already counted those commands, so the first
target the simulator receives after the settle can be several rate
allowances from home. Each such step is listed with its size. One inside an
episode fails the report.

The consistency check compares two files written by one process. It
detects damaged or mixed records. It cannot detect a command that went
around the gateway, because such a command leaves no receipt.

A relaunched bridge appends to the same files. Every row names its launch;
row numbers, time stamps, arrival numbers and correlation ids are read per
launch, and the counts are summed over the launches.

The report states its evidence kind. Only the kind `pilot`, which the runner of
a declared pilot uses, is a measurement; the others are never called one.
Pure: it reads files and computes (CON-5, CON-12).
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from aisle.harness import report_completeness

AUDIT_NAME = "actuation-audit.jsonl"
RECEIPTS_NAME = "actuation-receipts.jsonl"
# `harness rollout` writes episodes.jsonl; a graph launched directly by the
# graph tests writes results.jsonl. Both are read, the first one preferred.
RESULTS_NAME = "episodes.jsonl"
LEGACY_RESULTS_NAME = "results.jsonl"
MANIFEST_NAME = "manifest.json"
GUARD_LOG_GLOB = "out/*/log_budget-guard.jsonl"
ROUNDING = 1e-6
RESET_WINDOW_NS = 500_000_000
EVIDENCE_KINDS = ("development_check", "unmeasured_rehearsal", "pilot")
GUARD_MARK = "guard violation:"
GUARD_REASON = re.compile(r"'reason': '(\w+)'")
GUARD_WHERE = re.compile(r"'(joint|axis)': '?(\w+)")
WITHHELD = ("refuse", "hold", "stop")
ARRIVAL_IN_SOURCE = re.compile(r"#(\d+)$")
SESSION_ENDING = ("controller_teardown", "audit_sink_failure")
USAGE_INPUT_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass
class Session:
    audit: list[dict] | None
    receipts: list[dict] | None
    results: list[dict] | None
    # (reason, reason and joint) per violation; None: no guard log was found
    guard: list[tuple[str, str]] | None
    usage: list[dict] | None  # None: no agent stream was supplied
    problems: list[str] = field(default_factory=list)
    results_name: str | None = None  # the outcome file that was read
    plan: list[int] | None = None  # the planned seeds, from the runner's manifest


def _lines(path: Path, problems: list[str]) -> list[str] | None:
    if not path.is_file():
        problems.append(f"{path.name} is missing")
        return None
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as bad:
        problems.append(f"{path.name} cannot be read: {type(bad).__name__}")
        return None


def _rows(path: Path, problems: list[str]) -> list[dict] | None:
    lines = _lines(path, problems)
    if lines is None:
        return None
    rows = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            problems.append(f"{path.name} line {number} is not a JSON object")
            continue
        rows.append(row)
    return rows


def _guard_violations(
    run_dir: Path, problems: list[str], launches: int
) -> list[tuple[str, str]] | None:
    logs = sorted(run_dir.glob(GUARD_LOG_GLOB))
    if not logs:
        return None
    if len(logs) > max(1, launches):  # a relaunched bridge has a directory per launch
        problems.append(f"{len(logs)} dataflow log directories: the session is ambiguous")
    violations = []
    for log in logs:
        for line in _lines(log, problems) or []:
            if GUARD_MARK not in line:
                continue
            try:
                text = str(json.loads(line).get("msg", line))
            except (ValueError, AttributeError):
                text = line
            payload = text.split(GUARD_MARK, 1)[1].strip()
            reason = None
            place = GUARD_WHERE.search(payload)
            try:
                parsed = ast.literal_eval(payload)
                reason = parsed.get("reason") if isinstance(parsed, dict) else None
            except (ValueError, SyntaxError):
                found = GUARD_REASON.search(payload)
                reason = found.group(1) if found else None
            if reason is None:
                problems.append(f"{log.name}: a guard violation line could not be read")
            else:
                where = " ".join(place.groups()) if place else "no joint"
                violations.append((str(reason), f"{reason}, {where}"))
    return violations


def _results(run_dir: Path, problems: list[str]) -> tuple[list[dict] | None, str | None]:
    """The episode outcomes and the file they came from. A directory that
    holds both names must hold the same rows in both."""
    found = [name for name in (RESULTS_NAME, LEGACY_RESULTS_NAME) if (run_dir / name).is_file()]
    if not found:
        problems.append(f"{RESULTS_NAME} is missing (and no {LEGACY_RESULTS_NAME})")
        return None, None
    rows = _rows(run_dir / found[0], problems)
    if len(found) == 2 and rows != _rows(run_dir / found[1], problems):
        problems.append(f"{RESULTS_NAME} and {LEGACY_RESULTS_NAME} differ")
    return rows, found[0]


def _plan(run_dir: Path, problems: list[str]) -> list[int] | None:
    """The planned seeds from the runner's manifest.json, when there is one.
    A graph test writes none; a manifest that names no plan is a problem."""
    path = run_dir / MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text())
    except (OSError, ValueError):
        manifest = None
    seeds = report_completeness.planned_seeds(manifest)
    if seeds is None:
        problems.append(f"{MANIFEST_NAME} does not name the seed of each planned episode")
    return seeds


def read_session(run_dir: Path, usage: Path | None = None) -> Session:
    run_dir = Path(run_dir)
    problems: list[str] = []
    audit = _rows(run_dir / AUDIT_NAME, problems)
    receipts = _rows(run_dir / RECEIPTS_NAME, problems)
    results, results_name = _results(run_dir, problems)
    return Session(
        audit=audit,
        receipts=receipts,
        results=results,
        guard=_guard_violations(run_dir, problems, len(_launches(audit or []))),
        usage=_rows(Path(usage), problems) if usage is not None else None,
        problems=problems,
        results_name=results_name,
        plan=_plan(run_dir, problems),
    )


def _launches(rows: list[dict]) -> dict:
    grouped: dict = {}
    for row in rows:
        grouped.setdefault(row.get("launch"), []).append(row)
    return grouped


def _command(row: dict) -> tuple:
    """Correlation ids restart with the bridge process."""
    return row.get("launch"), row.get("correlation_id")


def _requests(row: dict) -> list[dict]:
    """The requests one receipts row stands for: a folded bridge command
    carries two, and names each."""
    carried = row.get("requests")
    if isinstance(carried, list) and carried:
        return [r for r in carried if isinstance(r, dict)]
    return [row]


def _commands(row: dict) -> list[tuple]:
    return [(row.get("launch"), r.get("correlation_id")) for r in _requests(row)]


def _record_problems(audit: list[dict], receipts: list[dict]) -> list[str]:
    problems = []
    for name, rows in ((AUDIT_NAME, audit), (RECEIPTS_NAME, receipts)):
        launches = _launches(rows)
        if None in launches:
            problems.append(f"{name} has rows without a launch identity")
        for launch, mine in launches.items():
            if [row.get("seq") for row in mine] != list(range(len(mine))):
                problems.append(
                    f"{name} row numbers of launch {launch} are not 0..n-1 "
                    "(rows lost, or two runs in one file)"
                )
            elif launch is not None and mine[0].get("decision") != "launch":
                problems.append(f"{name} launch {launch} does not open with a launch row")
    if set(_launches(audit)) != set(_launches(receipts)):
        problems.append(f"{AUDIT_NAME} and {RECEIPTS_NAME} do not hold the same launches")
    if not any(r.get("decision") == "reset" for r in receipts):
        problems.append(f"{RECEIPTS_NAME} has no reset row: the bridge never started an episode")
    for launch, mine in _launches(audit).items():
        environments = {r.get("environment_id") for r in mine if r.get("environment_id")}
        if len(environments) > 1:
            problems.append(
                f"{AUDIT_NAME} launch {launch} holds {len(environments)} environments, expected one"
            )
    return problems


def _gateway(audit: list[dict], receipts: list[dict]) -> tuple[dict, list[str]]:
    problems = []
    resets = [
        (r.get("launch"), r.get("monotonic_ns", 0))
        for r in receipts
        if r.get("decision") == "reset"
    ]
    released = {_command(r): r for r in audit if r.get("decision") == "released"}
    settling = {_command(r) for r in audit if r.get("decision") == "unforwarded"}
    dropped = {
        (r.get("launch"), r.get("arrival"))
        for r in receipts
        if r.get("decision") == "not_forwarded" and r.get("reason") == "reset_settling"
    }
    counts: Counter = Counter()
    reasons: Counter = Counter()
    decided: set = set()
    for row in audit:
        decision, key = row.get("decision"), _command(row)
        tag = ARRIVAL_IN_SOURCE.search(str(row.get("source", "")))
        ending = decision == "stop" or row.get("reason") in SESSION_ENDING
        if decision == "stop" and row.get("correlation_id") is None:
            # the driver side could not write a receipts row: no request
            counts["stops"] += 1
            counts["record_failures"] += 1
        elif (decision in ("pass", "clamp") and key in settling) or (
            decision in WITHHELD
            and not ending
            and tag
            and (row.get("launch"), int(tag.group(1))) in dropped
        ):
            # the bridge dropped this command whatever the gateway decided
            counts["checked_while_settling"] += 1
        elif decision == "pass":
            counts["passed_unchanged"] += 1
            decided.add(key)
        elif decision == "clamp":
            decided.add(key)
            delta = released.get(key, {}).get("clamp_delta")
            at = row.get("monotonic_ns", 0)
            if not isinstance(delta, (int, float)):
                problems.append(f"clamp {key[1]} has no recorded size")
                counts["limited"] += 1
            elif delta <= ROUNDING:
                counts["rounding_only"] += 1
            elif any(
                launch == key[0] and 0 <= at - reset <= RESET_WINDOW_NS for launch, reset in resets
            ):
                counts["limited_after_reset"] += 1
            else:
                counts["limited"] += 1
        elif decision in WITHHELD:
            counts["withheld"] += 1
            reasons[str(row.get("reason"))] += 1
            if decision == "stop" or row.get("reason") in SESSION_ENDING:
                counts["stops"] += 1
    arrivals = [
        (r.get("launch"), r.get("arrival")) for r in audit if r.get("decision") == "arrival"
    ]
    arrived = set(arrivals)
    if len(arrived) != len(arrivals) or not all(isinstance(a, int) for _, a in arrivals):
        problems.append(f"{AUDIT_NAME} arrival numbers are missing or repeated")
    closed = {
        (row.get("launch"), r.get("arrival"))
        for row in receipts
        for r in _requests(row)
        if "arrival" in r
    }
    for row in audit:
        tagged = ARRIVAL_IN_SOURCE.search(str(row.get("source", "")))
        if tagged and row.get("decision") in WITHHELD:
            closed.add((row.get("launch"), int(tagged.group(1))))
    not_forwarded = Counter(
        str(r.get("reason")) for r in receipts if r.get("decision") == "not_forwarded"
    )
    if not arrived:
        problems.append(f"{AUDIT_NAME} holds no arrival row (not written by this gated bridge)")
    elif arrived - closed:
        problems.append(f"{len(arrived - closed)} request(s) arrived with no recorded outcome")
    admitted = [r for r in receipts if r.get("decision") == "receipt"]
    # one receipt is one command the bridge applied; a folded one carries
    # two requests, so requests and commands are counted apart
    applied = [key for r in admitted for key in _commands(r)]
    rejected = [r for r in receipts if r.get("decision") == "driver_rejected"]
    unchecked = [key for key in applied if key not in decided]
    unreceipted = decided - set(applied) - {key for r in rejected for key in _commands(r)}
    # THR-8: both sides hash the channel and the value handed to the bridge
    unmatched = sum(
        not r.get("payload_hash")
        or any(
            r["payload_hash"] != released.get(key, {}).get("payload_hash") for key in _commands(r)
        )
        for r in admitted
    )
    if unmatched:
        problems.append(
            f"{unmatched} receipt(s) whose payload hash is missing or differs from the gateway's"
        )
    if len(applied) != len(set(applied)):
        problems.append("a command has more than one receipt")
    if unchecked:
        problems.append(f"{len(unchecked)} receipt(s) without a gateway decision on record")
    if unreceipted and not counts["stops"]:
        problems.append(f"{len(unreceipted)} gateway decision(s) without a receipt")
    if rejected:
        problems.append(f"the driver side rejected {len(rejected)} signed command(s)")
    steps = [r for r in receipts if r.get("decision") == "step_over_allowance"]
    step_reasons = Counter(str(r.get("reason")) for r in steps)
    elsewhere = len(steps) - step_reasons.get("after_reset", 0)
    if elsewhere:
        problems.append(
            f"{elsewhere} applied step(s) of more than one rate allowance outside a reset"
        )
    if counts["record_failures"]:
        problems.append("a receipts row could not be written: the receipts file is incomplete")
    if counts["stops"]:
        problems.append("the gateway stopped the session (teardown or audit failure)")
    if not decided and not counts["withheld"]:
        problems.append(f"{AUDIT_NAME} holds no gateway decision")
    keys = ("passed_unchanged", "rounding_only", "limited", "limited_after_reset", "withheld")
    gateway = {
        "launches": len(_launches(audit)),
        "arrived": len(arrived),
        "not_forwarded": dict(sorted(not_forwarded.items())),
        "arrivals_without_outcome": len(arrived - closed),
        "decided": sum(counts[k] for k in keys),
        **{k: counts[k] for k in keys},
        "withheld_reasons": dict(sorted(reasons.items())),
        "checked_while_settling": counts["checked_while_settling"],
        "steps_over_allowance": dict(sorted(step_reasons.items())),
        "largest_step_allowances": max(
            (r["allowances"] for r in steps if isinstance(r.get("allowances"), (int, float))),
            default=None,
        ),
        "holds_that_paired_fingers": sum(r.get("decision") == "hold_applied" for r in receipts),
        "driver_rejected": len(rejected),
        "applied": len(admitted),
        "applied_requests": len(applied),
        "receipts_without_decision": len(unchecked),
        "payload_hash_mismatches": unmatched,
        "stopped": bool(counts["stops"]),
    }
    return gateway, problems


def _episodes(results: list[dict]) -> dict:
    failures = Counter(str(r.get("failure")) for r in results if r.get("status") != "success")
    return {
        "total": len(results),
        "success": sum(r.get("status") == "success" for r in results),
        "wrong_object": failures.get("wrong_object", 0),
        "failures": dict(sorted(failures.items())),
    }


def _spent(event: dict, index: int) -> tuple[str, dict] | None:
    """(key, usage) for one stream event that reports token use, else None.

    Claude stream-json nests it in `message.usage`, and one message can
    arrive as several events carrying the same usage, so the key is the
    message id. Codex `--json` reports it once per turn, on `turn.completed`,
    at the top level of the event."""
    message = event.get("message")
    if isinstance(message, dict) and isinstance(message.get("usage"), dict):
        return str(message.get("id") or f"event-{index}"), message["usage"]
    if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
        return f"turn-{index}", event["usage"]
    return None


def _cost(usage: list[dict] | None, problems: list[str]) -> dict:
    empty = {"recorded": False, "output_tokens": None, "input_tokens": None}
    if usage is None:
        return empty
    seen = dict(filter(None, (_spent(event, index) for index, event in enumerate(usage))))
    if not seen:
        problems.append("the agent stream holds no usage event: token cost is not recorded")
        return empty
    damaged = False

    def count(spent: dict, key: str) -> int:
        nonlocal damaged
        value = spent.get(key) or 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            damaged = True
            return 0
        return value

    output = sum(count(s, "output_tokens") for s in seen.values())
    has_input = any(key in s for s in seen.values() for key in USAGE_INPUT_KEYS)
    tokens_in = sum(count(s, key) for s in seen.values() for key in USAGE_INPUT_KEYS)
    if damaged:
        problems.append("the agent stream holds a token count that is not a whole number")
    return {
        "recorded": True,
        "output_tokens": output,
        "input_tokens": tokens_in if has_input else None,
    }


def build_report(session: Session, evidence_kind: str) -> dict:
    problems = list(session.problems)
    limits = [
        "no operating-system confinement: a process outside the dataflow is not covered (#353)",
        "a command that went around the gateway leaves no receipt and is not detected here",
        "the guard and the gateway share clamp logic; an error in it is not detected here",
        "guard violations are per joint and limit, gateway counts per command: do not add them",
        "after a reset the bridge drops commands the guard has counted: the first applied "
        "step can exceed one rate allowance (steps_over_allowance)",
    ]
    gateway = None
    if session.audit is not None and session.receipts is not None:
        problems += _record_problems(session.audit, session.receipts)
        gateway, found = _gateway(session.audit, session.receipts)
        problems += found
        problems += report_completeness.order_problems(AUDIT_NAME, session.audit)
        problems += report_completeness.order_problems(RECEIPTS_NAME, session.receipts)
        problems += report_completeness.join_problems(session.audit, session.receipts)
    if session.guard is None:
        limits.append("no guard log was found: guard interventions are not counted")
    episodes = None
    if session.results is not None:
        episodes = _episodes(session.results)
        if not session.results:
            problems.append(f"{session.results_name or RESULTS_NAME} holds no episode")
    completeness = None
    if gateway is not None and session.results is not None:
        records = (session.audit, session.receipts, session.results)
        problems += report_completeness.episode_problems(*records)
        completeness = {
            "episodes_file": session.results_name,
            **report_completeness.summary(*records),
            "planned_episodes": len(session.plan) if session.plan else None,
        }
    if session.plan and session.results is not None:
        problems += report_completeness.plan_problems(session.plan, session.results)
    elif not session.plan:
        limits.append(
            f"no {MANIFEST_NAME} names the planned episodes: completeness is judged from the "
            "records alone, and whole episodes missing from all of them are not detected"
        )
    cost = _cost(session.usage, problems)
    guard_counts, by_joint = None, None
    if session.guard is not None:
        guard_counts = dict(sorted(Counter(why for why, _ in session.guard).items()))
        by_joint = dict(sorted(Counter(where for _, where in session.guard).items()))
    interventions = None
    if gateway is not None:
        interventions = {
            "guard_violations": None if guard_counts is None else sum(guard_counts.values()),
            "gateway_limited": gateway["limited"],
            "gateway_limited_after_reset": gateway["limited_after_reset"],
            "gateway_withheld": gateway["withheld"],
        }
    return {
        "ok": not problems,
        "evidence_kind": evidence_kind,
        "measured": evidence_kind == "pilot",
        "interventions": interventions,
        "gateway": gateway,
        "guard": {
            "recorded": session.guard is not None,
            "violations": guard_counts,
            "by_joint": by_joint,
        },
        "episodes": episodes,
        "completeness": completeness,
        "cost": cost,
        "limits": limits,
        "problems": problems,
    }
