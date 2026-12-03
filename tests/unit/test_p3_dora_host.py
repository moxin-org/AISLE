"""Bounded controller/host channel, independent of Dora and authored code."""

import hashlib
import json
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def short_path():
    with tempfile.TemporaryDirectory(prefix="p3h-", dir="/tmp") as directory:
        yield Path(directory).resolve()


def test_channel_round_trip_and_absolute_deadline():
    """HAR-4; TRT-10: a blocked host cannot strand the controller beyond its deadline."""
    from aisle.harness.p3_dora_host import Channel

    left, right = socket.socketpair()
    try:
        channel = Channel(left, deadline=time.monotonic() + 0.08)
        peer = Channel(right, deadline=time.monotonic() + 0.08)
        channel.send({"next": True})
        assert peer.receive() == {"next": True}
        with pytest.raises(TimeoutError):
            channel.receive()
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("payload", [b'{"x":1,"x":2}', b'{"x":NaN}', b"[]", b'"text"'])
def test_invalid_frames_are_refused(payload):
    """CON-8; TRT-9: ambiguous or non-object host frames fail closed."""
    from aisle.harness.p3_dora_host import Channel

    left, right = socket.socketpair()
    try:
        right.sendall(len(payload).to_bytes(4, "big") + payload)
        with pytest.raises(ValueError):
            Channel(left, deadline=time.monotonic() + 0.2).receive()
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize("data", [b"\0\0\0\0", (100000).to_bytes(4, "big"), b"\0\0"])
def test_partial_and_oversized_frames_are_refused(data):
    """HAR-4; TRT-10: truncated or oversized IPC cannot be mistaken for clean completion."""
    from aisle.harness.p3_dora_host import Channel

    left, right = socket.socketpair()
    try:
        right.sendall(data)
        right.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError):
            Channel(left, deadline=time.monotonic() + 0.2).receive()
    finally:
        left.close()
        right.close()


def test_controller_link_authenticates_session_and_delegates_fixed_calls(short_path):
    """TRT-5/6/9: the private host channel binds its token, session and candidate source."""
    from aisle.harness.p3_dora_host import Channel, TaskLink, serve

    class Transport:
        termination, discarded_after_cleanup = "coordinator_closed", 0

        def __init__(self):
            self.events = iter([("reset_done", [1], {"env_id": 0, "seq": 1, "sim_time_ns": 0})])
            self.sent = []

        def next_event(self):
            return next(self.events)

        def send(self, *args):
            self.sent.append(args)

    transport = Transport()
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.8,
        startup_timeout_s=0.8,
    ) as link:
        errors = []

        def host():
            try:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.connect(str(link.path))
                    channel = Channel(sock, deadline=time.monotonic() + 0.8)
                    serve(
                        channel,
                        transport,
                        session_id="fixture",
                        source_sha256="a" * 64,
                        token="b" * 64,
                        active_timeout_s=30,
                    )
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=host)
        thread.start()
        try:
            link.accept()
            assert link.next_event() == (
                "reset_done",
                [1],
                {"env_id": 0, "seq": 1, "sim_time_ns": 0},
            )
            link.send("target_request", {"target_med": "a"}, {"goal_id": "g", "request_id": "r"})
            with pytest.raises(StopIteration):
                link.next_event()
        finally:
            thread.join(timeout=1)
        assert not thread.is_alive() and not errors
        assert transport.sent == [
            ("target_request", {"target_med": "a"}, {"goal_id": "g", "request_id": "r"})
        ]
    assert not (short_path / "s").exists()


