"""Private chain outcome: participant return is never physical success."""

import copy

import pytest

pytestmark = pytest.mark.unit

CANDIDATE = "a" * 64
ENVELOPE = dict(startup_s=60.0, active_s=300.0, acceptance_s=120.0, cleanup_s=30.0)
SEED = 1  # uncorrected T4 seed: one verdict completes the chain


def chain(status="success", **changes):
    value = dict(
        chain_id="chain-0",
        host_receipt=dict(
            ok=True,
            source_sha256=CANDIDATE,
            session_id="session-0",
            termination="cleanup_acknowledged",
            input_exhausted=True,
            physical_completion="unknown",
        ),
        session_summary=dict(ok=True, error=None, source_sha256=CANDIDATE, input_exhausted=True),
        worker=dict(ok=True, source_sha256=CANDIDATE, exit_code=0, error=None),
        seeds=[SEED],
        records=[dict(goal_id="ep-0000", episode=0, seed=SEED, recovery=False, status=status)],
        timing=dict(startup_s=4.0, active_s=120.0, acceptance_s=10.0, cleanup_s=2.0),
    )
    for path, replacement in changes.items():
        target = value
        *parents, leaf = path.split("__")
        for key in parents:
            target = target[key]
        target[leaf] = replacement
    return value


def outcome(*chains):
    from aisle.harness.p3_chain_outcome import session_outcome

    return session_outcome(candidate_sha256=CANDIDATE, chains=list(chains), envelope=ENVELOPE)


def test_seed_fixture_is_an_uncorrected_single_verdict_chain():
    """CON-5: the fixture seed needs exactly one private verdict."""
    from aisle.nodes.human_sim import is_corrected

    assert not is_corrected(SEED)


def test_complete_chain_with_private_success_is_the_only_success():
    """TC-7, HAR-4: success needs participant completion and a private success verdict."""
    result = outcome(chain())
    assert result["ok"] and result["chains"][0]["classification"] == "success"
    assert result["measured_sessions"] == result["provider_calls"] == 0


def test_normal_participant_return_does_not_hide_a_private_failure():
    """TC-7, HAR-4: a clean worker return with a failed private verdict stays a failure."""
    result = outcome(chain(status="fail"))
    row = result["chains"][0]
    assert not result["ok"] and row["participant_ok"] is True
    assert row["physical_success"] is False and row["classification"] == "physical_failure"


@pytest.mark.parametrize(
    "change,reason",
    [
        (
            dict(host_receipt__ok=False, host_receipt__error="task transport stopped or failed"),
            "host",
        ),
        (dict(host_receipt__termination="controller_closed"), "host"),
        (dict(host_receipt__input_exhausted=False), "host"),
        (dict(session_summary__ok=False, session_summary__error="worker ended early"), "session"),
        (dict(worker__ok=False, worker__exit_code=-9, worker__error="timeout"), "worker"),
        (dict(worker__exit_code=1), "worker"),
    ],
)
def test_stop_eof_crash_timeout_and_cancellation_are_retained_exclusions(change, reason):
    """TC-6/7, TRT-9: no early exit, crash, timeout or cancellation becomes success."""
    result = outcome(chain(**change))
    row = result["chains"][0]
    assert not result["ok"] and row["classification"] == "infrastructure_exclusion"
    assert row["participant_ok"] is False and reason in row["exclusion"]
    # the private measurement is retained, not replaced by the participant failure
    assert row["verdicts"] == ["success"] and row["physical_success"] is True


@pytest.mark.parametrize(
    "change",
    [
        dict(worker__ok=False, worker__exit_code=1, worker__error="crash"),
        dict(host_receipt__ok=False, host_receipt__termination="controller_closed"),
    ],
)
def test_a_participant_failure_cannot_turn_a_measured_failure_into_an_exclusion(change):
    """HAR-4: a worker controls its exit; crashing must not hide a failed private verdict."""
    row = outcome(chain(status="fail", **change))["chains"][0]
    assert row["classification"] == "physical_failure"
    assert row["participant_ok"] is False and row["exclusion"]


@pytest.mark.parametrize("termination", [[], {}, None, 7, "controller_closed", "unknown"])
def test_only_a_named_normal_termination_counts_as_host_completion(termination):
    """TC-7: any other or malformed termination is an exclusion, not an exception."""
    row = outcome(chain(host_receipt__termination=termination))["chains"][0]
    assert row["classification"] == "infrastructure_exclusion"


