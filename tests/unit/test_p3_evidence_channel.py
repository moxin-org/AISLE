"""The P3 evidence RPC over a participant-writable file channel."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_p3_evidence import run_fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from p3_evidence import digest, export_policy  # noqa: E402
from p3_evidence_channel import HELPER_SOURCE, EvidenceChannel  # noqa: E402
from p3_mock_session import EvidenceSession  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.fixture
def served(tmp_path):
    """A channel directory served from a real evidence session; yields a factory."""
    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    opened = []

    def start(arm="trace", calls=8, **limits):
        index = len(opened)
        channel = tmp_path / f"channel-{index}"
        channel.mkdir()
        session = EvidenceSession(
            bundle=bundle,
            manifest_sha256=digest(bundle / "manifest.json"),
            arm=arm,
            session_id=f"fixture-{index}",
            output=tmp_path / f"private-{index}",
            max_calls=calls,
        )
        service = EvidenceChannel(channel, session, **limits)
        service.__enter__()
        opened.append((service, session))
        return channel, service, session

    yield start
    for service, session in opened:
        service.__exit__(None, None, None)
        session.close()


def ask(channel, operation, arguments="{}"):
    helper = channel.parent / "evidence.py"
    helper.write_bytes(HELPER_SOURCE)
    done = subprocess.run(
        [sys.executable, "-I", "-S", str(helper), operation, arguments],
        env={"P3_EVIDENCE_CHANNEL": str(channel)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    return json.loads(done.stdout)


def wait_for(path, seconds=10):
    """The complete response at path; the controller creates the file before writing it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().endswith("\n"):
            return json.loads(path.read_text())
        time.sleep(0.02)
    raise AssertionError(f"no response at {path.name}")


def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.02)
    return condition()


def valid(identity):
    request = dict(operation="artifacts", arguments={})
    return json.dumps(dict(id=identity, request=request)).encode() + b"\n"


