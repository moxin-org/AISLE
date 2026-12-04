"""One P3 session: participant, captured worker, held-out chains, one record."""

import functools
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from p3_session import run_session  # noqa: E402

pytestmark = pytest.mark.unit

WORKER = b"# generated worker\n"


def participant(ok=True, stop="agent_done", claimed=WORKER, written=WORKER):
    def run(*, work, private, bundle, arm, session_id):
        # what run_participant itself requires of its directories
        assert work.resolve() == work and not any(work.iterdir())
        assert private.parent.resolve() / private.name == private and not private.exists()
        if written is not None:
            (work / "worker.py").write_bytes(written)
        return dict(
            ok=ok,
            stop=stop,
            error=None,
            problems=[],
            worker_sha256=hashlib.sha256(claimed).hexdigest(),
            evidence=dict(calls=3, refused=0, budget_stopped=False),
            arm=arm,
        )

    return run


class Chains:
    """Stand-in chain launcher; `plan` maps a seed to an outcome or an exception."""

    def __init__(self, plan=None, cost_s=0, clock=None):
        self.plan, self.calls, self.cost_s, self.clock = plan or {}, [], cost_s, clock

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        # what prepare_chain requires: a canonical fresh directory with an existing parent
        assert kwargs["work"].resolve() == kwargs["work"]
        kwargs["work"].mkdir(mode=0o700)
        if self.clock is not None:
            self.clock.now += self.cost_s
        outcome = self.plan.get(kwargs["seed"], "success")
        if isinstance(outcome, Exception):
            raise outcome
        if not isinstance(outcome, str):
            return outcome
        return dict(
            classification=outcome,
            reached_task=outcome != "infrastructure_exclusion",
            worker_ok=outcome != "infrastructure_exclusion",
            guard_traversal=dict(guard_traversal_verified=True),
        )


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def session(tmp_path, name="s", **changes):
    chosen = dict(
        root=tmp_path,
        out=tmp_path / f"out-{name}",
        socket_dir=tmp_path / "sock",
        workspace=tmp_path / f"spaces-{name}",
        bundle=tmp_path / "bundle",
        arm="trace",
        session_id=f"block1-{name}",
        seeds=[500, 501, 502],
        participant=participant(),
        chain=Chains(),
    )
    chosen.update(changes)
    return run_session(**chosen), chosen


def test_every_assigned_chain_runs_the_captured_worker_once(tmp_path):
    """TRT-8, TRT-10: one attempt per held-out seed, all on the candidate that was captured."""
    record, chosen = session(tmp_path)
    calls = chosen["chain"].calls
    assert record["stop"] == "complete" and record["classifications"] == dict(success=3)
    assert [c["seed"] for c in calls] == [500, 501, 502]
    assert {c["source"] for c in calls} == {WORKER}
    assert record["worker_sha256"] == hashlib.sha256(WORKER).hexdigest()
    assert [c["session_id"] for c in calls] == ["block1-s-c0", "block1-s-c1", "block1-s-c2"]
    assert len({str(c["work"]) for c in calls} | {str(c["workspace"]) for c in calls}) == 6
    assert record == json.loads((chosen["out"] / "session.json").read_text())
    assert record["measured_session"] is False


def test_nothing_the_chains_are_given_names_the_arm_except_the_arm_itself(tmp_path):
    """TRT-4, TRT-12: with slot-named directories, the two arms' chains get identical bindings."""
    launches = {}
    for slot, arm in enumerate(("history", "trace")):
        _, chosen = session(tmp_path / f"slot{slot}", arm=arm, session_id="block1-slot")
        call = dict(chosen["chain"].calls[0])
        assert call.pop("arm") == arm
        text = json.dumps({k: str(v) for k, v in call.items()}, sort_keys=True)
        assert "history" not in text and "trace" not in text
        launches[arm] = text.replace(f"slot{slot}", "slot")
    assert launches["history"] == launches["trace"]


def test_directories_reached_through_a_link_are_made_canonical(tmp_path):
    """TRT-10: the participant and the chains get the canonical paths they require."""
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    record, chosen = session(
        tmp_path, out=tmp_path / "link/out", workspace=tmp_path / "link/spaces"
    )
    assert record["stop"] == "complete" and (tmp_path / "real/out/session.json").is_file()


@pytest.mark.parametrize("stop", ["token_budget", "wall_deadline", "failure"])
def test_a_failed_participant_runs_no_chain_and_is_retained(tmp_path, stop):
    """TRT-10, HAR-4: a budget-stopped session is recorded, not replaced, and runs nothing."""
    record, chosen = session(tmp_path, participant=participant(ok=False, stop=stop))
    assert record["stop"] == "participant_" + stop
    assert record["classifications"] == dict(not_run=3)
    assert chosen["chain"].calls == [] and record["worker_sha256"] is None
    assert (chosen["out"] / "session.json").is_file()


