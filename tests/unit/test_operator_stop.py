"""The operator's keyboard (SPEC 560 HLT-1, HLT-2, HLT-4 to HLT-6; ADR-77)."""

import json

import pyarrow as pa
import pytest

from aisle.hardware.halt import halt_id_of, reset_request
from aisle.nodes.operator_stop import (
    ANSWER_TIMEOUT_NS,
    PRESENT_EVERY_NS,
    Console,
    read_json,
    serve,
)

pytestmark = pytest.mark.unit


class Desk:
    def __init__(self):
        self.now = 10**9
        self.sent = []
        self.present = []  # when it said that it is there
        self.trace = False
        self.console = Console("tester", lambda: self.now)

    def type(self, text):
        for char in text:
            self.sent += self.console.key(char)

    def halted(self, outcome="held"):
        """One halt, sent and answered."""
        self.type(" ")
        halt_id = self.sent[-1][1]["halt_id"]
        self.console.on_halt_done({"halt_id": halt_id, "outcome": outcome, "reason": "x"})
        self.console.on_bridge_info({"halted": True, "reason": "x"})
        return halt_id

    @property
    def said(self):
        return self.console.lines

    @property
    def topics(self):
        return [topic for topic, _ in self.sent]


@pytest.fixture
def desk():
    return Desk()


@pytest.mark.parametrize("char", [" ", "r", "q", "\r", "\n", "\x7f", "\x1b", "\t", "\ufffd", "\0"])
def test_every_key_halts_when_the_arm_is_not_halted(desk, char):
    """HLT-1."""
    desk.type(char)
    assert desk.topics == ["halt"]
    assert halt_id_of(json.dumps(desk.sent[0][1])) == desk.sent[0][1]["halt_id"]


def test_the_word_and_enter_end_the_halt_the_driver_answered(desk):
    """HLT-4: it names that halt and who ended it."""
    halt_id = desk.halted()
    desk.type("reset\n")
    assert desk.topics == ["halt", "operator_reset"]
    body = desk.sent[1][1]
    assert reset_request(json.dumps(body)) == (True, halt_id) and body["operator"] == "tester"


def test_a_typing_error_can_be_corrected(desk):
    desk.halted()
    desk.type("res\x7f\x7feset\n")
    assert desk.topics == ["halt", "operator_reset"]


@pytest.mark.parametrize("text", ["resx", "\n", "rese\n", "reset ", "R"])
def test_anything_else_halts_again_also_during_a_halt(desk, text):
    """HLT-1: a wrong guess about the state must not cost a stop."""
    desk.halted()
    desk.type(text)
    assert desk.topics == ["halt", "halt"]
    desk.type("reset"[1:])  # the word starts anew after it
    assert "operator_reset" not in desk.topics


def test_before_the_driver_answers_every_key_still_halts(desk):
    """HLT-1, HLT-4: the halt may not have arrived, and there is no hold to end."""
    desk.type(" reset\n")
    assert desk.topics == ["halt"] * 7


def test_from_the_reset_on_every_key_halts_again(desk):
    """HLT-1: while the arm is being let go, without waiting for the driver."""
    desk.halted()
    desk.type("reset\nr")
    assert desk.topics == ["halt", "operator_reset", "halt"]


def test_a_new_halt_forgets_what_was_typed(desk):
    """HLT-4: Enter must not end a halt the operator has not read about."""
    desk.halted()
    desk.type("reset")
    desk.console.on_halt_done({"halt_id": "gateway-1", "outcome": "held", "reason": None})
    desk.type("\n")
    assert desk.topics == ["halt", "halt"]


def test_a_halt_from_somebody_else_can_be_ended_too(desk):
    """HLT-4: the gateway's, or one that could not be parsed."""
    for halt_id in ("gateway-1", None):
        desk.console.on_halt_done({"halt_id": halt_id, "outcome": "held", "reason": None})
        desk.type("reset\n")
        assert desk.sent[-1][1]["halt_id"] == halt_id
        desk.console.on_bridge_info({"halted": False, "reason": None})


