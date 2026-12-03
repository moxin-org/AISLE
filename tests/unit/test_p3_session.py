"""One P3 session: participant, captured worker, held-out chains, one record."""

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