def test_a_worker_that_changed_after_capture_is_never_run(tmp_path):
    """TRT-9: the chains run the captured bytes or nothing."""
    changed = participant(claimed=WORKER, written=b"# rewritten later\n")
    record, chosen = session(tmp_path, participant=changed)
    assert record["stop"] == "worker_changed_after_capture" and chosen["chain"].calls == []


def test_a_physical_failure_is_an_outcome_and_the_session_goes_on(tmp_path):
    """TRT-8: a failed chain is a result of the candidate, not a reason to stop."""
    record, chosen = session(tmp_path, chain=Chains({500: "physical_failure"}))
    assert record["stop"] == "complete" and len(chosen["chain"].calls) == 3
    assert record["classifications"] == dict(physical_failure=1, success=2)


def test_a_worker_that_never_reaches_the_task_does_not_cost_the_other_seeds(tmp_path):
    """TRT-8, TRT-12: a candidate's own failure never changes which chains are scored."""
    record, chosen = session(tmp_path, chain=Chains({500: "infrastructure_exclusion"}))
    assert record["stop"] == "complete" and len(chosen["chain"].calls) == 3
    assert record["chains"][0]["reached_task"] is False
    assert record["classifications"] == dict(infrastructure_exclusion=1, success=2)


@pytest.mark.parametrize("fault", [RuntimeError("no graph"), None, dict(classification=3)])
def test_a_chain_with_no_outcome_halts_and_every_seed_still_has_one_row(tmp_path, fault):
    """TRT-10: a launcher fault is not the candidate's; the rest are recorded as not run."""
    record, chosen = session(tmp_path, chain=Chains({501: fault}))
    assert record["stop"] == "halted" and len(chosen["chain"].calls) == 2
    assert [row["seed"] for row in record["chains"]] == [500, 501, 502]
    assert [row["classification"] for row in record["chains"]] == [
        "success",
        "not_closed",
        "not_run",
    ]
    if isinstance(fault, Exception):
        assert record["chains"][1]["error"] == "RuntimeError: no graph"


def test_a_malformed_guard_record_does_not_lose_the_chain_outcome(tmp_path):
    """HAR-4: a closed chain keeps its classification whatever else its record holds."""
    odd = dict(classification="success", reached_task=True, guard_traversal=None)
    record, _ = session(tmp_path, chain=Chains({500: odd}))
    assert record["stop"] == "complete" and record["chains"][0]["classification"] == "success"
    assert record["chains"][0]["guard_traversal_verified"] is None


def test_a_chain_is_not_started_unless_its_whole_envelope_fits_the_wall_budget(tmp_path):
    """HAR-4: one wall budget covers participant and chains; the remainder is not run."""
    clock = Clock()
    chains = Chains(cost_s=400, clock=clock)
    # envelope per chain: 480 + 300 + 90 + 60 + 60 overhead = 990 s
    record, _ = session(tmp_path, chain=chains, clock=clock, wall_s=1500)
    assert record["stop"] == "wall_budget" and len(chains.calls) == 2
    assert [row["classification"] for row in record["chains"]] == ["success", "success", "not_run"]
    assert record["wall_s"] == 800


def test_the_participants_own_time_counts_against_the_wall_budget(tmp_path):
    """HAR-4: a participant that used the budget leaves no room for a chain."""
    clock = Clock()
    inner = participant()

    def slow(**kwargs):
        clock.now += 600
        return inner(**kwargs)

    record, chosen = session(tmp_path, participant=slow, clock=clock, wall_s=1500)
    assert record["stop"] == "wall_budget" and chosen["chain"].calls == []
    assert record["classifications"] == dict(not_run=3)


@pytest.mark.parametrize(
    "changes,message",
    [
        (dict(seeds=[1, 1]), "distinct"),
        (dict(seeds=list(range(9))), "at most eight"),
        (dict(seeds=[]), "distinct"),
        (dict(arm="typed"), "session binding"),
        (dict(session_id="x" * 61), "session binding"),
        (dict(wall_s=9001), "deadline"),
    ],
)
def test_bindings_outside_the_draft_envelope_are_refused_before_anything_exists(
    tmp_path, changes, message
):
    """CON-5: no directory is created and nothing is launched for an invalid session."""
    with pytest.raises(ValueError, match=message):
        session(tmp_path, **changes)
    assert not (tmp_path / "out-s").exists()


def test_a_used_output_directory_is_refused(tmp_path):
    """TRT-10: a session is never rerun into its own directory."""
    session(tmp_path)
    with pytest.raises(FileExistsError):
        session(tmp_path)


