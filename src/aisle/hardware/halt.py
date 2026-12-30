"""The halt contract of a hardware driver, without the driver (SPEC 560 HLT-1,
HLT-2; HWP-21, HWP-23; ADR-77). Pure and clock-injected (CON-5, CON-12).

`Halt` keeps what was asked and what has been answered. The driver asks it once
per tick. It decides nothing about motion: the driver stops and holds by itself.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

HELD, RELEASED, NOT_STOPPED = "held", "released", "not_stopped"
#: at rest: no joint moved further than this speed allows, over this long. The
#: encoder's noise is about 1e-4 rad, the limit over the window 2e-3 rad.
REST_RAD_S = 0.02
REST_WINDOW_NS = 100_000_000
REST_SAMPLES = 5
#: an arm this far from where it was reported held is not held there any more
HOLD_DRIFT_RAD = 0.05


def halt_text(value: Any) -> Any:
    """The payload of an Arrow message, or None. A broken `halt` still stops
    the arm, so reading one must not raise."""
    try:
        return value[0].as_py()
    except Exception:  # noqa: BLE001 - whatever is wrong with it, it is a halt
        return None


def halt_id_of(raw: Any) -> str | None:
    """The id to answer to, or None when the request cannot be parsed."""
    try:
        request = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    name = request.get("halt_id") if isinstance(request, dict) else None
    return name if isinstance(name, str) and name else None


def reset_request(raw: Any) -> tuple[bool, str | None]:
    """Whether `raw` is an `operator_reset`, and the halt it names (HLT-4). A
    halt that could not be parsed was answered with a null id, so null names it."""
    try:
        request = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return False, None
    if not isinstance(request, dict) or "halt_id" not in request:
        return False, None
    operator, name = request.get("operator"), request["halt_id"]
    named = isinstance(operator, str) and bool(operator.strip())
    return named and (name is None or isinstance(name, str)), name


class RestDetector:
    """Rest seen in measured joint positions. The stamps are when the robot
    state was new, so a state that is read twice counts once."""

    def __init__(self) -> None:
        self._seen: deque[tuple[int, np.ndarray]] = deque()

    def add(self, t_ns: int, q: np.ndarray) -> bool | None:
        """Whether the arm rests; None when this state says nothing new."""
        if self._seen and t_ns <= self._seen[-1][0]:
            return None
        self._seen.append((t_ns, np.asarray(q, dtype=float).copy()))
        while len(self._seen) > 1 and t_ns - self._seen[1][0] >= REST_WINDOW_NS:
            self._seen.popleft()
        span = t_ns - self._seen[0][0]
        if span < REST_WINDOW_NS or len(self._seen) < REST_SAMPLES:
            return False
        moved = np.ptp(np.stack([q for _, q in self._seen]), axis=0).max()
        return bool(moved <= REST_RAD_S * span / 1e9)


@dataclass(frozen=True)
class _Request:
    halt_id: str | None
    received_ns: int
    deadline_ns: int


class Halt:
    """One stop, from the first `halt` to the reset, however many ask for it."""

    def __init__(self, timeout_ns: int) -> None:
        self._timeout_ns = timeout_ns
        self._rest = RestDetector()
        self._rest_since: int | None = None  # seen at rest without a break since
        self._rest_last = 0
        self._q: np.ndarray | None = None
        self._held_at: np.ndarray | None = None  # where the first `held` was said
        self._waiting: list[_Request] = []
        self._held: list[_Request] = []
        self._newest: _Request | None = None
        self._newest_answered = False

    def ends_with(self, raw: Any) -> bool:
        """HLT-4: an operator reset ends this hold if it names the newest halt of
        it and that has been answered. After an older one, somebody has asked for
        a stop that the operator has not seen."""
        ok, halt_id = reset_request(raw)
        newest = self._newest
        return ok and newest is not None and self._newest_answered and halt_id == newest.halt_id

    def ask(self, halt_id: str | None, now_ns: int) -> None:
        """One that comes while another is open shares its deadline."""
        deadline = self._waiting[0].deadline_ns if self._waiting else now_ns + self._timeout_ns
        self._newest, self._newest_answered = _Request(halt_id, now_ns, deadline), False
        self._waiting.append(self._newest)

    def observe(self, t_ns: int, q: np.ndarray) -> None:
        """A fresh robot state. The time of rest is when rest had been seen for
        a whole window, so it is late rather than early. An arm that moves again
        before the answer was not at rest."""
        rests = self._rest.add(t_ns, q)
        if rests is None:
            return
        self._q = np.asarray(q, dtype=float).copy()
        self._rest_last = t_ns
        self._rest_since = (self._rest_since or t_ns) if rests else None

    def _moved_away(self) -> bool:
        if self._held_at is None or self._q is None:
            return False
        return bool(np.abs(self._q - self._held_at).max() > HOLD_DRIFT_RAD)

    def _rest_after(self, received_ns: int) -> int | None:
        """When rest was seen that this request can count: never before it came."""
        if self._rest_since is None or self._rest_last < received_ns:
            return None
        return self._rest_since if self._rest_since >= received_ns else self._rest_last

    def answers(
        self,
        now_ns: int,
        *,
        holding: bool,
        full: bool,
        reason: str | None,
        final: Any,
        meant: bool = False,
    ) -> list[dict]:
        """What to send on `halt_done` now. `holding`: the driver keeps the arm.
        `full`: with its whole weight. The last answer to an id counts: a hold
        that is lost is answered again, as released, and one whose arm moves away
        as not stopped. `meant`: a shutdown ended the hold, which takes back no
        earlier answer."""

        def answer(request: _Request, outcome: str, why: str | None, rest: int | None) -> dict:
            self._newest_answered = self._newest_answered or request is self._newest
            return {
                "halt_id": request.halt_id,
                "outcome": outcome,
                "reason": why,
                "t_received_ns": request.received_ns,
                "t_at_rest_ns": rest,
                "final_joint_state": final,
            }

        out: list[dict] = []
        if not holding:
            lost = [*([] if meant else self._held), *self._waiting]
            self._held, self._waiting = [], []
            return [answer(r, RELEASED, reason, None) for r in lost]
        if self._moved_away():
            why = f"the held arm moved more than {HOLD_DRIFT_RAD} rad; still holding"
            out += [answer(r, NOT_STOPPED, why, None) for r in self._held]
            self._held, self._held_at = [], None
        open_requests = []
        for request in self._waiting:
            rest = self._rest_after(request.received_ns) if full else None
            if rest is not None:
                out.append(answer(request, HELD, reason, rest))
                self._held.append(request)
                self._held_at = self._q if self._held_at is None else self._held_at
            elif now_ns >= request.deadline_ns:
                why = "no rest seen in time; still holding"
                out.append(answer(request, NOT_STOPPED, why, None))
            else:
                open_requests.append(request)
        self._waiting = open_requests
        return out


def stop_credited(answers: list[dict], halt_id: str, bound_ms: float | None) -> bool:
    """HWP-23, SEM-6: whether a requested stop counts as one. Only the driver's
    own answer says so: `held`, at rest within the station's pinned bound
    (HWP-21), and not taken back later. Without a bound nothing counts."""
    mine = [a for a in answers if a.get("halt_id") == halt_id]
    if not mine or bound_ms is None or any(a.get("outcome") != HELD for a in mine):
        return False
    return all(
        isinstance(a.get("t_at_rest_ns"), int)
        and 0 <= a["t_at_rest_ns"] - a["t_received_ns"] <= bound_ms * 1e6
        for a in mine
    )
