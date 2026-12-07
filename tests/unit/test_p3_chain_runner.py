"""Controller-side preparation and closing of one P3 chain; nothing is launched here."""

import hashlib
import json
import stat
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests/unit"))

pytestmark = pytest.mark.unit
CANDIDATE = "a" * 64
ENVELOPE = dict(startup_s=60.0, active_s=300.0, acceptance_s=120.0, cleanup_s=30.0)


@pytest.fixture
def sockets():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="p3r-") as directory:
        yield Path(directory).resolve()


def prepare(tmp_path, sockets, **changes):
    from aisle.harness.p3_chain_runner import prepare_chain

    options = dict(
        root=ROOT,
        work=tmp_path / "chain",
        socket_dir=sockets,
        session_id="chain-fixture",
        candidate_sha256=CANDIDATE,
        timeout_s=30,
        startup_timeout_s=480,
        turn_epoch=1,
    )
    return prepare_chain(**{**options, **changes})


def mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)


def test_prepared_chain_is_private_staged_verified_and_instrumented(tmp_path, sockets):
    """VAL-5, HAR-4, CON-5: one call yields a verified stage and a capture-bound launch graph."""
    plan = prepare(tmp_path, sockets)
    assert mode(plan["work"]) == 0o700 and mode(plan["host_config"]) == 0o600
    assert plan["stage_report"]["ok"] is True and plan["stage_verified"] is True
    launch = yaml.safe_load(Path(plan["launch_graph"]).read_text())
    nodes = {node["id"]: node for node in launch["nodes"]}
    assert {"p3-task-host", "trace-recorder", "budget-guard"} <= set(nodes)
    assert "AISLE_EXECUTION_CAPTURE_CONFIG" in nodes["ik-trajectory"]["env"]
    # the launch graph lives outside the stage, whose inventory stays verifiable
    assert not Path(plan["launch_graph"]).is_relative_to(plan["stage"])
    assert plan["launched"] is False and plan["runtime_admitted"] is False


def test_each_chain_gets_a_fresh_token_held_only_in_private_config_files(tmp_path, sockets):
    """TC-6: the host token is fresh per chain and appears only in the private config."""
    first = prepare(tmp_path, sockets)
    second = prepare(tmp_path, sockets, work=tmp_path / "chain-2", session_id="chain-fixture-2")
    tokens = [json.loads(Path(p["host_config"]).read_text())["token"] for p in (first, second)]
    assert tokens[0] != tokens[1] and all(len(t) == 64 for t in tokens)
    assert "token" not in first and tokens[0] not in json.dumps(first)
    assert tokens[0] not in Path(first["launch_graph"]).read_text()
    holders = [
        p.name
        for p in Path(first["work"]).rglob("*")
        if p.is_file() and tokens[0] in p.read_text(errors="ignore")
    ]
    assert sorted(holders) == ["host-config.json", "host-config.json"]


def test_nothing_private_is_created_outside_the_two_hidden_roots(tmp_path, sockets):
    """VAL-5, TC-7: the work tree and the socket directory are the only private locations."""
    before = {p for p in tmp_path.iterdir()}
    plan = prepare(tmp_path, sockets)
    assert plan["hidden_roots"] == [plan["work"], str(sockets)]
    assert {p for p in tmp_path.iterdir()} - before == {Path(plan["work"])}
    assert Path(plan["socket"]).parent == sockets and not Path(plan["socket"]).exists()
    for name in ("host_config", "stage", "run", "host_result", "results", "controller"):
        assert Path(plan[name]).is_relative_to(plan["work"]), name
    # owner-only at the root is what keeps the looser files below it unreachable
    assert mode(plan["work"]) == 0o700


def test_reap_patterns_name_each_node_program_and_the_cwd_that_scopes_them(tmp_path, sockets):
    """TRT-9, CON-5: cleanup covers the host and every baseline program, scoped to the run dir."""
    plan = prepare(tmp_path, sockets)
    expected = {
        "harness/p3_dora_host.py",
        "harness/trace_recorder.py",
        "nodes/budget_guard.py",
        "nodes/human_sim.py",
        "nodes/ik_trajectory.py",
    }
    assert expected <= set(plan["reap_patterns"]), plan["reap_patterns"]
    launch = yaml.safe_load(Path(plan["launch_graph"]).read_text())
    assert len(plan["reap_patterns"]) == len({n["path"] for n in launch["nodes"]})
    assert plan["reap_cwd"] == plan["run"]