def test_a_participant_that_raises_is_retained_as_a_failed_session(tmp_path):
    """HAR-4: an unexpected controller error still leaves the session record."""

    def broken(**_):
        raise RuntimeError("relay port taken")

    record, chosen = session(tmp_path, participant=broken)
    assert record["stop"] == "failure" and record["error"] == "RuntimeError: relay port taken"
    assert record == json.loads((chosen["out"] / "session.json").read_text())
    assert record["classifications"] == dict(not_run=3)


def test_an_interrupt_is_recorded_and_then_raised(tmp_path):
    """HAR-4: stopping the controller during the participant does not lose the session."""

    def interrupted(**_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        session(tmp_path, participant=interrupted)
    assert json.loads((tmp_path / "out-s/session.json").read_text())["stop"] == "interrupted"


def test_a_workspace_that_already_exists_is_retained_as_a_failure(tmp_path):
    """HAR-4: once the output directory exists, a setup fault is recorded too."""
    (tmp_path / "spaces-s").mkdir()
    record, chosen = session(tmp_path)
    assert record["stop"] == "failure" and "FileExistsError" in record["error"]
    assert (chosen["out"] / "session.json").is_file()


def test_a_record_that_cannot_be_serialised_keeps_its_rows(tmp_path):
    """HAR-4: an unexpected participant value cannot cost the session its record."""
    inner = participant()

    def odd(**kwargs):
        return {**inner(**kwargs), "evidence": object()}

    record, chosen = session(tmp_path, participant=odd)
    assert record["stop"] == "failure" and record["participant"] is None
    assert [row["classification"] for row in record["chains"]] == ["success"] * 3
    assert record == json.loads((chosen["out"] / "session.json").read_text())


def test_the_real_participant_core_fits_the_session_it_is_given(tmp_path):
    """TRT-10: run_participant accepts the directories run_session hands it, end to end."""
    import functools
    import os

    from p3_evidence import export_policy
    from p3_participant import run_participant
    from test_p3_evidence import run_fixture
    from test_p3_participant import SERVER

    bundle = tmp_path / "bundle"
    export_policy(run_fixture(tmp_path), bundle)
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    bound = functools.partial(
        run_participant,
        argv=[sys.executable, "-I", str(script), "write"],
        env={"PATH": os.defpath},
        binding={"base_url": "http://127.0.0.1:9/v1", "requires_openai_auth": False},
        prompt="Read the evidence with evidence.py and write worker.py.",
        model="fixture-model",
        token_ceiling=400,
        wall_s=20,
        tool_ceiling=8,
        evidence_calls=8,
    )
    record, chosen = session(tmp_path, participant=bound, bundle=bundle, arm="history")
    assert record["stop"] == "complete" and record["participant"]["ok"] is True
    assert {c["source"] for c in chosen["chain"].calls} == {b"# answers [True, True]\n"}
    assert (chosen["out"] / "private/participant.json").is_file()


def session_arguments(tmp_path, **changes):
    root = tmp_path.resolve()
    (root / "bundle").mkdir(exist_ok=True)
    (root / "codex").write_bytes(b"#!/bin/sh\n")
    chosen = {
        "--out": root / "out",
        "--workspace-dir": root / "ws",
        "--socket-dir": root / "sock",
        "--bundle": root / "bundle",
        "--arm": "history",
        "--session-id": "s1",
        "--seeds": "11,12,13,14",
        "--codex": root / "codex",
        "--codex-sha256": "0" * 64,
        "--upstream": "http://127.0.0.1:18080/v1",
        "--model": "local-model",
        **changes,
    }
    return [str(item) for pair in chosen.items() for item in pair]


def test_the_command_line_binds_the_confined_launch_to_the_session(tmp_path, monkeypatch, capsys):
    """HAR-4, CON-8: one command runs a session with the confined launch as its participant."""
    import p3_participant_launch
    import p3_session

    calls = []

    def session(**options):
        calls.append(options)
        return dict(stop="complete", worker_sha256="a" * 64, classifications={"success": 4})

    monkeypatch.setattr(p3_session, "run_session", session)
    (tmp_path / "hidden").mkdir()
    arguments = session_arguments(tmp_path, **{"--hidden-root": tmp_path / "hidden"})
    assert p3_session.main(arguments) == 0
    out = tmp_path.resolve() / "out"
    assert json.loads(capsys.readouterr().out) == dict(
        ok=True,
        out=str(out),
        stop="complete",
        error=None,
        worker_sha256="a" * 64,
        classifications={"success": 4},
        session_id="s1",
        measured_session=False,
    )
    (call,) = calls
    assert call["seeds"] == [11, 12, 13, 14] and call["arm"] == "history"
    assert call["out"] == out and call["wall_s"] == 9000
    bound = call["participant"]
    assert bound.func is p3_participant_launch.launch_participant
    # everything but what run_session passes (work, private, bundle, arm, session_id) is bound
    assert bound.keywords == dict(
        scratch=out / "participant-scratch",
        launch=out / "participant-launch",
        codex=tmp_path.resolve() / "codex",
        codex_sha256="0" * 64,
        upstream="http://127.0.0.1:18080/v1",
        prompt=p3_participant_launch.DEFAULT_PROMPT.read_text(),
        model="local-model",
        token_ceiling=400_000,
        wall_s=4500,
        tool_ceiling=200,
        evidence_calls=32,
        hidden_roots=[tmp_path.resolve() / "hidden"],
    )
    assert "chain" not in call


@pytest.mark.parametrize(
    "change, message",
    [
        ({"--seeds": "1,2,3,4,5"}, "at most four"),
        ({"--participant-wall-s": "9000"}, "must fit the session deadline"),
        ({"--participant-wall-s": "5100"}, "must fit the session deadline"),
        ({"--participant-wall-s": "-5"}, "must fit the session deadline"),
        ({"--wall-s": "5000"}, "must fit the session deadline"),
        ({"--seeds": "1,x"}, "non-negative integers"),
        ({"--seeds": "1_0"}, "non-negative integers"),
        ({"--seeds": "1,"}, "non-negative integers"),
    ],
)
def test_the_command_line_refuses_a_session_outside_the_pilot_shape(
    tmp_path, monkeypatch, capsys, change, message
):
    """CON-8: more than four chains or a participant share that leaves no chain time is refused."""
    import p3_session

    called = []
    monkeypatch.setattr(p3_session, "run_session", lambda **options: called.append(options))
    assert p3_session.main(session_arguments(tmp_path, **change)) == 1
    assert message in json.loads(capsys.readouterr().out)["error"] and called == []


def test_the_command_line_exits_nonzero_when_chains_were_not_all_attempted(
    tmp_path, monkeypatch, capsys
):
    """CON-8: a session that stopped early exits 1 and names its stop."""
    import p3_session

    stopped = dict(
        stop="participant_wall_deadline", worker_sha256=None, classifications={"not_run": 4}
    )
    monkeypatch.setattr(p3_session, "run_session", lambda **_: stopped)
    assert p3_session.main(session_arguments(tmp_path)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["stop"] == "participant_wall_deadline"


def test_an_interrupted_command_still_prints_its_report(tmp_path, monkeypatch, capsys):
    """CON-8: an operator interrupt leaves one JSON line on stdout and a non-zero exit."""
    import p3_session

    def interrupted(**_):
        raise KeyboardInterrupt

    monkeypatch.setattr(p3_session, "run_session", interrupted)
    assert p3_session.main(session_arguments(tmp_path)) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "interrupted"


def test_the_bound_launch_runs_inside_a_real_session_directory(tmp_path, monkeypatch):
    """HAR-4, TRT-7: the launch's directory rules hold in the layout run_session creates."""
    import argparse

    import p3_participant_launch
    from test_p3_participant_launch import options, stand_ins

    seen, seams = stand_ins(monkeypatch)
    chosen = options(tmp_path)
    out = tmp_path.resolve() / "session-out"
    args = argparse.Namespace(
        codex=str(chosen["codex"]),
        codex_sha256=chosen["codex_sha256"],
        upstream=chosen["upstream"],
        prompt=str(p3_participant_launch.DEFAULT_PROMPT),
        model="local-model",
        token_ceiling=1000,
        participant_wall_s=60,
        tool_ceiling=8,
        evidence_calls=8,
        hidden_root=[],
    )
    bound = p3_participant_launch.bound_launch(
        args, scratch=out / "participant-scratch", launch=out / "participant-launch"
    )

    def confined(**session):
        made = functools.partial(bound, **seams)(**session)
        (session["work"] / "worker.py").write_bytes(WORKER)
        return dict(made, worker_sha256=hashlib.sha256(WORKER).hexdigest(), error=None)

    record = run_session(
        root=tmp_path,
        out=out,
        socket_dir=tmp_path / "sock",
        workspace=tmp_path.resolve() / "session-ws",
        bundle=chosen["bundle"],
        arm="trace",
        session_id="s1",
        seeds=[5],
        participant=confined,
        chain=lambda **_: dict(classification="success"),
    )
    assert record["stop"] == "complete", record.get("error")
    assert len(seen["calls"]) == 1
    assert json.loads((out / "participant-launch/launch.json").read_text())["launched"] is True
    assert seen["calls"][0]["work"] == out / "participant"
