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


# What the controller retains when the active limit runs out: whichever side noticed
# first words the error, so the rule must not depend on the text.
RAN_OUT = dict(
    worker__ok=False,
    worker__exit_code=-9,
    worker__error="worker pipe deadline exceeded",
    session_summary__ok=False,
    session_summary__error="worker ended before task input exhaustion",
    session_summary__input_exhausted=False,
    host_receipt__ok=False,
    host_receipt__error="task transport stopped or failed",
    timing__active_s=300.4,
    records=[],
)


@pytest.mark.parametrize(
    "changes",
    [
        dict(session_summary__open_call=None),
        dict(session_summary__open_call=dict(call=7, waited_s=2.5)),
        dict(session_summary__open_call=None, timing__active_s=298.0),
        dict(
            session_summary__open_call=dict(call=7, waited_s=2.5),
            worker__error="timed out",
            session_summary__error="P3 host channel deadline exhausted",
        ),
    ],
)
def test_a_worker_that_runs_out_the_active_limit_unowed_is_a_participant_failure(changes):
    """HAR-4, TRT-9: a worker's own stall is counted against it, not excluded as infrastructure."""
    row = outcome(chain(**{**RAN_OUT, **changes}))["chains"][0]
    assert row["classification"] == "participant_failure" and row["worker_stalled"] is True
    assert row["participant_ok"] is False and row["exclusion"]


@pytest.mark.parametrize(
    "changes",
    [
        dict(session_summary__open_call=dict(call=6, waited_s=280.0)),  # simulator went quiet
        dict(session_summary__open_call=dict(call=6, waited_s=60.0)),  # at the bound
        dict(session_summary__open_call=dict(call=6)),  # malformed
        dict(session_summary__open_call="next"),  # malformed
        {},  # a summary written before the field existed
        # the active limit was not reached: a crash or early exit, not a stall
        dict(session_summary__open_call=None, timing__active_s=40.0),
        dict(session_summary__open_call=None, host_receipt={"receipt": "missing"}),
    ],
)
def test_a_timeout_the_worker_did_not_cause_is_still_an_infrastructure_exclusion(changes):
    """HAR-4, TRT-9: a quiet controller, a crash or a killed host is not blamed on the worker."""
    row = outcome(chain(**{**RAN_OUT, **changes}))["chains"][0]
    assert row["classification"] == "infrastructure_exclusion" and row["worker_stalled"] is False


def test_a_stalled_worker_cannot_hide_a_measured_failure():
    """HAR-4: a failed private verdict still outranks the worker's own failure."""
    changes = dict(RAN_OUT, session_summary__open_call=None)
    del changes["records"]
    row = outcome(chain(status="fail", **changes))["chains"][0]
    assert row["classification"] == "physical_failure" and row["worker_stalled"] is True


def test_a_worker_that_finished_is_never_a_stall():
    """HAR-4: a clean worker on a chain that overran its active limit is a deadline exclusion."""
    row = outcome(chain(timing__active_s=300.4, session_summary__open_call=None))["chains"][0]
    assert row["classification"] == "infrastructure_exclusion" and row["worker_stalled"] is False
    assert row["exclusion"] == "deadline:active_s"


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


def _receipts(tmp_path, *, host=True, summary=True, worker=True, returncode=0, **host_changes):
    import json

    paths = dict(
        host_result=tmp_path / "host-result.json",
        session_summary=tmp_path / "task/summary.json",
        worker_result=tmp_path / "result.json",
    )
    (tmp_path / "task").mkdir()
    base = chain()
    if host:
        paths["host_result"].write_text(json.dumps({**base["host_receipt"], **host_changes}))
    if summary:
        paths["session_summary"].write_text(json.dumps(base["session_summary"]))
    if worker:
        paths["worker_result"].write_text(
            json.dumps(
                dict(
                    ok=returncode == 0,
                    source_sha256=CANDIDATE,
                    error=None if returncode == 0 else "child exit disagrees with completion",
                    client=dict(ok=returncode == 0, returncode=returncode, error=None),
                )
            )
        )
    return dict(
        chain_id="chain-0",
        seeds=base["seeds"],
        records=base["records"],
        timing=base["timing"],
        **paths,
    )


def _loaded(tmp_path, **options):
    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    record = load_chain(**_receipts(tmp_path, **options))
    return chain_outcome(candidate_sha256=CANDIDATE, chain=record, envelope=ENVELOPE)


def test_chain_record_is_assembled_from_the_retained_receipt_files(tmp_path):
    """TC-7, HAR-4: the outcome is built from files the controller retained, not from memory."""
    result = _loaded(tmp_path)
    assert result["classification"] == "success" and result["participant_ok"] is True


@pytest.mark.parametrize("returncode", [3, -9])
def test_worker_exit_status_from_the_supervisor_receipt_excludes_the_chain(tmp_path, returncode):
    """TRT-9, HAR-4: the supervisor's returncode is the worker exit the outcome judges."""
    result = _loaded(tmp_path, returncode=returncode)
    assert result["classification"] == "infrastructure_exclusion"
    assert result["exclusion"].startswith("worker:")