def test_launch_graph_does_not_depend_on_the_controller_shell(tmp_path, sockets, monkeypatch):
    """CON-5: capture is forced on, frame capture off, and the ambient values are restored."""
    import os

    monkeypatch.delenv("AISLE_EXECUTION_CAPTURE", raising=False)
    monkeypatch.setenv("AISLE_FRAME_CAPTURE_PERIOD_S", "0.5")
    plan = prepare(tmp_path, sockets)
    assert "AISLE_EXECUTION_CAPTURE" not in os.environ
    assert os.environ["AISLE_FRAME_CAPTURE_PERIOD_S"] == "0.5"
    launch = yaml.safe_load(Path(plan["launch_graph"]).read_text())
    recorder = next(n for n in launch["nodes"] if n["id"] == "trace-recorder")
    assert recorder["env"]["AISLE_FRAME_CAPTURE_PERIOD_S"] == "0"
    monkeypatch.setenv("AISLE_EXECUTION_CAPTURE", "0")
    prepare(tmp_path, sockets, work=tmp_path / "again", session_id="again")
    assert os.environ["AISLE_EXECUTION_CAPTURE"] == "0"


def test_a_failure_after_the_tree_exists_removes_it_and_keeps_the_real_error(
    tmp_path, sockets, monkeypatch
):
    """CON-5: a late refusal leaves no partial private tree and is not masked by cleanup."""
    import aisle.harness.p3_chain_runner as runner

    def broken(*args, **kwargs):
        raise RuntimeError("instrumentation failed")

    monkeypatch.setattr(runner, "instrumented_graph", broken)
    with pytest.raises(RuntimeError, match="instrumentation failed"):
        prepare(tmp_path, sockets)
    assert not (tmp_path / "chain").exists()


def test_instrumentation_that_changes_a_validated_edge_is_refused(tmp_path, sockets, monkeypatch):
    """VAL-5, BG-1: the stage validation is reused only for an unchanged topology."""
    import aisle.harness.p3_chain_runner as runner

    real = runner.instrumented_graph

    def bypass(graph, root, run):
        path = real(graph, root, run)
        doc = yaml.safe_load(path.read_text())
        sim = next(n for n in doc["nodes"] if n["id"] == "dora-genesis")
        sim["inputs"]["joint_cmd"] = "ik-trajectory/joint_cmd"
        path.write_text(yaml.safe_dump(doc))
        return path

    monkeypatch.setattr(runner, "instrumented_graph", bypass)
    with pytest.raises(ValueError, match="topology"):
        prepare(tmp_path, sockets)
    assert not (tmp_path / "chain").exists()


@pytest.mark.parametrize(
    "change,message",
    [
        (dict(candidate_sha256="xyz"), "candidate"),
        (dict(session_id="bad id"), "session"),
        (dict(timeout_s=0), "timeout"),
        (dict(timeout_s=301), "timeout"),
        (dict(timeout_s=float("nan")), "timeout"),
        (dict(startup_timeout_s=0), "startup"),
        (dict(startup_timeout_s=601), "startup"),
        (dict(startup_timeout_s=True), "startup"),
        (dict(turn_epoch=-1), "epoch"),
    ],
)
def test_invalid_bindings_are_refused_before_anything_is_created(
    tmp_path, sockets, change, message
):
    """CON-5: a refused preparation leaves no directory behind."""
    with pytest.raises(ValueError, match=message):
        prepare(tmp_path, sockets, **change)
    assert not (tmp_path / "chain").exists() and not list(sockets.iterdir())


def test_existing_work_directory_and_unsafe_socket_directories_are_refused(tmp_path, sockets):
    """VAL-5: nothing is overwritten; the socket directory must be safe and outside the work."""
    (tmp_path / "chain").mkdir()
    with pytest.raises(ValueError, match="fresh"):
        prepare(tmp_path, sockets)
    with pytest.raises(ValueError, match="socket"):
        prepare(tmp_path, tmp_path / "missing", work=tmp_path / "other")
    # a socket directory that contains the work tree would expose one through the other
    with pytest.raises(ValueError, match="socket"):
        prepare(tmp_path, tmp_path, work=tmp_path / "other")
    shared = sockets / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(ValueError, match="socket"):
        prepare(tmp_path, shared, work=tmp_path / "other")
    assert not (tmp_path / "other").exists()


def test_phase_timer_charges_each_phase_once_in_order():
    """TRT-9: startup, active, acceptance and cleanup are measured separately, in order."""
    from aisle.harness.p3_chain_runner import PhaseTimer

    ticks = iter([0.0, 4.0, 124.0, 134.0, 136.0])
    timer = PhaseTimer(clock=lambda: next(ticks))
    for phase in ("startup_s", "active_s", "acceptance_s", "cleanup_s"):
        timer.end(phase)
    assert timer.timing() == dict(startup_s=4.0, active_s=120.0, acceptance_s=10.0, cleanup_s=2.0)


def test_phase_timer_refuses_out_of_order_and_incomplete_use():
    """TRT-9, CON-5: a skipped or repeated phase is an error, never a zero."""
    from aisle.harness.p3_chain_runner import PhaseTimer

    timer = PhaseTimer(clock=iter([0.0, 1.0, 2.0]).__next__)
    with pytest.raises(ValueError, match="phase"):
        timer.end("active_s")
    timer.end("startup_s")
    with pytest.raises(ValueError, match="phase"):
        timer.end("startup_s")
    with pytest.raises(ValueError, match="incomplete"):
        timer.timing()