def test_after_the_reset_every_key_halts_again(desk):
    desk.halted()
    desk.type("reset\n")
    desk.console.on_bridge_info({"halted": False, "reason": None})
    desk.type("r")
    assert desk.topics == ["halt", "operator_reset", "halt"]


def test_a_missing_answer_is_reported_once_as_a_failed_stop(desk):
    """HLT-2."""
    desk.type(" ")
    desk.now += ANSWER_TIMEOUT_NS + 1
    desk.console.check()
    desk.console.check()
    assert sum("physical stop" in line for line in desk.said) == 1


@pytest.mark.parametrize("outcome", ["released", "not_stopped"])
def test_an_arm_that_is_not_held_is_called_out(desk, outcome):
    """HLT-2: only `held` is a hold."""
    desk.halted(outcome)
    assert any("NOT HELD" in line for line in desk.said)


def test_a_reset_without_effect_is_reported(desk):
    desk.halted()
    desk.type("reset\n")
    desk.now += ANSWER_TIMEOUT_NS + 1
    desk.console.check()
    assert "did not confirm" in desk.said[-1]


def test_a_broken_message_reads_as_empty():
    assert read_json(pa.array(["{broken"])) == read_json(pa.array(["[1]"])) == read_json(None) == {}


class FakeNode:
    def __init__(self, desk, events, answers):
        self.desk, self.events, self.answers = desk, list(events), answers

    def next(self, timeout):
        self.desk.now += int(timeout * 1e9)
        if self.events:
            event = self.events.pop(0)
            if isinstance(event, BaseException):
                raise event
            return event
        if self.answers and self.desk.console.waiting:
            return message("halt_done", halt_id=self.desk.sent[-1][1]["halt_id"], outcome="held")
        return None


def message(topic, **body):
    return {"type": "INPUT", "id": topic, "value": pa.array([json.dumps(body)])}


STOP = {"type": "STOP", "id": None}


def run(desk, events=(), keys=(), answers=True, show=None):
    keys, shown = list(keys), []

    def send(topic, body):
        if topic == "operator_present":
            assert body["operator"] == "tester"
            desk.present.append(body["stamp_ns"])
        else:
            desk.sent.append((topic, body))

    serve(
        FakeNode(desk, events, answers),
        desk.console,
        lambda: keys.pop(0) if keys else "",
        send,
        show or shown.append,
        lambda: desk.sent.append(("signals held", {})) if desk.trace else None,
    )
    return shown


def dead_terminal(_line):
    raise OSError(5, "Input/output error")


@pytest.mark.parametrize("show", [None, dead_terminal])
@pytest.mark.parametrize("leave", [KeyboardInterrupt(), SystemExit(129), RuntimeError("bug")])
def test_however_it_ends_it_halts(desk, leave, show):
    """HLT-1: a signal, a closed window whose terminal is gone, a fault."""
    with pytest.raises(type(leave)):
        run(desk, [None, leave], show=show)
    assert desk.topics == ["halt"] and "closed" in desk.sent[0][1]["reason"]


@pytest.mark.parametrize("key", [None, "\x03", "\x04"])
def test_a_lost_terminal_and_ctrl_c_halt_and_wait_for_the_answer(desk, key):
    """HLT-2."""
    shown = run(desk, keys=["", key])
    assert desk.topics == ["halt"] and any("HELD" in line for line in shown)


def test_signals_are_held_before_the_last_halt(desk):
    """HLT-1: a second signal must not cut it short."""
    desk.trace = True
    run(desk, keys=[None])
    assert desk.topics == ["signals held", "halt"]


def test_a_key_is_sent_even_if_nothing_can_be_printed(desk):
    """HLT-1."""
    run(desk, keys=["", " ", None], show=dead_terminal)
    assert desk.topics == ["halt", "halt"]


def test_a_last_halt_without_an_answer_is_reported(desk):
    """HLT-2."""
    shown = run(desk, keys=[None], answers=False)
    assert any("physical stop" in line for line in shown)