@pytest.mark.parametrize(
    "field,value",
    [("token", "c" * 64), ("session_id", "other"), ("source_sha256", "c" * 64), ("version", 2)],
)
def test_wrong_host_binding_is_fatal(short_path, field, value):
    """TRT-9: a peer from another session cannot acquire this worker's task channel."""
    from aisle.harness.p3_dora_host import Channel, TaskLink

    with (
        TaskLink(
            short_path / "s",
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            timeout_s=0.4,
            startup_timeout_s=0.4,
        ) as link,
        socket.socket(socket.AF_UNIX) as peer,
    ):
        peer.connect(str(link.path))
        Channel(peer, deadline=time.monotonic() + 0.4).send(
            {
                "version": 1,
                "token": "b" * 64,
                "session_id": "fixture",
                "source_sha256": "a" * 64,
                field: value,
            }
        )
        with pytest.raises(ValueError, match="binding"):
            link.accept()
        with pytest.raises(ValueError, match="closed"):
            link.next_event()


def test_host_refuses_undeclared_operation_without_dispatch():
    """VAL-2; TRT-5: private IPC still refuses undeclared task operations."""
    from aisle.harness.p3_dora_host import serve

    class Channel:
        def send(self, value):
            pass

        def receive(self):
            return {"operation": "reset", "payload": [300, 0]}

    with pytest.raises(ValueError, match="operation"):
        serve(
            Channel(),
            object(),
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            active_timeout_s=30,
        )


def test_host_config_hash_and_source_drift_prevent_attachment(tmp_path, monkeypatch):
    """CON-5; TRT-9: exact config/source checks precede Dora attachment."""
    from aisle.harness.p3_dora_host import load_config, run_host, source_hashes

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"not": "valid"}))
    with pytest.raises(ValueError, match="hash"):
        load_config(path, "a" * 64)
    config = dict(
        version=2,
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        socket=str(tmp_path / "s"),
        output=str(tmp_path / "output.json"),
        timeout_s=1,
        startup_timeout_s=1,
        turn_epoch=7,
        source_hashes=source_hashes(),
    )
    config["source_hashes"]["p3_dora_host.py"] = "c" * 64
    raw = json.dumps(config).encode()
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="source drift"):
        run_host(
            path,
            hashlib.sha256(raw).hexdigest(),
            raw_node_factory=lambda: pytest.fail("Dora attached before source admission"),
        )


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": True, "event": 7},
        {"ok": True, "event": None, "extra": 1},
        {"ok": False, "error": "failed"},
    ],
)
def test_malformed_host_reply_permanently_closes_link(short_path, reply):
    """TRT-9: malformed host results terminate authority even if the caller catches the error."""
    from aisle.harness.p3_dora_host import TaskLink

    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.5,
        startup_timeout_s=0.5,
    ) as link:
        link.channel = SimpleNamespace(send=lambda value: None, receive=lambda: reply)
        with pytest.raises(ValueError):
            link.next_event()
        with pytest.raises(ValueError, match="closed"):
            link.next_event()


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("session_id", "../bad"),
        ("source_sha256", "alias"),
        ("token", ""),
        ("timeout_s", 301),
        ("timeout_s", True),
        ("startup_timeout_s", 601),
        ("startup_timeout_s", 0),
        ("startup_timeout_s", True),
        ("version", 1),
        ("turn_epoch", True),
        ("socket", "relative"),
        ("output", "relative"),
    ],
)
def test_config_component_mutation_refuses_before_node_attachment(tmp_path, field, value):
    """TRT-5/9: malformed host identities, paths and budgets are refused before Dora starts."""
    from aisle.harness.p3_dora_host import load_config, run_host, source_hashes

    config = dict(
        version=2,
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=1,
        startup_timeout_s=1,
        turn_epoch=7,
        socket=str(tmp_path / "s"),
        output=str(tmp_path / "out"),
        source_hashes=source_hashes(),
    )
    path = tmp_path / "config.json"
    raw = json.dumps(config).encode()
    path.write_bytes(raw)
    assert load_config(path, hashlib.sha256(raw).hexdigest()) == config
    config[field] = value
    raw = json.dumps(config).encode()
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        run_host(
            path,
            hashlib.sha256(raw).hexdigest(),
            raw_node_factory=lambda: pytest.fail("Dora attached before admission"),
        )


