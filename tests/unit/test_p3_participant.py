"""The P3 participant session core against a scripted app server; no provider, no Codex."""

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest
from test_p3_evidence import run_fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import p3_participant  # noqa: E402
from p3_evidence import export_policy  # noqa: E402
from p3_participant import run_participant  # noqa: E402

pytestmark = pytest.mark.unit

# Speaks just enough of the app-server protocol for one turn. `mode` picks what
# the scripted participant does between the turn starting and completing.
SERVER = textwrap.dedent(
    """
    import json, os, subprocess, sys, time
    mode = sys.argv[1]
    def note(method, **params):
        params = {"threadId": "thread", **params}
        print(json.dumps({"method": method, "params": params}), flush=True)
    for raw in sys.stdin:
        row = json.loads(raw)
        if "id" not in row:
            continue
        result = {}
        if row["id"] == "thread":
            result = {"thread": {"id": "thread"}}
        if row["id"] == "turn":
            result = {"turn": {"id": "turn"}}
        print(json.dumps({"id": row["id"], "result": result}), flush=True)
        if row["id"] != "turn":
            continue
        note("turn/started", turn={"id": "turn"})
        answers = []
        for operation in ("artifacts", "history"):
            done = subprocess.run([sys.executable, "-I", "evidence.py", operation],
                                  capture_output=True, text=True)
            answers.append(json.loads(done.stdout)["ok"])
        if mode == "slow":
            time.sleep(60)
        if mode != "no-worker":
            with open("worker.py", "w") as stream:
                stream.write("# answers %s\\n" % answers)
        if mode == "link":
            os.remove("worker.py")
            os.symlink("evidence.py", "worker.py")
        if mode == "big":
            with open("junk", "wb") as stream:
                stream.write(b"x" * 4096)
        if mode == "hidden":
            os.mkdir("hidden")
            os.chmod("hidden", 0)
        if mode == "helper":
            os.remove("evidence.py")
            with open("evidence.py", "w") as stream:
                stream.write("# replaced\\n")
        if mode == "late" and os.fork() == 0:
            # same process group as the front end: must die with it
            time.sleep(2.5)
            with open("worker.py", "w") as stream:
                stream.write("# late\\n")
            os._exit(0)
        tokens = 500 if mode == "tokens" else 30
        total = {"inputTokens": tokens, "cachedInputTokens": 0, "outputTokens": 5,
                 "reasoningOutputTokens": 0, "totalTokens": tokens + 5}
        note("thread/tokenUsage/updated", turnId="turn",
             tokenUsage={"total": total, "last": dict(total)})
        note("turn/completed", turn={"id": "turn", "status": "completed"})
    """
)


@pytest.fixture
def bundle(tmp_path):
    path = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), path)
    return path


def options(tmp_path, bundle, name, mode="write", **changes):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    work = (tmp_path / f"work-{name}").resolve()
    work.mkdir()
    return {
        **dict(
            argv=[sys.executable, "-I", str(script), mode],
            env={"PATH": os.defpath},
            work=work,
            private=tmp_path / f"private-{name}",
            binding={"base_url": "http://127.0.0.1:9/v1", "requires_openai_auth": False},
            bundle=bundle,
            arm="trace",
            session_id=f"session-{name}",
            prompt="Read the evidence with evidence.py and write worker.py.",
            model="fixture-model",
            token_ceiling=400,
            wall_s=20,
            tool_ceiling=8,
            evidence_calls=8,
        ),
        **changes,
    }


def retained(tmp_path, name):
    return json.loads((tmp_path / f"private-{name}/participant.json").read_text())


def test_a_scripted_participant_reads_evidence_and_its_worker_is_captured(tmp_path, bundle):
    """TRT-10, HAR-4: one session through the real relay runner leaves one complete record."""
    chosen = options(tmp_path, bundle, "a", arm="history")
    record = run_participant(**chosen)
    assert record["ok"] and record["stop"] == "agent_done" and record["error"] is None
    assert (chosen["work"] / "worker.py").read_text() == "# answers [True, True]\n"
    assert record["worker_bytes"] == 23 and len(record["worker_sha256"]) == 64
    assert record["evidence"] == dict(calls=2, refused=0, budget_stopped=False)
    assert record["channel"] == dict(served=2, dropped=0) and record["problems"] == []
    assert record["dispatch"]["attempts"] == 0 and record["helper_intact"] is True
    assert record["measured_session"] is False
    assert record == retained(tmp_path, "a")
    assert record["references"]["provider"]["failure"] is None
    protocol = record["references"]["protocol"]
    assert protocol["dynamic_calls"] == 0 and "invocation.json" in protocol["artifacts"]
    assert record["frontend"]["stream_complete"] is True and record["frontend"]["tokens"] == 35
    private = tmp_path / "private-a"
    assert {p.name for p in private.iterdir()} >= {"dispatch", "provider", "protocol", "evidence"}