@pytest.mark.parametrize("absent", ["host", "summary", "worker"])
def test_a_missing_receipt_is_a_retained_exclusion_not_a_crash(tmp_path, absent):
    """TRT-9, HAR-4: a killed host or worker leaves no file; the chain is still accounted for."""
    result = _loaded(tmp_path, **{absent: False})
    assert result["classification"] == "infrastructure_exclusion"
    assert "receipt missing" in result["exclusion"]


def test_a_missing_receipt_cannot_hide_a_private_physical_failure(tmp_path):
    """TC-7: a measured failure outranks a missing participant receipt."""
    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    inputs = _receipts(tmp_path, host=False)
    inputs["records"] = [dict(inputs["records"][0], status="fail")]
    record = load_chain(**inputs)
    result = chain_outcome(candidate_sha256=CANDIDATE, chain=record, envelope=ENVELOPE)
    assert result["classification"] == "physical_failure"


def test_controller_closed_host_receipt_is_an_exclusion(tmp_path):
    """TC-6/7: a host stopped by the controller is never a completed chain."""
    result = _loaded(tmp_path, ok=False, termination="controller_closed", input_exhausted=False)
    assert result["exclusion"] == "host: controller_closed"


@pytest.mark.parametrize("content", ["not json", "[]", '{"ok": true, "ok": false}'])
def test_an_unreadable_receipt_is_refused(tmp_path, content):
    """CON-5: a corrupt receipt is an error to investigate, not an exclusion to count."""
    from aisle.harness.p3_chain_outcome import load_chain

    inputs = _receipts(tmp_path)
    inputs["host_result"].write_text(content)
    with pytest.raises(ValueError, match="receipt"):
        load_chain(**inputs)


def test_a_present_receipt_for_another_candidate_is_still_refused(tmp_path):
    """TC-7: identity is checked on every receipt that exists."""
    import json

    inputs = _receipts(tmp_path)
    inputs["session_summary"].write_text(
        json.dumps(dict(ok=True, error=None, source_sha256="f" * 64, input_exhausted=True))
    )
    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    with pytest.raises(ValueError, match="candidate identity differs"):
        chain_outcome(candidate_sha256=CANDIDATE, chain=load_chain(**inputs), envelope=ENVELOPE)


@pytest.mark.parametrize("returncode", [3, -9, False, 0.0, None, "0"])
def test_a_worker_reported_ok_with_a_bad_exit_status_is_still_excluded(tmp_path, returncode):
    """TRT-9: only an integer zero exit counts, whatever the result's ok flags say."""
    import json

    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    inputs = _receipts(tmp_path)
    inputs["worker_result"].write_text(
        json.dumps(
            dict(
                ok=True,
                source_sha256=CANDIDATE,
                error=None,
                client=dict(ok=True, returncode=returncode, error=None),
            )
        )
    )
    result = chain_outcome(
        candidate_sha256=CANDIDATE, chain=load_chain(**inputs), envelope=ENVELOPE
    )
    assert result["classification"] == "infrastructure_exclusion"
    assert result["exclusion"].startswith("worker:")


@pytest.mark.parametrize("name", ["host_result", "worker_result"])
def test_host_and_worker_receipts_for_another_candidate_are_refused(tmp_path, name):
    """TC-7: one candidate identity across the host, session and worker receipts."""
    import json

    from aisle.harness.p3_chain_outcome import chain_outcome, load_chain

    inputs = _receipts(tmp_path)
    value = json.loads(inputs[name].read_text())
    inputs[name].write_text(json.dumps({**value, "source_sha256": "f" * 64}))
    with pytest.raises(ValueError, match="candidate identity differs"):
        chain_outcome(candidate_sha256=CANDIDATE, chain=load_chain(**inputs), envelope=ENVELOPE)


@pytest.mark.parametrize("kind", ["marker", "directory", "dangling", "deep", "huge", "truncated"])
def test_receipts_that_are_not_plain_bounded_json_objects_are_refused(tmp_path, kind):
    """CON-5: a forged marker, a non-file, or an unparseable receipt is refused, not counted."""
    from aisle.harness.p3_chain_outcome import load_chain

    inputs = _receipts(tmp_path)
    path = inputs["host_result"]
    path.unlink()
    if kind == "marker":
        path.write_text('{"receipt": "missing"}')
    elif kind == "directory":
        path.mkdir()
    elif kind == "dangling":
        path.symlink_to(tmp_path / "absent")
    elif kind == "deep":
        path.write_text("[" * 100000)
    elif kind == "huge":
        path.write_text('{"ok": "' + "x" * (1 << 20) + '"}')
    else:
        path.write_text('{"ok": true, "termination": "cleanup_ack')
    with pytest.raises(ValueError, match="receipt"):
        load_chain(**inputs)
