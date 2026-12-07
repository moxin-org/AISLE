"""Reset and goal change during active motion, through the host entry point and its socket.

The dora node is a scripted stand-in; everything else is the shipped path:
run_host, DoraTaskTransport, the lockstep Node wrapper, the Unix socket, TaskLink
and TaskSession. The real-dora counterpart is tests/accept/test_p3_dora_host_faults.py.
"""

import json
import tempfile
import threading
from pathlib import Path

import pyarrow as pa
import pytest
from test_p3_dora_host import _host_config, _RawNode, _run_host_thread, _turn
from test_p3_task_boundary import Evidence

pytestmark = pytest.mark.unit


@pytest.fixture
def short_path():
    with tempfile.TemporaryDirectory(prefix="p3f-", dir="/tmp") as directory:
        yield Path(directory).resolve()


STEP = 10_000_000  # 10 ms turns: no public tick falls inside these scripts
RESET = ("reset_done", pa.array([1], type=pa.uint32()), {})
CLEANUP = ("reset_done", pa.array([1], type=pa.uint32()), {"request_id": "reset-cleanup"})


def human(kind, med, goal):
    text = json.dumps(dict(kind=kind, med=med, text=kind))
    return ("human_msg", pa.array([text]), {"goal_id": goal})


def plan_done(goal, request):
    return ("plan_done", pa.array(['{"ok": true}']), {"goal_id": goal, "request_id": request})


def script(*turns):
    events = [e for index, inputs in enumerate(turns) for e in _turn(index, inputs, step_ns=STEP)]
    return [*events, dict(type="INPUT_CLOSED", id="turn")]


class Chain:
    """One controller-side session over a live link to an in-process run_host."""

    def __init__(self, tmp_path, short_path, monkeypatch, events):
        from aisle.harness.p3_dora_host import TaskLink
        from aisle.harness.p3_task_boundary import TaskSession

        self.tmp = tmp_path
        path, digest = _host_config(tmp_path, short_path, timeout_s=5)
        self.raw = _RawNode(events, threading.Event())
        self.link = TaskLink(
            short_path / "s",
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            timeout_s=5,
            startup_timeout_s=5,
        )
        self.thread, self.results = _run_host_thread(monkeypatch, path, digest, self.raw)
        self.link.accept()
        self.session = TaskSession(
            evidence=Evidence(),
            transport=self.link,
            output=tmp_path / "task",
            source_sha256="a" * 64,
            medicines=["a", "b"],
        )

    def next(self):
        return self.session.call(dict(operation="next", arguments={}))["event"]

    def act(self, kind, med):
        revision = self.session.boundary.revision
        arguments = dict(revision=revision, kind=kind, med=med)
        return self.session.call(dict(operation="act", arguments=arguments))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # a failed assertion must not leave the socket, log or host thread behind
        if not self.session.closed:
            self.session.log.close()
        self.link.close()
        self.raw.release.set()
        self.thread.join(15)

    def finish(self):
        with self.link, self.session:
            assert self.next() is None
        self.raw.release.set()
        self.thread.join(5)
        assert not self.thread.is_alive()
        summary = json.loads((self.tmp / "task/summary.json").read_text())
        return self.results[0], summary

    def inputs(self, topic):
        rows = [json.loads(line) for line in (self.tmp / "task/events.jsonl").open()]
        return [r["event"] for r in rows if r["kind"] == "input" and r["event"][0] == topic]

    def surfaced(self):
        rows = [json.loads(line) for line in (self.tmp / "task/events.jsonl").open()]
        events = [r["response"].get("event") for r in rows if r["kind"] == "response"]
        return [e["kind"] for e in events if e]

    def sent(self, topic):
        return [(json.loads(v[0]), m) for t, v, m in self.raw.sent if t == topic]


