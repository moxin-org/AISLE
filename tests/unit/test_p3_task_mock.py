"""Generated T4 task worker over real framed pipes; OS confinement is acceptance-tested."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_p3_evidence import run_fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from p3_evidence import digest, export_policy
from p3_isolated_mock import capture_generated_source, supervise_client
from p3_mock_session import EvidenceSession
from p3_task_mock import WORKER_SOURCE, ScriptedTaskTransport, main, participant_source

from aisle.harness.p3_task_boundary import TaskSession

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("arm", ["history", "trace"])
def test_generated_worker_controls_public_t4_sequence_through_host(tmp_path, arm):
    """TC-6/7/8; HAR-4: real worker pipes retain public requests and correlated completions."""
    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    transport = ScriptedTaskTransport()
    with EvidenceSession(
        bundle=bundle,
        manifest_sha256=digest(bundle / "manifest.json"),
        arm=arm,
        session_id="unit-worker",
        output=tmp_path / "evidence",
    ) as evidence:
        with TaskSession(
            evidence=evidence,
            transport=transport,
            output=tmp_path / "task",
            source_sha256="a" * 64,
            medicines=["a", "b"],
        ) as service:
            with (tmp_path / "stderr").open("wb") as stderr:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", WORKER_SOURCE.decode()],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=stderr,
                    start_new_session=True,
                )
                result = supervise_client(process, service, tmp_path / "rpc", timeout_s=5)
            assert result["ok"], (result, (tmp_path / "stderr").read_text())
    assert [r["topic"] for r in transport.sent] == [
        "robot_msg",
        "target_request",
        "robot_msg",
        "return_request",
        "target_request",
    ]
    log = [json.loads(line) for line in (tmp_path / "task/events.jsonl").read_text().splitlines()]
    public = [row["response"] for row in log if row["kind"] == "response"]
    assert "PRIVATE-SENTINEL" not in json.dumps(public)
    assert "physical_completion" in json.dumps(public)
    assert all("episode_result" not in json.dumps(r) for r in public)
    summary = json.loads((tmp_path / "task/summary.json").read_text())
    assert summary["motion_requests"] == 3 and summary["input_exhausted"]
    assert summary["measured_sessions"] == 0


def test_participant_captures_task_worker_source_without_host_execution(tmp_path):
    """TRT-6/9; HAR-4: the participant produces a distinct worker artifact for later capture."""
    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    home = tmp_path / "home"
    home.mkdir()
    with EvidenceSession(
        bundle=bundle,
        manifest_sha256=digest(bundle / "manifest.json"),
        arm="trace",
        session_id="unit-participant",
        output=tmp_path / "evidence",
    ) as evidence:
        with (tmp_path / "stderr").open("wb") as stderr:
            process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", participant_source().decode()],
                cwd=home,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
                start_new_session=True,
            )
            result = supervise_client(process, evidence, tmp_path / "rpc", timeout_s=5)
        assert result["ok"], result
    assert process.poll() == 0
    assert capture_generated_source(home) == WORKER_SOURCE


def test_mock_cli_refuses_invalid_bundle_as_json(tmp_path, capsys):
    """CON-8: a bad evidence binding cannot start a process or yield a scored result."""
    assert main(["--bundle", str(tmp_path / "missing"), "--out", str(tmp_path / "out")]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and result["measured_sessions"] == 0
    assert not (tmp_path / "out").exists()


ASKS_THEN = """
import json, struct, sys, time
def call(operation):
    request = {"operation": operation, "arguments": {}}
    body = json.dumps({"kind": "call", "request": request}).encode()
    sys.stdout.buffer.write(struct.pack(">I", len(body)) + body)
    sys.stdout.buffer.flush()
    size = struct.unpack(">I", sys.stdin.buffer.read(4))[0]
    return json.loads(sys.stdin.buffer.read(size))
call("next")
"""


def _ran_out(tmp_path, worker_tail, transport, clock=None):
    """One worker run to its limit through the real supervisor and task session; the outcome."""
    from aisle.harness.p3_chain_outcome import chain_outcome

    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    source = (ASKS_THEN + worker_tail).encode()
    options = {} if clock is None else dict(clock=clock)
    with EvidenceSession(
        bundle=bundle,
        manifest_sha256=digest(bundle / "manifest.json"),
        arm="trace",
        session_id="unit-stall",
        output=tmp_path / "evidence",
    ) as evidence:
        try:
            with TaskSession(
                evidence=evidence,
                transport=transport,
                output=tmp_path / "task",
                source_sha256="a" * 64,
                medicines=["a", "b"],
                **options,
            ) as service:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", source.decode()],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                result = supervise_client(process, service, tmp_path / "rpc", timeout_s=1)
        except ValueError:
            pass  # the session names its own early end; the summary is what is judged
    assert result["ok"] is False
    summary = json.loads((tmp_path / "task/summary.json").read_text())
    chain = dict(
        chain_id="chain-0",
        host_receipt=dict(ok=False, source_sha256="a" * 64, error="transport stopped"),
        session_summary=summary,
        worker=dict(
            ok=False,
            source_sha256="a" * 64,
            exit_code=result["returncode"],
            error=result["error"],
        ),
        seeds=[1],
        records=[],
        timing=dict(startup_s=0.0, active_s=result["elapsed_s"], acceptance_s=0.0, cleanup_s=0.0),
    )
    envelope = dict(startup_s=60.0, active_s=1.0, acceptance_s=120.0, cleanup_s=30.0)
    return chain_outcome(candidate_sha256="a" * 64, chain=chain, envelope=envelope), summary


def test_a_worker_that_goes_silent_is_a_participant_failure_through_the_real_supervisor(tmp_path):
    """HAR-4, TRT-9: the records a real silent worker leaves are judged as its own failure."""
    outcome, summary = _ran_out(tmp_path, "time.sleep(30)\n", ScriptedTaskTransport())
    assert summary["open_call"] is None
    assert outcome["classification"] == "participant_failure"


def test_a_worker_left_waiting_on_a_quiet_transport_is_an_exclusion_through_the_real_supervisor(
    tmp_path,
):
    """HAR-4, TRT-9: a timeout inside an unanswered call is not blamed on the worker."""

    class GoesQuiet(ScriptedTaskTransport):
        asked = 0

        def next_event(self):
            self.asked += 1
            if self.asked > 1:
                time.sleep(1.2)
                raise TimeoutError("timed out")
            return super().next_event()

    # the second call is seen to start at 10 s and the session to end at 250 s
    ticks = iter([0.0, 10.0])
    outcome, summary = _ran_out(
        tmp_path, 'call("next")\n', GoesQuiet(), clock=lambda: next(ticks, 250.0)
    )
    assert summary["open_call"] == dict(call=2, waited_s=240.0)
    assert outcome["classification"] == "infrastructure_exclusion"
