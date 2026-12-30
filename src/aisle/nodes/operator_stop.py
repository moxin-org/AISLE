"""The operator's stop: a keyboard that halts the arm, and the only way to end
that halt and to arm the driver (SPEC 560 HLT-1, HLT-4 to HLT-6; ADR-77).

A node that dora starts cannot read the keyboard, so the graph lists this one
as `path: dynamic` and the operator starts it in a terminal of their own:

    AISLE_OPERATOR=<name> uv run --no-sync python src/aisle/nodes/operator_stop.py

Every key halts, Ctrl-C and Ctrl-Z included, except `reset` and Enter typed
while the driver says that the arm is halted, and `arm` and Enter while it says
that it is disarmed. Leaving halts too, however it ends, and the driver misses a
console that is killed or frozen and halts by itself (HLT-5). It is no
replacement for the physical stop: a missing answer means that the halt failed
(HLT-2).
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import time
from collections.abc import Callable
from typing import Any

NODE_ID = "operator-stop"
RESET, ARM = "reset", "arm"
#: HLT-5 asks for 0.2 s at the most, CON-4 for less than 10 JSON messages a second
PRESENT_EVERY_NS = 150_000_000
#: longer than the driver looks for rest (AISLE_G1_HALT_TIMEOUT_S)
ANSWER_TIMEOUT_NS = 3_000_000_000
POLL_S = 0.02
#: Ctrl-C and Ctrl-D: the terminal passes them on as keys
LEAVE = frozenset("\x03\x04")
_NO_ID = object()

Message = tuple[str, dict]


class Console:
    """What to send for a key, and what to tell the operator. Clock injected.

    `halted` is what the driver said last, never what was sent: until it has
    answered, and again from a reset on, every key halts."""

    def __init__(self, operator: str, now_ns: Callable[[], int]) -> None:
        self._operator, self._now_ns = operator, now_ns
        self.halted = False
        self.lines: list[str] = []  # to print, after everything has been sent
        self._typed = ""
        self._count = 0
        self._answered: Any = _NO_ID  # the last halt the driver answered
        self._waiting: dict[str, int] = {}  # halt_id -> when it was sent
        self._reset_sent: int | None = None
        self._disarm_id: str | None = None  # the release that `arm` would end
        self._arm_sent: tuple[int, str | None] | None = None
        self._present_sent: int | None = None

    @property
    def _word(self) -> str:
        """What may be typed now without halting; empty when every key halts."""
        if self.halted:
            return RESET
        return ARM if self._disarm_id is not None else ""

    @property
    def waiting(self) -> bool:
        return bool(self._waiting)

    def _say(self, text: str) -> None:
        self.lines.append(text)

    def halt(self, reason: str) -> Message:
        now = self._now_ns()
        self._count += 1
        halt_id = f"operator-{now}-{self._count}"
        self._waiting = {**self._waiting, halt_id: now}
        self._forget()
        self._say(f"HALT sent ({reason})")
        return "halt", {"halt_id": halt_id, "reason": reason, "goal_id": None, "stamp_ns": now}

    def _forget(self) -> None:
        """What was typed and asked for, and with it the leave to arm."""
        self._typed, self._reset_sent = "", None
        self._disarm_id, self._arm_sent = None, None

    def present(self) -> list[Message]:
        """HLT-5: to call where the keys are read, and nowhere else."""
        now = self._now_ns()
        if self._present_sent is not None and now - self._present_sent < PRESENT_EVERY_NS:
            return []
        self._present_sent = now
        return [("operator_present", {"operator": self._operator, "stamp_ns": now})]

    def key(self, char: str) -> list[Message]:
        word = self._word
        if word and char in "\x7f\b":
            self._typed = self._typed[:-1]
            return []
        if word and char in "\r\n" and self._typed == word:
            self._typed = ""
            return self._reset() if word == RESET else self._arm()
        if word and char.isprintable() and word.startswith(self._typed + char):
            self._typed += char
            return []
        return [self.halt("operator key")]

    def _reset(self) -> list[Message]:
        if self._answered is _NO_ID:
            self._say("not reset: the driver has answered no halt yet. SPACE sends one")
            return []
        self._forget()
        self.halted, self._reset_sent = False, self._now_ns()
        self._say("reset sent. Every key halts again")
        body = {"halt_id": self._answered, "reason": "operator reset", "operator": self._operator}
        return [("operator_reset", {**body, "stamp_ns": self._reset_sent})]

    def _arm(self) -> list[Message]:
        now, name = self._now_ns(), self._disarm_id
        self._forget()
        self._arm_sent = (now, name)
        self._say("arm sent. Every key halts again. THE ARM MAY MOVE")
        body = {"disarm_id": name, "reason": "operator arm", "operator": self._operator}
        return [("operator_arm", {**body, "stamp_ns": now})]

    def on_halt_done(self, answer: dict) -> None:
        self._answered = answer.get("halt_id")
        self._waiting = {k: v for k, v in self._waiting.items() if k != self._answered}
        self.halted, self._typed = True, ""  # what was typed was not about this halt
        outcome, why = answer.get("outcome"), answer.get("reason")
        self._say(f"driver: {str(outcome).upper()} ({why})")
        if outcome != "held":
            self._say("THE ARM IS NOT HELD: use the physical stop if it moves")
        self._say("to let go of the arm, support it, then type reset and Enter")

    def on_bridge_info(self, info: dict) -> None:
        if "halted" not in info:
            return
        halted, disarm_id = info["halted"] is True, info.get("disarm_id")
        if (halted, disarm_id) != (self.halted, self._disarm_id):
            self._typed = ""  # it was not about this state
        self.halted, self._disarm_id = halted, disarm_id
        if not halted:
            self._reset_sent = None
        if self._arm_sent is not None and disarm_id != self._arm_sent[1]:
            self._arm_sent = None
        state = "halted" if halted else "not halted"
        state += ", armed" if disarm_id is None else ", disarmed"
        self._say(f"driver: {state} ({info.get('reason')})")
        if not halted and disarm_id is not None:
            self._say("to let it take the arm, type arm and Enter")

    def check(self) -> None:
        """HLT-2: a missing answer is a failed stop."""
        now = self._now_ns()
        late = [k for k, sent in self._waiting.items() if now - sent > ANSWER_TIMEOUT_NS]
        if late:
            self._waiting = {k: v for k, v in self._waiting.items() if k not in late}
            self._say("NO ANSWER FROM THE DRIVER: use the physical stop")
        if self._reset_sent is not None and now - self._reset_sent > ANSWER_TIMEOUT_NS:
            self._reset_sent = None
            self._say("the driver did not confirm the reset. Any key sends a new halt")
        if self._arm_sent is not None and now - self._arm_sent[0] > ANSWER_TIMEOUT_NS:
            self._disarm_id, self._arm_sent = self._arm_sent[1], None
            self._say("NOT ARMED: the driver sees a fault, or no robot state. arm tries again")


def read_json(value: Any) -> dict:
    """The JSON object in an Arrow message, or {} when there is none."""
    try:
        parsed = json.loads(value[0].as_py())
    except Exception:  # noqa: BLE001 - a broken message must not end the console
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _handle(console: Console, event: dict | None) -> bool:
    """False when the driver or the graph is gone."""
    console.check()
    if event is None:
        return True
    kind, name = event["type"], event.get("id")
    if kind == "INPUT" and name == "halt_done":
        console.on_halt_done(read_json(event["value"]))
    elif kind == "INPUT" and name == "bridge_info":
        console.on_bridge_info(read_json(event["value"]))
    return kind != "STOP" and not (kind == "INPUT_CLOSED" and name == "halt_done")


def _print(console: Console, show: Callable[[str], None]) -> None:
    """A terminal that is gone must not keep a halt from being sent."""
    lines, console.lines = console.lines, []
    with contextlib.suppress(OSError, ValueError):
        for line in lines:
            show(line)


def serve(
    node: Any, console: Console, read_keys: Any, send: Any, show: Any, hold_signals: Any
) -> None:
    """Until the driver is gone or the operator leaves. However it ends, a halt
    goes out, and its answer is waited for."""
    connected = True
    try:
        while connected:
            keys = read_keys()
            if keys is None or LEAVE.intersection(keys):
                break
            for char in keys:
                for message in console.key(char):
                    send(*message)
            for message in console.present():
                send(*message)
            _print(console, show)
            connected = _handle(console, node.next(timeout=POLL_S))
    finally:
        hold_signals()  # from here on a signal could only cut the last halt short
        message = console.halt("operator console closed")
        if connected:
            send(*message)
        else:  # the graph is ending, or only this node's part of it
            with contextlib.suppress(Exception):
                send(*message)
            console.lines.append("the driver is gone, this keyboard stops nothing any more")
        while connected and console.waiting:
            _print(console, show)
            connected = _handle(console, node.next(timeout=POLL_S))
        _print(console, show)


def main() -> int:  # pragma: no cover - needs a terminal, tests/graph/test_g1_operator_graph.py
    import select
    import termios
    import tty

    import pyarrow as pa
    from dora import Node

    from aisle.topics import stamp

    def say(text: str) -> None:
        print(f"operator-stop: {text}", file=sys.stderr, flush=True)

    operator = os.environ.get("AISLE_OPERATOR", "").strip()
    if not operator:
        say("set AISLE_OPERATOR to the name that goes on record (HLT-4, HLT-6)")
        return 2
    if not sys.stdin.isatty():
        say("needs a terminal: only a person may end a halt or arm (HLT-4, HLT-6)")
        return 2

    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP)

    def hold_signals() -> None:
        for each in signals:
            signal.signal(each, signal.SIG_IGN)

    def leave(signum: int, _frame: Any) -> None:
        hold_signals()
        raise SystemExit(128 + signum)

    for each in signals:
        signal.signal(each, leave)
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    sent = 0

    def read_keys() -> str | None:
        if not select.select([fd], [], [], 0)[0]:
            return ""
        try:
            data = os.read(fd, 64)
        except OSError:  # the terminal is gone
            return None
        return data.decode(errors="replace") or None

    try:
        node = Node(NODE_ID)
    except Exception as exc:  # noqa: BLE001 - whatever it is, there is no stop yet
        say(f"NOT RUNNING, no key stops anything: cannot join the graph ({exc})")
        return 1

    def send(topic: str, body: dict) -> None:
        nonlocal sent
        sent += 1
        meta = stamp({"sim_time_ns": body["stamp_ns"], "env_id": 0}, sent)
        node.send_output(topic, pa.array([json.dumps(body)]), meta)

    try:
        tty.setcbreak(fd)
        mode = termios.tcgetattr(fd)
        # no key may suspend this program, freeze its output or be kept back
        mode[0] &= ~(termios.IXON | termios.IXOFF)
        mode[3] &= ~(termios.ISIG | termios.IEXTEN)
        termios.tcsetattr(fd, termios.TCSAFLUSH, mode)
        say("ready. EVERY KEY HALTS THE ARM. Leaving this program halts it too")
        serve(node, Console(operator, time.monotonic_ns), read_keys, send, say, hold_signals)
    finally:
        with contextlib.suppress(termios.error):
            termios.tcsetattr(fd, termios.TCSADRAIN, before)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