def test_reset_during_active_motion_drops_the_motion_and_its_late_completion(
    tmp_path, short_path, monkeypatch
):
    """TC-6/7, TRT-9: a mid-motion reset starts a clean epoch; the stale completion is inert."""
    events = script(
        [RESET, human("request", "a", "g1")],
        [human("confirm_reply", "a", "g1")],
        [RESET],
        [plan_done("g1", "fixture/1/1"), human("request", "b", "g2")],
        [CLEANUP],
    )
    with Chain(tmp_path, short_path, monkeypatch, events) as chain:
        assert chain.next()["kind"] == "reset"
        assert chain.next()["kind"] == "request"
        assert chain.act("confirm", "a")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "a")["motion_id"] == "motion-1-1"
        reset = chain.next()
        assert reset["kind"] == "reset" and reset["generation"] == 2
        assert reset["state"] == dict(revision=None, request=None, confirmed=False, active=None)
        fresh = chain.next()
        assert fresh["kind"] == "request" and fresh["med"] == "b"
        assert fresh["state"]["active"] is None
        assert chain.act("confirm", "b")["ok"]
        receipt, summary = chain.finish()
        assert receipt["ok"] and receipt["termination"] == "cleanup_acknowledged"
        assert receipt["physical_completion"] == "unknown"
        assert summary["ok"] and summary["active"] is None and summary["motion_requests"] == 1
        requests = chain.sent("target_request")
        assert [(m["goal_id"], m["request_id"]) for _, m in requests] == [("g1", "fixture/1/1")]
        # the old motion's completion did reach the session, with the identity it replays
        stale = chain.inputs("plan_done")
        assert [(e[2]["goal_id"], e[2]["request_id"]) for e in stale] == [("g1", "fixture/1/1")]
        # and nothing was surfaced for it
        assert chain.surfaced() == ["reset", "request", "confirm_reply", "reset", "request"]


def test_goal_change_during_active_motion_waits_for_the_previous_motion(
    tmp_path, short_path, monkeypatch
):
    """TC-7, TRT-9: a new goal cannot start a second motion until the first one returns."""
    events = script(
        [RESET, human("request", "a", "g1")],
        [human("confirm_reply", "a", "g1")],
        [human("request", "b", "g2")],
        [human("confirm_reply", "b", "g2")],
        [plan_done("g1", "fixture/1/1")],
        [plan_done("g2", "fixture/1/2")],
        [CLEANUP],
    )
    with Chain(tmp_path, short_path, monkeypatch, events) as chain:
        assert chain.next()["kind"] == "reset"
        assert chain.next()["kind"] == "request"
        assert chain.act("confirm", "a")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "a")["motion_id"] == "motion-1-1"
        changed = chain.next()
        assert changed["kind"] == "request" and changed["state"]["active"]["med"] == "a"
        assert chain.act("confirm", "b")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "b") == dict(ok=False, error="task_request_refused")
        returned = chain.next()
        assert returned["kind"] == "motion_returned" and returned["motion_id"] == "motion-1-1"
        assert returned["physical_completion"] == "unknown"
        assert chain.act("deliver", "b")["motion_id"] == "motion-1-2"
        assert chain.next()["motion_id"] == "motion-1-2"
        receipt, summary = chain.finish()
        assert receipt["ok"] and receipt["termination"] == "cleanup_acknowledged"
        assert summary["ok"] and summary["refused_calls"] == 1 and summary["motion_requests"] == 2
        requests = chain.sent("target_request")
        assert [(p["target_med"], m["goal_id"]) for p, m in requests] == [("a", "g1"), ("b", "g2")]
        assert [m["request_id"] for _, m in requests] == ["fixture/1/1", "fixture/1/2"]
        feedback = [(p["phase"], m["goal_id"]) for p, m in chain.sent("episode_feedback")]
        assert feedback == [
            ("confirming", "g1"),
            ("confirming", "g1"),
            ("awaiting_motion", "g1"),
            ("delivering", "g1"),
            ("confirming", "g2"),
            ("confirming", "g2"),
            ("waiting_previous", "g2"),
            ("awaiting_motion", "g2"),
            ("delivering", "g2"),
            ("awaiting_motion", "g2"),
        ]