@pytest.mark.parametrize("event", [STOP, {"type": "INPUT_CLOSED", "id": "halt_done"}])
def test_when_the_driver_is_gone_it_says_so_and_still_tries_to_halt(desk, event):
    shown = run(desk, [{"type": "INPUT_CLOSED", "id": "bridge_info"}, None, event])
    assert desk.topics == ["halt"] and "stops nothing" in shown[-1]


def test_it_reads_the_driver_and_the_keys(desk):
    events = [
        message("halt_done", halt_id="gateway-1", outcome="held", reason="r"),
        message("bridge_info", halted=True, reason="r"),
        None,
        STOP,
    ]
    run(desk, events, ["", "", "reset\n"])
    assert desk.topics == ["operator_reset", "halt"]
    assert desk.sent[0][1]["halt_id"] == "gateway-1"


def disarmed(desk, name="d1", **changes):
    info = {"halted": False, "armed": False, "disarm_id": name, "reason": "disarmed"}
    desk.console.on_bridge_info({**info, **changes})


def test_the_word_and_enter_arm_the_release_the_driver_named(desk):
    """HLT-6: and from then on every key halts again."""
    disarmed(desk)
    desk.type("arm\n")
    assert desk.topics == ["operator_arm"]
    body = desk.sent[0][1]
    assert body["disarm_id"] == "d1" and body["operator"] == "tester"
    desk.type("a")
    assert desk.topics == ["operator_arm", "halt"]


@pytest.mark.parametrize("text", [" ", "reset", "x", "\n", "ar\n", "A"])
def test_any_other_key_halts_a_disarmed_driver_too(desk, text):
    """HLT-1."""
    disarmed(desk)
    desk.type(text)
    assert "halt" in desk.topics and "operator_arm" not in desk.topics


def test_another_release_forgets_what_was_typed(desk):
    """HLT-6: Enter must not clear a fault the operator has not read about. The
    same state said again, as after a console joined, changes nothing."""
    disarmed(desk)
    desk.type("ar")
    disarmed(desk)
    desk.type("m")
    disarmed(desk, "d2")
    desk.type("\n")
    assert desk.topics == ["halt"]


def test_during_a_halt_only_the_reset_counts(desk):
    """HLT-4, HLT-6: first the halt, then the arming, each on its own word."""
    desk.halted("released")
    disarmed(desk, halted=True)
    desk.type("reset\n")
    disarmed(desk, "d2")
    desk.type("arm\n")
    assert desk.topics == ["halt", "operator_reset", "operator_arm"]
    assert desk.sent[-1][1]["disarm_id"] == "d2"


def test_an_arm_without_effect_is_reported_and_can_be_tried_again(desk):
    """HLT-6: the driver sees a fault, for example."""
    disarmed(desk)
    desk.type("arm\n")
    desk.now += ANSWER_TIMEOUT_NS + 1
    desk.console.check()
    assert "NOT ARMED" in desk.said[-1]
    desk.type("arm\n")
    assert desk.topics == ["operator_arm"] * 2


def test_a_confirmed_arm_is_not_reported_as_failed(desk):
    """HLT-6."""
    disarmed(desk)
    desk.type("arm\n")
    desk.console.on_bridge_info({"halted": False, "armed": True, "disarm_id": None, "reason": None})
    desk.now += ANSWER_TIMEOUT_NS + 1
    desk.console.check()
    assert not any("NOT ARMED" in line for line in desk.said)


def test_it_says_that_it_is_there_while_it_reads_keys_and_not_after(desk):
    """HLT-5: at least every 0.2 s; not while it only waits for the last answer."""
    start = desk.now
    run(desk, [None] * 100, keys=[""] * 100 + [None], answers=False)
    assert desk.present[0] == start and PRESENT_EVERY_NS <= 200_000_000
    assert max(b - a for a, b in zip(desk.present, desk.present[1:], strict=False)) <= 200_000_000
    assert desk.present[-1] <= start + 100 * 20_000_000 < desk.now - 10**9