@pytest.mark.parametrize("candidate", [None, "", "a" * 63, 7])
def test_single_chain_classification_requires_a_candidate_identity(candidate):
    """HAR-2: an absent candidate cannot match records that also lack one."""
    from aisle.harness.p3_chain_outcome import chain_outcome

    value = chain()
    for part in ("host_receipt", "session_summary", "worker"):
        value[part].pop("source_sha256")
    with pytest.raises(ValueError, match="candidate"):
        chain_outcome(candidate_sha256=candidate, chain=value, envelope=ENVELOPE)


@pytest.mark.parametrize(
    "records",
    [
        [],
        [dict(goal_id="ep-0000", episode=0, seed=SEED, recovery=False, status="success")] * 2,
        [dict(goal_id="ep-0001", episode=1, seed=SEED, recovery=False, status="success")],
        [dict(goal_id="ep-0000", episode=0, seed=SEED, recovery=False, status="unknown")],
        [
            dict(
                goal_id="ep-0000",
                episode=0,
                seed=SEED,
                recovery=False,
                status="success",
                synthetic=True,
            )
        ],
    ],
)
def test_missing_duplicate_stale_or_fabricated_verdicts_never_complete_a_chain(records):
    """TC-7, HAR-4: an incomplete or malformed private chain is not physical success."""
    result = outcome(chain(records=records))
    row = result["chains"][0]
    assert not result["ok"] and row["chain_complete"] is False
    assert row["physical_success"] is False and row["classification"] == "chain_incomplete"


@pytest.mark.parametrize(
    "path",
    ["host_receipt__source_sha256", "session_summary__source_sha256", "worker__source_sha256"],
)
def test_one_candidate_identity_is_bound_across_every_chain(path):
    """HAR-2, CON-5: a chain run under another candidate source is refused outright."""
    with pytest.raises(ValueError, match="candidate"):
        outcome(chain(), chain(chain_id="chain-1", **{path: "c" * 64}))


def test_duplicate_or_absent_chains_are_refused():
    """HAR-4: every assigned chain is counted once."""
    with pytest.raises(ValueError, match="chain"):
        outcome(chain(), chain())
    with pytest.raises(ValueError, match="chain"):
        outcome()


@pytest.mark.parametrize("phase", ["startup_s", "active_s", "acceptance_s", "cleanup_s"])
def test_each_phase_is_charged_to_its_own_limit_without_extension(phase):
    """TC-6/7, CON-5: an overrun in one phase is an exclusion; slack elsewhere cannot pay."""
    result = outcome(chain(**{"timing__" + phase: ENVELOPE[phase] + 0.001}))
    row = result["chains"][0]
    assert not result["ok"] and row["classification"] == "infrastructure_exclusion"
    assert row["exclusion"] == "deadline:" + phase
    assert row["timing"][phase] == ENVELOPE[phase] + 0.001


@pytest.mark.parametrize(
    "timing",
    [
        dict(startup_s=1.0, active_s=1.0, acceptance_s=1.0),
        dict(startup_s=1.0, active_s=1.0, acceptance_s=1.0, cleanup_s=-0.1),
        dict(startup_s=1.0, active_s=1.0, acceptance_s=1.0, cleanup_s=float("nan")),
        dict(startup_s=1.0, active_s=1.0, acceptance_s=1.0, cleanup_s=1.0, total_s=9.0),
        dict(startup_s=True, active_s=1.0, acceptance_s=1.0, cleanup_s=1.0),
    ],
)
def test_unseparated_or_malformed_timing_is_refused(timing):
    """CON-5: whole-process time cannot stand in for the four separated phases."""
    with pytest.raises(ValueError, match="timing"):
        outcome(chain(timing=timing))


def test_public_view_is_identical_for_private_success_and_failure():
    """VAL-5, TRT-5: neither arm can read a verdict from the participant-visible record."""
    from aisle.harness.p3_chain_outcome import public_view

    passed, failed = outcome(chain()), outcome(chain(status="fail"))
    assert passed != failed and public_view(passed) == public_view(failed)
    text = repr(public_view(failed))
    for private in ("verdict", "physical", "success", "fail", "classification", "status"):
        assert private not in text


def test_inputs_are_not_mutated():
    """CON-5: composing an outcome is a pure function of its inputs."""
    value = chain(status="fail")
    before = copy.deepcopy(value)
    outcome(value)
    assert value == before