def test_the_arms_get_the_same_session_and_differ_only_in_the_history_answer(tmp_path, bundle):
    """TRT-4, TRT-12: everything the front end is launched with is identical across arms."""
    seen = {}

    def run(**kwargs):
        seen[kwargs["dispatch"].session_id] = kwargs
        return p3_participant.run_provider_app_server(**kwargs)

    slots = dict(history="s0", trace="s1")
    records = {
        arm: run_participant(**options(tmp_path, bundle, slot, arm=arm, run=run))
        for arm, slot in slots.items()
    }

    def launch(slot):
        kwargs = seen[f"session-{slot}"]
        names = ("argv", "env", "thread_params", "input_items", "binding", "timeout_s")
        chosen = {k: kwargs[k] for k in (*names, "token_ceiling", "reservation")}
        chosen.update(cwd=str(kwargs["cwd"]), delegated=sorted(kwargs["delegated_tools"]))
        text = json.dumps(chosen, sort_keys=True)
        assert "history" not in text and "trace" not in text
        return text.replace(f"work-{slot}", "work")

    assert launch("s0") == launch("s1")
    for name in ("prompt_sha256", "helper_sha256", "budgets", "model"):
        assert records["history"][name] == records["trace"][name]
    assert (tmp_path / "work-s0/worker.py").read_text() == "# answers [True, True]\n"
    assert (tmp_path / "work-s1/worker.py").read_text() == "# answers [True, False]\n"
    assert records["trace"]["evidence"]["refused"] == 1 and records["trace"]["ok"]


@pytest.mark.parametrize(
    "mode,changes,stop",
    [
        ("tokens", {}, "token_budget"),
        ("slow", dict(wall_s=3), "wall_deadline"),
    ],
)
def test_a_budget_stop_is_retained_as_a_failed_session(tmp_path, bundle, mode, changes, stop):
    """HAR-4, TRT-10: token and wall ceilings end the session; it is recorded, not raised."""
    record = run_participant(**options(tmp_path, bundle, "b", mode=mode, **changes))
    assert record["ok"] is False and record["stop"] == stop
    assert record == retained(tmp_path, "b")
    # a worker left behind is still hashed, and the session is still not ok
    assert (record["worker_sha256"] is not None) == (mode == "tokens")
    assert record["references"]["protocol"]["failure"] is not None


@pytest.mark.parametrize("mode", ["no-worker", "link"])
def test_a_session_without_a_capturable_worker_is_not_ok(tmp_path, bundle, mode):
    """TRT-9: a missing worker, or a link in its place, is refused at capture."""
    record = run_participant(**options(tmp_path, bundle, "c", mode=mode))
    assert record["stop"] == "agent_done" and record["ok"] is False
    assert record["worker_sha256"] is None and "generated source" in record["worker_error"]


def test_the_participant_is_offered_no_controller_tool(tmp_path, bundle):
    """TRT-6, MON-13: no dynamic tool is declared, and a call to one fails the session."""
    seen = {}

    def run(**kwargs):
        seen.update(kwargs)
        kwargs["handle_call"]({"tool_name": "harness.run"}, {})

    record = run_participant(**options(tmp_path, bundle, "d", run=run))
    assert seen["thread_params"]["dynamicTools"] == [] and seen["delegated_tools"] == set()
    assert record["ok"] is False and record["stop"] == "failure"
    assert "no controller tools" in record["error"]


def test_a_relay_deadline_is_a_wall_stop_and_other_errors_are_failures(tmp_path, bundle):
    """HAR-4: the relay names its deadline only by exception type; that is still the wall stop."""

    def relay_deadline(**_):
        raise ValueError("provider relay failed: TimeoutError")

    def broken(**_):
        raise RuntimeError("boom")

    first = run_participant(**options(tmp_path, bundle, "t1", run=relay_deadline))
    second = run_participant(**options(tmp_path, bundle, "t2", run=broken))
    assert first["stop"] == "wall_deadline" and not first["ok"]
    assert second["stop"] == "failure" and second["error"] == "RuntimeError: boom"
    assert second == retained(tmp_path, "t2")


def test_storage_above_the_bound_fails_the_session_and_says_why(tmp_path, bundle, monkeypatch):
    """CON-5: the participant's storage is bounded after the fact."""
    fine = run_participant(**options(tmp_path, bundle, "e0"))
    monkeypatch.setattr(p3_participant, "MAX_WORK_BYTES", fine["work_bytes"] + 2048)
    assert run_participant(**options(tmp_path, bundle, "e1"))["ok"]
    record = run_participant(**options(tmp_path, bundle, "e2", mode="big"))
    assert record["stop"] == "agent_done" and not record["ok"]
    assert record["problems"] == ["work directory exceeds its storage bound"]