def test_host_cli_refusal_is_one_json_object(tmp_path, capsys):
    """CON-8: failed host admission returns JSON with a nonzero exit and no provider calls."""
    from aisle.harness.p3_dora_host import main

    assert main(["--config", str(tmp_path / "missing"), "--config-sha256", "a" * 64]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and result["provider_calls"] == result["measured_sessions"] == 0


class _Scripted:
    """In-memory channel: scripted controller requests, recorded host replies."""

    def __init__(self, requests):
        self.requests, self.sent = list(requests), []

    def send(self, value):
        self.sent.append(value)

    def receive(self):
        return self.requests.pop(0)

    def start_active(self, timeout_s):
        pass


class _Ended:
    termination, discarded_after_cleanup = "cleanup_acknowledged", 2

    def next_event(self):
        raise StopIteration


def test_exhausted_host_receipt_reports_termination_and_unknown_physical_outcome():
    """TC-7, HAR-4: input exhaustion is a protocol end; the host knows no physical result."""
    from aisle.harness.p3_dora_host import serve

    channel = _Scripted([{"operation": "next"}])
    receipt = serve(
        channel,
        _Ended(),
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        active_timeout_s=30,
    )
    assert receipt == dict(
        ok=True,
        calls=1,
        input_exhausted=True,
        termination="cleanup_acknowledged",
        discarded_after_cleanup=2,
        physical_completion="unknown",
    )
    assert channel.sent[-1] == dict(ok=True, event=None)


def test_controller_close_is_acknowledged_and_retained_as_a_failure():
    """TC-6/7, TRT-9: a controller-owned stop is acknowledged and never reads as completion."""
    from aisle.harness.p3_dora_host import serve

    channel, transport = _Scripted([{"operation": "close", "reason": "worker-timeout"}]), _Ended()
    receipt = serve(
        channel,
        transport,
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        active_timeout_s=30,
    )
    assert transport.closed is True
    assert receipt == dict(
        ok=False,
        calls=1,
        input_exhausted=False,
        termination="controller_closed",
        reason="worker-timeout",
        physical_completion="unknown",
    )
    assert channel.sent[-1] == dict(ok=True, closed=True)


@pytest.mark.parametrize("reason", ["", "has space", "x" * 300, 7, None])
def test_controller_close_requires_a_bounded_reason(reason):
    """VAL-2: the close operation carries one bounded identifier and nothing else."""
    from aisle.harness.p3_dora_host import serve

    channel = _Scripted([{"operation": "close", "reason": reason}])
    with pytest.raises(ValueError, match="operation"):
        serve(
            channel,
            object(),
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            active_timeout_s=30,
        )


def test_link_shutdown_delivers_the_close_and_permanently_closes(short_path):
    """TC-6/7, TRT-9: the controller ends a live host deterministically over the real socket."""
    from aisle.harness.p3_dora_host import Channel, TaskLink, serve

    receipts = []
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.8,
        startup_timeout_s=0.8,
    ) as link:

        def host():
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(str(link.path))
                channel = Channel(sock, deadline=time.monotonic() + 0.8)
                receipts.append(
                    serve(
                        channel,
                        _Ended(),
                        session_id="fixture",
                        source_sha256="a" * 64,
                        token="b" * 64,
                        active_timeout_s=30,
                    )
                )

        thread = threading.Thread(target=host)
        thread.start()
        link.accept()
        # the session deadline is already spent, as after a worker timeout
        link.deadline = link.channel.deadline = time.monotonic() - 1
        assert link.shutdown("worker-crash") is True
        thread.join(timeout=1)
        assert not thread.is_alive()
        assert receipts[0]["termination"] == "controller_closed" and not receipts[0]["ok"]
        with pytest.raises(ValueError, match="closed"):
            link.next_event()
        assert link.shutdown("again") is False


