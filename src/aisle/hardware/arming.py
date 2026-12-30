"""Who may let a hardware driver take the arm (SPEC 560 HLT-5, HLT-6; ADR-77).
Pure and clock-injected (CON-5, CON-12).

`Arming` keeps whether the operator is there and which release the driver is in.
The driver asks it; it decides nothing about motion.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

#: a console that has been silent for longer is gone (HLT-5)
PRESENT_NS = 1_000_000_000
START = "disarmed: the driver starts without the arm; operator_arm required"
ABSENT = f"operator_absent: no operator_present within {PRESENT_NS / 1e9:.0f} s"


def _from_operator(raw: Any) -> dict | None:
    """The request, if it is one and says who sends it."""
    try:
        request = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    operator = request.get("operator") if isinstance(request, dict) else None
    return request if isinstance(operator, str) and operator.strip() else None


class Arming:
    def __init__(self, now_ns: Callable[[], int]) -> None:
        self._now_ns = now_ns
        self._seen_ns: int | None = None
        self._count = 0
        self.disarm_id: str | None = None
        self.disarm()

    @property
    def armed(self) -> bool:
        return self.disarm_id is None

    @property
    def present(self) -> bool:
        return self._seen_ns is not None and self._now_ns() - self._seen_ns <= PRESENT_NS

    def on_present(self, raw: Any) -> bool:
        """Whether the operator has just appeared."""
        if _from_operator(raw) is None:
            return False
        appeared = not self.present
        self._seen_ns = self._now_ns()
        return appeared

    def disarm(self) -> None:
        """A new id each time, so that an `operator_arm` can only be about what
        the operator has seen."""
        self._count += 1
        self.disarm_id = f"disarm-{self._now_ns()}-{self._count}"

    def arm(self) -> None:
        self.disarm_id = None

    def allows(self, raw: Any) -> bool:
        """Whether `raw` is an `operator_arm` for this release, from an operator
        who is there."""
        request = _from_operator(raw)
        named = None if request is None else request.get("disarm_id")
        return self.present and not self.armed and named == self.disarm_id