def _killed_at_link(monkeypatch):
    """Make the receipt writer die where a kill would matter: bytes written, name not yet given."""
    import os

    def die(source, target):
        raise OSError("killed before the receipt got its name")

    monkeypatch.setattr(os, "link", die)


def test_a_receipt_is_whole_or_absent_and_never_replaced(tmp_path, monkeypatch):
    """HAR-4, CON-5: an interrupted write leaves no receipt; a retained one is never replaced."""
    from aisle.harness.p3_task_boundary import write_once

    target = tmp_path / "host-result.json"
    write_once(target, '{"ok": true}\n')
    assert json.loads(target.read_text()) == {"ok": True}
    with pytest.raises(FileExistsError):
        write_once(target, '{"ok": false}\n')
    assert json.loads(target.read_text()) == {"ok": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["host-result.json"], "no stray partial"
    _killed_at_link(monkeypatch)
    with pytest.raises(OSError, match="killed"):
        write_once(tmp_path / "summary.json", '{"ok": true}\n')
    assert sorted(p.name for p in tmp_path.iterdir()) == ["host-result.json"]


def test_session_summary_interrupted_mid_write_is_absent_not_truncated(tmp_path, monkeypatch):
    """HAR-4, TRT-9: the session receipt goes through the atomic writer."""
    from test_p3_task_boundary import session

    from aisle.harness.p3_chain_outcome import MISSING, _receipt

    _killed_at_link(monkeypatch)
    with pytest.raises(OSError, match="killed"):
        with session(tmp_path):
            pass
    assert _receipt(tmp_path / "task/summary.json", "session") == MISSING


def test_host_receipt_interrupted_mid_write_is_absent_not_truncated(
    tmp_path, short_path, monkeypatch
):
    """HAR-4, TRT-9: the host receipt is written atomically; a stale partial is refused."""
    from aisle.harness.p3_chain_outcome import MISSING, _receipt
    from aisle.harness.p3_dora_host import load_config, run_host

    path, digest = _host_config(tmp_path, short_path)
    _killed_at_link(monkeypatch)
    with pytest.raises(OSError, match="killed"):
        # no controller is listening: the host fails to connect and writes its failure receipt
        run_host(path, digest, raw_node_factory=lambda: None)
    assert _receipt(tmp_path / "host-result.json", "host") == MISSING
    (tmp_path / "host-result.json.partial").write_text("{")
    with pytest.raises(ValueError, match="already exists"):
        load_config(path, digest)


def test_worker_receipt_interrupted_mid_write_is_absent_not_truncated(tmp_path, monkeypatch):
    """HAR-4, TRT-9: the worker supervisor's receipt goes through the atomic writer."""
    import subprocess
    import sys

    from p3_isolated_mock import supervise_client

    from aisle.harness.p3_chain_outcome import MISSING, _receipt

    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", "pass"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    _killed_at_link(monkeypatch)
    with pytest.raises(OSError, match="killed"):
        supervise_client(process, object(), tmp_path / "rpc", timeout_s=5)
    assert process.poll() is not None
    assert _receipt(tmp_path / "rpc/result.json", "worker") == MISSING


def test_an_interrupted_receipt_is_a_retained_exclusion_not_a_refusal(tmp_path):
    """HAR-4, TRT-9: a chain whose host died mid-write still closes, as an exclusion."""
    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    (tmp_path / "host-result.json.partial").write_text('{"ok": tr')
    phases = dict(startup_s=1.0, active_s=1.0, acceptance_s=1.0, cleanup_s=1.0)
    record = load_chain(
        chain_id="c1",
        host_result=tmp_path / "host-result.json",
        session_summary=tmp_path / "summary.json",
        worker_result=tmp_path / "result.json",
        seeds=[1],
        records=[],
        timing=phases,
    )
    outcome = chain_outcome(candidate_sha256="a" * 64, chain=record, envelope=phases)
    assert outcome["classification"] == "infrastructure_exclusion"