def journal(tmp_path, index=0):
    lines = (tmp_path / f"private-{index}/events.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_helper_round_trip_and_the_authoritative_journal_stays_private(tmp_path, served):
    """HAR-4, TRT-6: the participant gets its answer; the retained record is the controller's."""
    channel, service, session = served()
    answer = ask(channel, "journal", '{"limit": 2}')
    assert answer["ok"] and len(answer["records"]) == 2
    rows = journal(tmp_path)
    assert [r["kind"] for r in rows] == ["request", "response"]
    assert rows[0]["request"] == dict(operation="journal", arguments=dict(limit=2))
    assert rows[1]["response"] == answer
    # nothing the participant can read names a controller path
    visible = "".join(p.read_text() for p in channel.iterdir())
    assert str(tmp_path) not in visible and service.error is None


def test_the_history_grant_is_the_only_difference_between_the_arms(tmp_path, served):
    """TRT-4, TRT-12: same helper, same raw answers; only `history` depends on the arm."""
    trace, _, _ = served(arm="trace")
    history, _, _ = served(arm="history")
    raw = '{"endpoint": "ik-trajectory/joint_cmd", "limit": 2}'
    assert ask(trace, "raw", raw) == ask(history, "raw", raw)
    assert ask(trace, "artifacts") == ask(history, "artifacts")
    assert ask(trace, "history") == dict(ok=False, error="evidence_request_refused")
    assert ask(history, "history")["ok"] is True


@pytest.mark.parametrize(
    "body",
    [
        b"not json\n",
        b'{"id": "X", "request": {"operation": "artifacts", "arguments": {}}}\n',
        b'{"id": "%s", "id": "%s", "request": {"operation": "artifacts", "arguments": {}}}\n',
        b'{"id": "%s", "request": {"operation": "artifacts", "arguments": {}}, "extra": 1}\n',
        b'{"id": "%s", "request": {"operation": "shell", "arguments": {}}}\n',
        b'{"id": "%s", "request": {"operation": "artifacts", "arguments": {}}}'
        + b" " * 5000
        + b"\n",
    ],
    ids=["not-json", "other-id", "duplicate-field", "extra-field", "undeclared", "oversized"],
)
def test_malformed_requests_are_refused_and_still_cost_budget(tmp_path, served, body):
    """TRT-9, CON-5: a bad request is answered with a refusal and counted, never executed."""
    channel, service, session = served()
    identity = "a" * 32
    text = body.replace(b"%s", identity.encode())
    (channel / f"{identity}.request.json").write_bytes(text)
    reply = wait_for(channel / f"{identity}.response.json")
    assert reply == dict(
        request_id=identity, response=dict(ok=False, error="evidence_request_refused")
    )
    assert session.calls == 1 and session.refused == 1 and service.error is None


def test_a_valid_request_reached_through_a_link_is_refused(tmp_path, served):
    """TRT-6, TRT-9: only single-link regular files in the channel are requests."""
    channel, service, session = served()
    first, second, third, fourth = ("b" * 32, "c" * 32, "d" * 32, "e" * 32)
    for identity in (first, second):
        (tmp_path / identity).write_bytes(valid(identity))
    os.symlink(tmp_path / first, channel / f"{first}.request.json")
    os.link(tmp_path / second, channel / f"{second}.request.json")
    os.mkfifo(channel / f"{third}.request.json")
    (channel / f"{fourth}.request.json").mkdir()
    for identity in (first, second, third, fourth):
        assert wait_for(channel / f"{identity}.response.json")["response"]["ok"] is False
    assert session.refused == 4 and service.error is None
    # what the links pointed at never reached the session
    assert all(r["request"] is None for r in journal(tmp_path)[::2])
    # the same bytes as a plain file are served
    (channel / f"{'f' * 32}.request.json").write_bytes(valid("f" * 32))
    assert wait_for(channel / f"{'f' * 32}.response.json")["response"]["ok"] is True


def test_a_request_is_answered_once_even_if_rewritten(tmp_path, served):
    """TRT-9: deleting the answer and rewriting the request buys no second call."""
    channel, service, session = served()
    identity = "b" * 32
    (channel / f"{identity}.request.json").write_bytes(valid(identity))
    wait_for(channel / f"{identity}.response.json")
    (channel / f"{identity}.response.json").unlink()
    (channel / f"{identity}.request.json").unlink()
    (channel / f"{identity}.request.json").write_bytes(valid(identity))
    other = "c" * 32
    (channel / f"{other}.request.json").write_bytes(valid(other))
    wait_for(channel / f"{other}.response.json")  # a later scan has happened
    assert not (channel / f"{identity}.response.json").exists() and session.calls == 2


def test_an_unfinished_request_waits_and_costs_nothing_until_complete(tmp_path, served):
    """CON-5: a request without its final newline is not yet a request."""
    channel, service, session = served()
    identity = "b" * 32
    path = channel / f"{identity}.request.json"
    path.write_bytes(valid(identity)[:-1])
    other = "c" * 32
    (channel / f"{other}.request.json").write_bytes(valid(other))
    wait_for(channel / f"{other}.response.json")
    assert session.calls == 1 and not (channel / f"{identity}.response.json").exists()
    with path.open("ab") as stream:
        stream.write(b"\n")
    assert wait_for(channel / f"{identity}.response.json")["response"]["ok"] is True


def test_taking_the_response_name_drops_that_answer_and_nothing_else(tmp_path, served):
    """TRT-9, HAR-4: the participant cannot stop the service; the call stays spent and journaled."""
    channel, service, session = served()
    identity, other = "b" * 32, "c" * 32
    (channel / f"{identity}.response.json").write_text("mine")
    (channel / f"{identity}.request.json").write_bytes(valid(identity))
    assert until(lambda: service.dropped == 1)
    assert (channel / f"{identity}.response.json").read_text() == "mine"
    (channel / f"{other}.request.json").write_bytes(valid(other))
    assert wait_for(channel / f"{other}.response.json")["response"]["ok"] is True
    assert session.calls == 2 and service.error is None
    assert [r["kind"] for r in journal(tmp_path)] == ["request", "response"] * 2


def test_the_call_budget_refuses_every_later_request_and_is_retained(tmp_path, served):
    """HAR-4, TRT-10: past the budget requests are refused promptly and the stop is on record."""
    channel, service, session = served(calls=2)
    assert ask(channel, "artifacts")["ok"] and ask(channel, "artifacts")["ok"]
    refusal = dict(ok=False, error="evidence_request_refused")
    assert ask(channel, "artifacts") == refusal and ask(channel, "artifacts") == refusal
    assert session.budget_stopped and session.calls == 2 and service.error is None
    assert journal(tmp_path)[-1] == dict(kind="stop", reason="call_budget_exhausted")
    assert len(journal(tmp_path)) == 5


def test_an_externally_closed_session_is_refused_not_served(tmp_path, served):
    """TRT-10: closing the session ends evidence access without ending the controller."""
    channel, service, session = served()
    session.close()
    assert ask(channel, "artifacts") == dict(ok=False, error="evidence_request_refused")
    assert service.error is None


def test_flooding_the_channel_stops_the_service_without_serving_the_flood(tmp_path, served):
    """CON-5: the directory has its own entry budget; exceeding it fails closed."""
    channel, service, session = served(calls=1)
    for index in range(service.max_entries + 1):
        (channel / f"junk-{index}").write_text("x")
    assert until(lambda: service.error is not None)
    assert "entry budget" in service.error and session.calls == 0


def test_a_used_channel_directory_is_refused_and_leaves_nothing_open(tmp_path, served):
    """CON-5: a channel is bound to one fresh directory; a failed start can be exited."""
    channel, _, session = served()
    (channel / "leftover").write_text("x")
    service = EvidenceChannel(channel, session)
    with pytest.raises(ValueError, match="fresh"):
        service.__enter__()
    assert service.fd is None
    service.__exit__(None, None, None)


def test_helper_reports_arguments_that_are_not_json(tmp_path, served):
    """CON-8: the helper always prints one JSON object."""
    channel, _, session = served()
    assert ask(channel, "journal", "{oops") == dict(ok=False, error="evidence_arguments_not_json")
    assert session.calls == 0


def test_an_oversized_response_is_refused_with_its_size_and_costs_the_call(tmp_path, served):
    """TRT-7, HAR-4: a response the front end could not carry is refused, not delivered."""
    channel, service, session = served(max_response=400)
    answer = ask(channel, "journal", '{"offset": 0, "limit": 200}')
    assert answer["ok"] is False and answer["error"] == "evidence_response_too_large"
    assert answer["limit"] == 400 and answer["bytes"] > 400
    assert service.oversized == 1 and service.served == 1
    assert session.calls == 1


def test_the_default_response_bound_leaves_room_under_the_front_end_line_limit():
    """HAR-4: even a fully escaped response stays under the 64 KiB protocol line."""
    from p3_evidence_channel import MAX_RESPONSE

    assert 2 * MAX_RESPONSE + 8192 < 65536