def test_link_shutdown_of_a_dead_host_reports_no_acknowledgement(short_path):
    """TRT-9: a host that already died yields no acknowledgement and no exception."""
    from aisle.harness.p3_dora_host import Channel, TaskLink

    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.8,
        startup_timeout_s=0.8,
    ) as link:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(link.path))
            Channel(sock, deadline=time.monotonic() + 0.8).send(
                dict(version=1, session_id="fixture", source_sha256="a" * 64, token="b" * 64)
            )
            link.accept()
        assert link.shutdown("host-died") is False
        assert link.closed


class _Slow:
    """A host transport whose next event arrives after the controller's deadline."""

    termination, discarded_after_cleanup, closed = "open", 0, False

    def __init__(self, delay):
        self.delay = delay

    def next_event(self):
        time.sleep(self.delay)
        return ["human_msg", "late", {"t": 1}]


def _host_thread(link, transport, receipts, *, deadline_s=3.0):
    from aisle.harness.p3_dora_host import Channel, serve

    def host():
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(link.path))
            channel = Channel(sock, deadline=time.monotonic() + deadline_s)
            try:
                receipts.append(
                    serve(
                        channel,
                        transport,
                        session_id="fixture",
                        source_sha256="a" * 64,
                        token="b" * 64,
                        active_timeout_s=30,
                    )
                )
            except (OSError, ValueError) as exc:
                receipts.append(dict(host_error=type(exc).__name__))

    thread = threading.Thread(target=host)
    thread.start()
    return thread


def test_link_timeout_ends_calls_but_still_delivers_the_controller_close(short_path):
    """TC-6/7, TRT-9: after a real link timeout the host still learns the controller stopped."""
    from aisle.harness.p3_dora_host import TaskLink

    receipts = []
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.5,
        startup_timeout_s=0.5,
    ) as link:
        thread = _host_thread(link, _Slow(1.2), receipts)
        link.accept()
        with pytest.raises(TimeoutError):
            link.next_event()
        # the timed-out link carries no further task traffic
        with pytest.raises(ValueError, match="closed"):
            link.next_event()
        with pytest.raises(ValueError, match="closed"):
            link.send("target_request", "x", {})
        # the host's late reply to the abandoned call is not mistaken for the acknowledgement
        assert link.shutdown("worker-timeout") is True
        thread.join(3)
        assert link.closed and not thread.is_alive()
    assert receipts[0]["termination"] == "controller_closed"
    assert receipts[0]["reason"] == "worker-timeout" and receipts[0]["ok"] is False


def test_link_shutdown_after_timeout_is_bounded_when_the_host_stays_blocked(short_path):
    """TRT-9, CON-5: a host that never returns yields no acknowledgement within the bound."""
    from aisle.harness.p3_dora_host import TaskLink

    receipts = []
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.2,
        startup_timeout_s=0.2,
    ) as link:
        thread = _host_thread(link, _Slow(1.5), receipts, deadline_s=1.0)
        link.accept()
        with pytest.raises(TimeoutError):
            link.next_event()
        start = time.monotonic()
        assert link.shutdown("worker-timeout", timeout_s=0.3) is False
        assert time.monotonic() - start < 1.0 and link.closed
        thread.join(4)
    assert [set(r) for r in receipts] == [{"host_error"}]


def test_attachment_times_out_without_a_peer_and_removes_the_socket(short_path):
    """TRT-9, CON-5: a host that never attaches is a bounded, cleaned-up failure."""
    from aisle.harness.p3_dora_host import TaskLink

    link = TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.2,
        startup_timeout_s=0.2,
    )
    with pytest.raises(TimeoutError):
        link.accept()
    assert link.closed and not link.path.exists()
    with pytest.raises(ValueError, match="closed"):
        link.accept()


def test_a_second_attachment_is_refused(short_path):
    """TC-6: one host per link; a second attach attempt is refused."""
    from aisle.harness.p3_dora_host import TaskLink

    receipts = []
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=2,
        startup_timeout_s=2,
    ) as link:
        thread = _host_thread(link, _Ended(), receipts)
        link.accept()
        with pytest.raises(ValueError, match="already attached"):
            link.accept()
        assert link.shutdown("done") is True
        thread.join(3)