def test_phase_timer_refuses_a_clock_that_goes_backwards():
    """CON-5: a negative span is refused at the source, not discovered at closing."""
    from aisle.harness.p3_chain_runner import PhaseTimer

    timer = PhaseTimer(clock=iter([5.0, 4.0]).__next__)
    with pytest.raises(ValueError, match="backwards"):
        timer.end("startup_s")


def _close(tmp_path, sockets, *, records, write_receipts=True):
    from test_p3_chain_outcome import chain

    from aisle.harness.p3_chain_runner import close_chain

    plan = prepare(tmp_path, sockets)
    base = chain()
    if write_receipts:
        Path(plan["controller"]).mkdir()
        Path(plan["host_result"]).write_text(json.dumps(base["host_receipt"]))
        summary = Path(plan["session_summary"])
        summary.parent.mkdir(parents=True)
        summary.write_text(json.dumps(base["session_summary"]))
        Path(plan["worker_result"]).write_text(
            json.dumps(
                dict(
                    ok=True,
                    source_sha256=CANDIDATE,
                    error=None,
                    client=dict(ok=True, returncode=0, error=None),
                )
            )
        )
    Path(plan["results"]).write_text("".join(json.dumps(r) + "\n" for r in records))
    outcome = close_chain(
        plan, chain_id="chain-0", seeds=base["seeds"], timing=base["timing"], envelope=ENVELOPE
    )
    return plan, outcome


def test_closing_a_chain_builds_the_private_outcome_from_retained_files(tmp_path, sockets):
    """TC-7, HAR-4: the outcome comes from receipts and private verdict records on disk."""
    from test_p3_chain_outcome import chain

    plan, outcome = _close(tmp_path, sockets, records=chain()["records"])
    assert outcome["classification"] == "success"
    stored = Path(plan["work"]) / "outcome.json"
    assert json.loads(stored.read_text()) == outcome and mode(stored) == 0o600
    assert outcome["guard_traversal"]["guard_traversal_verified"] is False


def test_closing_without_receipts_or_verdicts_is_retained_not_raised(tmp_path, sockets):
    """TRT-9, HAR-4: a chain whose processes died is still accounted for."""
    _, outcome = _close(tmp_path, sockets, records=[], write_receipts=False)
    assert outcome["classification"] == "infrastructure_exclusion"
    assert outcome["chain_complete"] is False and outcome["physical_success"] is False


def test_closing_refuses_malformed_private_verdict_records(tmp_path, sockets):
    """CON-5: unreadable verdict lines are an error to investigate, not a missing verdict."""
    from test_p3_chain_outcome import chain

    from aisle.harness.p3_chain_runner import close_chain

    plan = prepare(tmp_path, sockets)
    Path(plan["results"]).write_text("{not json\n")
    with pytest.raises(ValueError, match="verdict"):
        close_chain(
            plan,
            chain_id="chain-0",
            seeds=chain()["seeds"],
            timing=chain()["timing"],
            envelope=ENVELOPE,
        )


def test_a_chain_is_closed_once_and_a_tampered_launch_graph_is_never_verified(tmp_path, sockets):
    """TC-7, BG-1: one retained outcome per chain; traversal is bound to the prepared graph."""
    from test_p3_chain_outcome import chain

    from aisle.harness.p3_chain_runner import _traversal, close_chain

    plan, outcome = _close(tmp_path, sockets, records=chain()["records"])
    assert "FileNotFoundError" in outcome["guard_traversal"]["error"]
    with pytest.raises(ValueError, match="already closed"):
        close_chain(
            plan,
            chain_id="chain-0",
            seeds=chain()["seeds"],
            timing=chain()["timing"],
            envelope=ENVELOPE,
        )
    Path(plan["launch_graph"]).write_text("nodes: []\n")
    tampered = _traversal(plan)
    assert tampered["guard_traversal_verified"] is False
    assert "changed after preparation" in tampered["error"]


def test_startup_and_active_bounds_are_separate_in_the_host_config_and_plan(tmp_path, sockets):
    """TRT-10, CON-5: a 420 s simulator build fits startup without touching the active cap."""
    from aisle.harness.p3_dora_host import load_config
    from aisle.harness.rollout import GENESIS_BUILD_BUDGET_S

    plan = prepare(tmp_path, sockets, timeout_s=300, startup_timeout_s=GENESIS_BUILD_BUDGET_S + 60)
    raw = Path(plan["host_config"]).read_bytes()
    config = load_config(plan["host_config"], hashlib.sha256(raw).hexdigest())
    assert (config["timeout_s"], config["startup_timeout_s"]) == (300, 480)
    assert (plan["timeout_s"], plan["startup_timeout_s"]) == (300, 480)