def test_a_directory_the_controller_cannot_measure_fails_the_session(tmp_path, bundle):
    """CON-5: hiding files from the storage measurement is not a way around it."""
    chosen = options(tmp_path, bundle, "h", mode="hidden")
    record = run_participant(**chosen)
    (chosen["work"] / "hidden").chmod(0o700)
    assert not record["ok"] and record["problems"] == ["work directory unreadable: PermissionError"]


def test_a_replaced_helper_is_recorded(tmp_path, bundle):
    """TRT-4: the record says whether the fixed helper was still in place at the end."""
    record = run_participant(**options(tmp_path, bundle, "r", mode="helper"))
    assert record["helper_intact"] is False


def test_the_front_end_process_group_is_dead_before_the_worker_is_read(tmp_path, bundle):
    """TRT-9, MON-13: a child left in the front end's group cannot rewrite the captured worker."""
    import time

    chosen = options(tmp_path, bundle, "l", mode="late")
    record = run_participant(**chosen)
    time.sleep(2)  # past the child's delay; the runner's own grace is one second
    assert (chosen["work"] / "worker.py").read_text() == "# answers [True, False]\n"
    assert record["ok"] and record["worker_bytes"] == 24


def test_a_failure_before_launch_is_still_retained_with_its_reason(tmp_path, bundle):
    """HAR-4: once the controller directory exists, every outcome leaves a record."""
    chosen = options(tmp_path, bundle, "m", run=lambda **_: pytest.fail("launched"))
    (bundle / "manifest.json").unlink()
    record = run_participant(**chosen)
    assert record["stop"] == "failure" and "FileNotFoundError" in record["error"]
    assert record == retained(tmp_path, "m") and not record["ok"]


def test_a_record_that_cannot_be_serialised_is_retained_without_the_front_end_part(
    tmp_path, bundle
):
    """HAR-4: an unexpected front-end result cannot cost the session its record."""
    record = run_participant(**options(tmp_path, bundle, "n", run=lambda **_: {"x": object()}))
    assert record["frontend"] is None and not record["ok"]
    assert record["problems"] == ["front-end record was not retainable"]
    assert record == retained(tmp_path, "n")


def test_an_interrupt_is_recorded_and_then_raised(tmp_path, bundle):
    """HAR-4: stopping the controller does not lose the session."""

    def interrupted(**_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_participant(**options(tmp_path, bundle, "k", run=interrupted))
    assert retained(tmp_path, "k")["stop"] == "interrupted"


@pytest.mark.parametrize(
    "changes,message",
    [
        (dict(token_ceiling=400_001), "token ceiling"),
        (dict(wall_s=9001), "deadline"),
        (dict(prompt=""), "prompt"),
        (dict(thread=dict(model="other")), "fixed binding"),
        (dict(thread=dict(dynamicTools=[1])), "fixed binding"),
        (dict(arm="typed"), "session binding"),
        (dict(session_id="a/b"), "session binding"),
        (dict(tool_ceiling=0), "tool ceiling"),
        (dict(evidence_calls=101), "evidence call budget"),
    ],
)
def test_bindings_outside_the_draft_envelope_are_refused_before_launch(
    tmp_path, bundle, changes, message
):
    """CON-5, TRT-4: ceilings above the draft, and restated thread bindings, never launch."""
    chosen = options(tmp_path, bundle, "f", run=lambda **_: pytest.fail("launched"), **changes)
    with pytest.raises(ValueError, match=message):
        run_participant(**chosen)
    assert not chosen["private"].exists()


def test_directories_must_be_fresh_canonical_and_separate(tmp_path, bundle):
    """TRT-6: the participant gets neither the controller's records nor the raw bundle."""
    chosen = options(tmp_path, bundle, "g", run=lambda **_: pytest.fail("launched"))
    with pytest.raises(ValueError, match="separate"):
        run_participant(**{**chosen, "private": chosen["work"] / "private"})
    inside = bundle / "work"
    inside.mkdir()
    with pytest.raises(ValueError, match="separate"):
        run_participant(**{**chosen, "work": inside.resolve()})
    inside.rmdir()
    (tmp_path / "redirect").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="canonical"):
        run_participant(**{**chosen, "private": tmp_path / "redirect/private-g"})
    (chosen["work"] / "worker.py").write_text("planted")
    with pytest.raises(ValueError, match="fresh"):
        run_participant(**chosen)
    assert not chosen["private"].exists()