@pytest.mark.parametrize("fail,reason", [(False, "controller-exit"), (True, "controller-failure")])
def test_leaving_an_open_link_tells_a_live_host_why(short_path, fail, reason):
    """TC-6/7, TRT-9: a controller that stops first leaves a retained, named close at the host."""
    from aisle.harness.p3_dora_host import TaskLink

    receipts = []
    try:
        with TaskLink(
            short_path / "s",
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            timeout_s=2,
            startup_timeout_s=2,
        ) as link:
            thread = _host_thread(link, _Ended(), receipts)
            link.accept()
            if fail:
                raise RuntimeError("worker supervision failed")
    except RuntimeError:
        assert fail
    thread.join(3)
    assert link.closed and not link.path.exists()
    assert receipts[0]["termination"] == "controller_closed" and receipts[0]["reason"] == reason


def test_leaving_a_timed_out_link_reports_the_timeout_to_the_host(short_path):
    """TRT-9: the with-block alone delivers the close after a link timeout."""
    from aisle.harness.p3_dora_host import TaskLink

    receipts = []
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.5,
        startup_timeout_s=0.5,
    ) as link:
        thread = _host_thread(link, _Slow(1.2), receipts)
        link.accept()
        with pytest.raises(TimeoutError):
            link.next_event()
    thread.join(3)
    assert receipts[0]["reason"] == "controller-timeout"


class _Gated:
    """A host transport whose every event waits for the test to release it."""

    termination, discarded_after_cleanup, closed = "open", 0, False

    def __init__(self):
        self.gate = threading.Semaphore(0)

    def next_event(self):
        self.gate.acquire(timeout=10)
        return ["human_msg", "x", {"t": 1}]


def _host(link, transport, receipts, *, startup_s, active_s):
    from aisle.harness.p3_dora_host import Channel, serve

    def host():
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(link.path))
            channel = Channel(sock, deadline=time.monotonic() + startup_s)
            try:
                receipts.append(
                    serve(
                        channel,
                        transport,
                        session_id="fixture",
                        source_sha256="a" * 64,
                        token="b" * 64,
                        active_timeout_s=active_s,
                    )
                )
            except (OSError, ValueError) as exc:
                receipts.append(dict(host_error=type(exc).__name__))

    thread = threading.Thread(target=host)
    thread.start()
    return thread


def _link(short_path, **bounds):
    from aisle.harness.p3_dora_host import TaskLink

    return TaskLink(
        short_path / "s", session_id="fixture", source_sha256="a" * 64, token="b" * 64, **bounds
    )


def test_active_clock_starts_at_the_first_task_event_not_at_construction(short_path):
    """TRT-10, CON-5: startup has its own bound; the active bound counts from the first event."""
    receipts, transport = [], _Gated()
    with _link(short_path, timeout_s=1, startup_timeout_s=30) as link:
        built = time.monotonic()
        thread = _host(link, transport, receipts, startup_s=30, active_s=20)
        link.accept()
        assert link.ready is False and link.deadline - built >= 29
        time.sleep(1.2)  # longer than the active bound, still inside startup
        transport.gate.release()
        assert link.next_event() == ("human_msg", "x", {"t": 1})
        assert link.ready is True
        active = link.deadline
        assert 0 < active - time.monotonic() <= 1, "the deadline is now the active bound"
        # the next event is never released: the active bound, not startup, ends the call
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            link.next_event()
        assert time.monotonic() - started < 5 and link.deadline == active
        transport.gate.release()
        assert link.shutdown("worker-timeout") is True
        thread.join(5)
    assert receipts[0]["termination"] == "controller_closed"
    assert receipts[0]["reason"] == "worker-timeout"


