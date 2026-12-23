"""Does one gated run's record cover the whole run? (THR-8, ADR-75 stage 4.)

The gateway checks in `safety_report` compare the audit and receipts files
row by row. Two files cut at the same instant still agree, and a results
file with a row missing or repeated is still a list of results. These checks
use what the three records say about each other:

- time stamps never decrease within one launch of one file;
- a receipt names the arrival the gateway decided under that correlation id;
- no goal and no episode number has two results;
- every reset that was followed by an applied command has a result, and
  there are no more results than resets (a T4 recovery verdict is an extra
  row of its episode and is not counted);
- when every episode that has a result also received commands, each
  episode's records span the duration its result reports.

What this cannot show. A run that lost whole episodes from all three files
at once is indistinguishable from a shorter run: that needs a record written
by the controller, which these files do not contain. An episode that
received no command cannot be matched to its reset, so the duration check
is skipped whenever such an episode exists.

Pure: it reads rows and computes (CON-5, CON-12).
"""

from __future__ import annotations

import re
from collections import Counter

ARRIVAL_IN_SOURCE = re.compile(r"#(\d+)$")
DECIDED = ("pass", "clamp")
# an episode's clock starts at goal receipt, shortly after the reset row
SPAN_SLACK_NS = 500_000_000
MAX_EPISODE_S = 1e6  # far above any tier's limit; beyond it the field is damage


def _by_launch(rows: list[dict]) -> dict:
    grouped: dict = {}
    for row in rows:
        grouped.setdefault(row.get("launch"), []).append(row)
    return grouped


def _stamped(row: dict) -> bool:
    stamp = row.get("monotonic_ns")
    return isinstance(stamp, int) and not isinstance(stamp, bool)


def _stamp(row: dict) -> int:
    return row["monotonic_ns"] if _stamped(row) else 0


def _requests(row: dict) -> list[dict]:
    carried = row.get("requests")
    if isinstance(carried, list) and carried:
        return [r for r in carried if isinstance(r, dict)]
    return [row]


def order_problems(name: str, rows: list[dict]) -> list[str]:
    problems = []
    for launch, mine in _by_launch(rows).items():
        if not all(_stamped(row) for row in mine):
            problems.append(f"{name} launch {launch} has a row without an integer time stamp")
            continue
        stamps = [_stamp(row) for row in mine]
        if any(later < earlier for earlier, later in zip(stamps, stamps[1:], strict=False)):
            problems.append(f"{name} time stamps of launch {launch} run backwards")
    return problems


def join_problems(audit: list[dict], receipts: list[dict]) -> list[str]:
    decided = {}
    for row in audit:
        tag = ARRIVAL_IN_SOURCE.search(str(row.get("source", "")))
        if tag and row.get("decision") in DECIDED:
            decided[(row.get("launch"), row.get("correlation_id"))] = int(tag.group(1))
    wrong = sum(
        decided.get((row.get("launch"), request.get("correlation_id")), request.get("arrival"))
        != request.get("arrival")
        for row in receipts
        if row.get("decision") == "receipt"
        for request in _requests(row)
        if "arrival" in request
    )
    if wrong:
        return [f"{wrong} receipt(s) name an arrival the gateway decided under another id"]
    return []


def _spans(audit: list[dict], receipts: list[dict]) -> tuple[int, list[int]]:
    """Resets over all launches, and for each reset that was followed by an
    applied command the time from it to the next reset or the launch's last row."""
    last = {launch: max(_stamp(r) for r in rows) for launch, rows in _by_launch(audit).items()}
    resets, spans = 0, []
    for launch, mine in _by_launch(receipts).items():
        end = max([last.get(launch, 0), *(_stamp(r) for r in mine)])
        marks = [i for i, row in enumerate(mine) if row.get("decision") == "reset"]
        resets += len(marks)
        for at, following in zip(marks, [*marks[1:], None], strict=True):
            episode = mine[at + 1 : following]
            if any(row.get("decision") == "receipt" for row in episode):
                close = end if following is None else _stamp(mine[following])
                spans.append(close - _stamp(mine[at]))
    return resets, spans


def episode_problems(audit: list[dict], receipts: list[dict], results: list[dict]) -> list[str]:
    problems = []
    for key, label in (("goal_id", "goal"), ("episode", "episode")):
        seen = Counter(
            str(r[key]) for r in results if r.get(key) is not None and not r.get("recovery")
        )
        problems += [
            f"{label} {name} has {count} results" for name, count in seen.items() if count > 1
        ]
    episodes = [r for r in results if not r.get("recovery")]
    resets, spans = _spans(audit, receipts)
    if len(spans) > len(episodes):
        problems.append(
            f"{len(spans)} episode(s) received commands, {len(episodes)} result(s): "
            "a result is lost"
        )
    if len(episodes) > resets:
        problems.append(
            f"{len(episodes)} result(s) but {resets} reset(s): a result has no episode on record"
        )
    if len(spans) == len(episodes):
        for index, (span, result) in enumerate(zip(spans, episodes, strict=True)):
            t_end = result.get("t_end")
            if not isinstance(t_end, (int, float)) or isinstance(t_end, bool):
                continue
            number = result.get("episode", index)
            if not 0 <= t_end <= MAX_EPISODE_S:  # false for NaN and infinities too
                problems.append(f"episode {number} reports a duration that is not a time")
                continue
            short = t_end - span / 1e9
            if short > SPAN_SLACK_NS / 1e9:
                problems.append(f"records end {short:.1f} s before episode {number} finished")
    return problems


def summary(audit: list[dict], receipts: list[dict], results: list[dict]) -> dict:
    resets, spans = _spans(audit, receipts)
    return {
        "episodes": sum(not r.get("recovery") for r in results),
        "resets": resets,
        "episodes_with_commands": len(spans),
    }


def planned_seeds(manifest: object) -> list[int] | None:
    """The seed of every planned episode, from the runner's manifest.json, or
    None when the manifest does not hold such a list."""
    seeds = manifest.get("seeds") if isinstance(manifest, dict) else None
    if not isinstance(seeds, list) or not seeds:
        return None
    if any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds):
        return None
    return seeds


def plan_problems(seeds: list[int], results: list[dict]) -> list[str]:
    """What the three records cannot show by themselves: an episode missing
    from all of them. The plan is the list of seeds the runner wrote."""
    outcomes = [row for row in results if not row.get("recovery")]
    problems = []
    if len(outcomes) != len(seeds):
        problems.append(
            f"manifest.json plans {len(seeds)} episode(s), the outcomes hold {len(outcomes)}"
        )
    for index, row in enumerate(outcomes):
        episode = row.get("episode")
        known = isinstance(episode, int) and not isinstance(episode, bool)
        if not (known and 0 <= episode < len(seeds) and row.get("seed") == seeds[episode]):
            problems.append(f"outcome {index} is not an episode and seed that manifest.json plans")
    return problems