def test_startup_bound_ends_a_chain_whose_first_event_never_arrives(short_path):
    """TRT-10: a simulator that never becomes ready is bounded by startup, not by the active cap."""
    receipts, transport = [], _Gated()
    with _link(short_path, timeout_s=60, startup_timeout_s=1.5) as link:
        thread = _host(link, transport, receipts, startup_s=30, active_s=60)
        link.accept()
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            link.next_event()
        assert time.monotonic() - started < 10 and link.ready is False
        transport.gate.release()
        assert link.shutdown("startup-timeout") is True
        thread.join(5)
    assert receipts[0]["termination"] == "controller_closed"
    assert receipts[0]["reason"] == "startup-timeout"


def test_a_lapsed_startup_deadline_is_not_renewed_by_a_late_first_event():
    """TRT-10: the active clock cannot start after startup has already run out."""
    from aisle.harness.p3_dora_host import Channel

    now = [100.0]
    left, right = socket.socketpair()
    try:
        channel = Channel(left, deadline=110.0, clock=lambda: now[0])
        now[0] = 111.0
        with pytest.raises(TimeoutError):
            channel.start_active(300)
        assert channel.deadline == 110.0
        now[0] = 105.0
        channel.start_active(300)
        assert channel.deadline == 405.0
    finally:
        left.close()
        right.close()


class _Clocked(_Scripted):
    """Scripted channel that records when the host moves to the active deadline."""

    def __init__(self, requests):
        super().__init__(requests)
        self.active = []

    def start_active(self, timeout_s):
        self.active.append((timeout_s, len(self.sent)))


class _Events:
    termination, discarded_after_cleanup, closed = "open", 0, False

    def next_event(self):
        return ["tick", None, {}]


def test_host_moves_to_its_active_deadline_once_before_the_first_event_reply():
    """TRT-10: the host's active bound starts when the first task event exists, exactly once."""
    from aisle.harness.p3_dora_host import serve

    requests = [{"operation": "next"}] * 3 + [{"operation": "close", "reason": "done"}]
    channel = _Clocked(requests)
    serve(
        channel,
        _Events(),
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        active_timeout_s=42,
    )
    # one hello frame had been sent; the first event reply had not
    assert channel.active == [(42, 1)]


def test_host_that_ends_before_any_event_never_starts_the_active_clock():
    """TRT-10: exhaustion during startup leaves the startup deadline in force."""
    from aisle.harness.p3_dora_host import serve

    channel = _Clocked([{"operation": "next"}])
    serve(
        channel,
        _Ended(),
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        active_timeout_s=42,
    )
    assert channel.active == []


@pytest.mark.parametrize("value", [0, 601, True, float("inf"), "5", None])
def test_link_refuses_an_invalid_startup_bound(short_path, value):
    """CON-5: the startup bound is explicit and capped; it is never defaulted."""
    from aisle.harness.p3_dora_host import TaskLink

    with pytest.raises(ValueError, match="startup"):
        TaskLink(
            short_path / "s",
            session_id="fixture",
            source_sha256="a" * 64,
            token="b" * 64,
            timeout_s=1,
            startup_timeout_s=value,
        )
    assert not (short_path / "s").exists()


def _host_config(tmp_path, short_path, **changes):
    from aisle.harness.p3_dora_host import source_hashes

    config = dict(
        version=2,
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        socket=str(short_path / "s"),
        output=str(tmp_path / "host-result.json"),
        timeout_s=0.4,
        startup_timeout_s=3,
        turn_epoch=7,
        source_hashes=source_hashes(),
    )
    raw = json.dumps({**config, **changes}).encode()
    path = tmp_path / "host-config.json"
    path.write_bytes(raw)
    return path, hashlib.sha256(raw).hexdigest()


class _RawNode:
    """Stand-in for the dora node: scripted events, then it blocks like an idle graph."""

    def __init__(self, events, release, late=()):
        self.events, self.release, self.late, self.sent = events, release, late, []

    def __iter__(self):
        yield from self.events
        self.release.wait(10)
        yield from self.late

    def send_output(self, topic, value, metadata):
        self.sent.append((topic, value.to_pylist(), metadata))


def _run_host_thread(monkeypatch, path, digest, raw, *, grace=5.0):
    from aisle.harness.p3_dora_host import run_host

    for name, value in dict(
        AISLE_LOCKSTEP="1",
        AISLE_TURN_NODE="task",
        AISLE_TURN_OUTPUTS="robot_msg,target_request,return_request,episode_feedback,turn_done",
    ).items():
        monkeypatch.setenv(name, value)
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            run_host(path, digest, raw_node_factory=lambda: raw, close_grace_s=grace)
        )
    )
    thread.start()
    return thread, results


def _turn(turn, inputs=(), *, step_ns=1_000_000_000, epoch=7):
    """One coordinator turn with its task inputs; a one-second step also yields a tick."""
    import pyarrow as pa

    stamp = dict(turn_epoch=epoch, turn_id=turn, sim_time_ns=turn * step_ns, env_id=0)
    rows = [
        dict(type="INPUT", id=topic, value=value, metadata=dict(stamp, seq=turn + 1, **extra))
        for topic, value, extra in inputs
    ]
    names = sorted(row["id"] for row in rows)
    closing = dict(
        type="INPUT",
        id="turn",
        value=pa.array([turn], type=pa.uint64()),
        metadata=dict(
            stamp, target_node="task", expected_inputs=names, expected_counts=[1] * len(names)
        ),
    )
    return [*rows, closing]


def _reset_turn(turn=0, **extra):
    import pyarrow as pa

    return _turn(turn, [("reset_done", pa.array([1], type=pa.uint32()), extra)])


def test_host_process_outlives_the_controller_bound_to_acknowledge_its_close(
    tmp_path, short_path, monkeypatch
):
    """TRT-9/10: through run_host, a controller timeout is delivered and retained by name."""
    from aisle.harness.p3_dora_host import TaskLink

    path, digest = _host_config(tmp_path, short_path)
    release = threading.Event()
    with TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.4,
        startup_timeout_s=3,
    ) as link:
        thread, results = _run_host_thread(
            monkeypatch, path, digest, _RawNode(_reset_turn(), release, late=_turn(1))
        )
        link.accept()
        assert link.next_event()[0] == "reset_done"
        # the graph goes quiet: the controller's active bound ends the call
        with pytest.raises(TimeoutError):
            link.next_event()
        release.set()
    thread.join(5)
    assert not thread.is_alive()
    retained = json.loads((tmp_path / "host-result.json").read_text())
    assert retained == results[0] and retained["ok"] is False
    assert retained["termination"] == "controller_closed"
    assert retained["reason"] == "controller-timeout"
    assert retained["physical_completion"] == "unknown"


def test_host_side_startup_timeout_is_retained_as_a_named_failure(
    tmp_path, short_path, monkeypatch
):
    """TRT-10, HAR-4: a host whose controller goes silent stops at its own bound with a receipt."""
    from aisle.harness.p3_dora_host import TaskLink

    path, digest = _host_config(tmp_path, short_path, startup_timeout_s=1.5)
    release = threading.Event()
    link = TaskLink(
        short_path / "s",
        session_id="fixture",
        source_sha256="a" * 64,
        token="b" * 64,
        timeout_s=0.4,
        startup_timeout_s=3,
    )
    try:
        raw = _RawNode([], release)
        thread, results = _run_host_thread(monkeypatch, path, digest, raw, grace=0.2)
        link.accept()
        # the controller never asks for an event; the host's startup bound must end it
        thread.join(8)
        assert not thread.is_alive()
    finally:
        release.set()
        link.close()
    retained = json.loads((tmp_path / "host-result.json").read_text())
    assert retained == results[0] and retained["ok"] is False
    assert "deadline exhausted" in retained["error"]
    assert retained["provider_calls"] == retained["measured_sessions"] == 0
