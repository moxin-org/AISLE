"""The chain launch step with the dataflow and the confined worker replaced by stand-ins.

Everything between them is the shipped path: prepare_chain, the staged host config,
run_host, the socket, TaskLink, TaskSession, the phase timer and close_chain. No
simulator, no Dora process and no sandbox is started here.
"""

import hashlib
import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pyarrow as pa
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from test_p3_dora_host import _RawNode, _turn  # noqa: E402
from test_p3_task_boundary import Evidence  # noqa: E402

pytestmark = pytest.mark.unit

SOURCE = b"# stand-in candidate\n"
MED = "amoxicillin"
HOST_ENV = dict(
    AISLE_LOCKSTEP="1",
    AISLE_TURN_NODE="task",
    AISLE_TURN_OUTPUTS="episode_feedback,return_request,robot_msg,target_request,turn_done",
)


@pytest.fixture
def sockets():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="p3l-") as directory:
        yield Path(directory).resolve()


def script(request_id):
    def human(kind):
        text = json.dumps(dict(kind=kind, med=MED, text=kind))
        return ("human_msg", pa.array([text]), {"goal_id": "ep-0000"})

    reset = pa.array([1], type=pa.uint32())
    turns = [
        [("reset_done", reset, {}), human("request")],
        [human("confirm_reply")],
        [("plan_done", pa.array(['{"ok": true}']), dict(goal_id="ep-0000", request_id=request_id))],
        [("reset_done", reset, {"request_id": "reset-cleanup"})],
    ]
    events = [
        e for i, inputs in enumerate(turns) for e in _turn(i, inputs, step_ns=10_000_000, epoch=1)
    ]
    return [*events, dict(type="INPUT_CLOSED", id="turn")]


class Graph:
    """Stands in for `dora run`: the host entry point on a thread, fed scripted turns."""

    def __init__(self, monkeypatch, *, verdict=True, hang=False):
        self.monkeypatch, self.verdict, self.hang = monkeypatch, verdict, hang
        self.pid, self.env, self.thread = 4242, None, None

    def spawn(self, graph, run, env):
        from aisle.harness.p3_dora_host import run_host

        self.env = env
        launch = (run / "graph.yaml").read_text()
        config = launch.split("--config ")[1].split()[0]
        digest = launch.split("--config-sha256 ")[1].split()[0].strip("'\"")
        for name, value in HOST_ENV.items():
            self.monkeypatch.setenv(name, value)
        session = json.loads(Path(config).read_text())["session_id"]
        raw = _RawNode(script(f"{session}/1/1"), threading.Event())
        raw.release.set()

        def host():
            run_host(config, digest, raw_node_factory=lambda: raw)
            if self.verdict:
                row = dict(episode=0, seed=401, status="success", failure=None, goal_id="ep-0000")
                (run / "episodes.jsonl").write_text(json.dumps(row) + "\n")

        self.thread = threading.Thread(target=host)
        self.thread.start()
        return self

    def wait(self, timeout=None):
        if self.hang:
            raise subprocess.TimeoutExpired("dora", timeout)
        self.thread.join(timeout)
        return 0

    def poll(self):
        return None if self.hang or self.thread.is_alive() else 0


def worker(*, crash=False):
    """Stands in for launch_client: drives the service like the mock worker, in-process."""

    def launch(*, source, controller, service_factory, session_id, **rest):
        controller = Path(controller)
        controller.mkdir()
        result = dict(ok=False, source_sha256=hashlib.sha256(source).hexdigest(), error=None)
        evidence = Evidence()
        evidence.session_id = session_id
        try:
            with service_factory(evidence, controller / "task", result["source_sha256"]) as session:

                def call(operation, **arguments):
                    return session.call(dict(operation=operation, arguments=arguments))

                while True:
                    event = call("next")["event"]
                    if event is None:
                        break
                    if crash:
                        raise RuntimeError("worker crashed")
                    state = event["state"]
                    if event["kind"] == "request":
                        call("act", revision=state["revision"], kind="confirm", med=MED)
                    elif event["kind"] == "confirm_reply":
                        call("act", revision=state["revision"], kind="deliver", med=MED)
            result.update(ok=True, client=dict(ok=True, returncode=0))
        except (RuntimeError, ValueError) as exc:
            result.update(error=str(exc), client=dict(ok=False, returncode=1))
        (controller / "result.json").write_text(json.dumps(result))
        return result

    return launch


def BASE(tmp_path, sockets, monkeypatch, graph, launch, stopped=None):
    import p3_chain_run as tool

    stopped = [] if stopped is None else stopped

    def stop(process, plan, timer, *, acceptance_s, complete):
        if graph.thread is not None and not graph.hang:
            graph.thread.join(10)  # the stand-in client writes its verdict as it ends
        record = tool._stop_graph(
            process,
            plan,
            timer,
            acceptance_s=acceptance_s,
            complete=complete,
            terminate=lambda p: stopped.append("terminated"),
            reap=lambda cwd, patterns: stopped.append((str(cwd), patterns)),
        )
        if graph.thread is not None:
            graph.thread.join(10)
        return record

    def no_export(run, out):
        raise ValueError("no capture")

    monkeypatch.setattr(tool, "export_policy", no_export)
    monkeypatch.setattr(tool, "capture_runtime", lambda roots: {"trees": {}})
    (tmp_path / "bundle").mkdir()
    (tmp_path / "bundle/manifest.json").write_text("{}")
    return dict(
        root=ROOT,
        work=tmp_path / "chain",
        socket_dir=sockets,
        workspace=tmp_path / "workspace",
        bundle=tmp_path / "bundle",
        arm="trace",
        seed=401,
        session_id="seed401-trace",
        timeout_s=20,
        startup_timeout_s=20,
        source=SOURCE,
        env={"AISLE_SEEDS": "401"},
        spawn=graph.spawn,
        launch=launch,
        stop=stop,
        acceptance_s=5,
    )


def run(tmp_path, sockets, monkeypatch, graph, launch, **changes):
    import p3_chain_run as tool

    stopped = []
    options = BASE(tmp_path, sockets, monkeypatch, graph, launch, stopped)
    return tool.run_chain(**{**options, **changes}), stopped


def test_a_normal_chain_is_launched_closed_and_retained(tmp_path, sockets, monkeypatch):
    """TC-6/7, TRT-9/10, HAR-4: one chain runs through host, link and session to one outcome."""
    graph = Graph(monkeypatch)
    record, stopped = run(tmp_path, sockets, monkeypatch, graph, worker())
    work = tmp_path / "chain"
    host = json.loads((work / "controller/host-result.json").read_text())
    assert host["ok"] and host["termination"] == "cleanup_acknowledged"
    assert json.loads((work / "controller/task/summary.json").read_text())["ok"]
    assert record["worker_ok"] and record["classification"] == "success"
    assert set(record["timing"]) == {"startup_s", "active_s", "acceptance_s", "cleanup_s"}
    assert record["graph"] == dict(pid=4242, returncode=0, terminated=False, verdicts_complete=True)
    # the graph is always reaped by its own patterns, in its own run directory
    assert [cwd for cwd, _ in stopped] == [str(work / "run")]
    assert (
        "harness/p3_dora_host.py" in stopped[0][1] and "harness/rollout_client.py" in stopped[0][1]
    )
    assert record["reached_task"] is True and record["timing"]["startup_s"] < 15
    assert graph.env == {"AISLE_SEEDS": "401"}
    assert json.loads((work / "chain.json").read_text()) == record
    assert json.loads((work / "outcome.json").read_text())["classification"] == "success"
    # nothing here verifies guard traversal or exports a bundle; both are retained as such
    assert record["guard_traversal"]["guard_traversal_verified"] is False
    assert record["policy_export"]["ok"] is False
    assert record["measured_sessions"] == record["provider_calls"] == 0
    assert not (sockets / "seed401-trace.s").exists()


def test_a_worker_crash_still_stops_the_graph_and_is_retained(tmp_path, sockets, monkeypatch):
    """TRT-9, HAR-4: a worker failure cannot leave the graph running or hide in a success."""
    graph = Graph(monkeypatch, verdict=False, hang=True)
    record, stopped = run(
        tmp_path, sockets, monkeypatch, graph, worker(crash=True), acceptance_s=0.2
    )
    assert stopped[0] == "terminated" and len(stopped) == 2
    assert record["graph"]["terminated"] is True and record["graph"]["returncode"] is None
    assert not record["worker_ok"] and record["classification"] != "success"
    host = json.loads((tmp_path / "chain/controller/host-result.json").read_text())
    assert host["termination"] == "controller_closed" and host["reason"] == "controller-failure"
    assert set(record["timing"]) == {"startup_s", "active_s", "acceptance_s", "cleanup_s"}


def test_a_launch_refused_before_the_graph_starts_spawns_nothing(tmp_path, sockets, monkeypatch):
    """TRT-5/9: when the worker is not admitted, no graph is started and the chain is retained."""
    graph = Graph(monkeypatch)

    def refused(*, controller, source, **rest):
        Path(controller).mkdir()
        result = dict(
            ok=False, error="confinement refused", source_sha256=hashlib.sha256(source).hexdigest()
        )
        (Path(controller) / "result.json").write_text(json.dumps(result))
        return result

    record, stopped = run(tmp_path, sockets, monkeypatch, graph, refused)
    assert graph.thread is None and stopped == [] and record["graph"] == {}
    assert record["classification"] == "infrastructure_exclusion"
    assert set(record["timing"]) == {"startup_s", "active_s", "acceptance_s", "cleanup_s"}
    assert all(0 <= v < 5 for v in record["timing"].values())


def test_the_worker_source_must_be_the_prepared_candidate(tmp_path, sockets, monkeypatch):
    """CON-5, TRT-9: one candidate identity is bound across preparation and launch."""
    import p3_chain_run as tool

    graph = Graph(monkeypatch)
    plan = tool.prepare_chain(
        root=ROOT,
        work=tmp_path / "chain",
        socket_dir=sockets,
        session_id="c",
        candidate_sha256="a" * 64,
        timeout_s=5,
        startup_timeout_s=5,
        turn_epoch=1,
    )
    with pytest.raises(ValueError, match="candidate"):
        tool.launch_chain(
            plan,
            seed=401,
            arm="trace",
            bundle=tmp_path,
            workspace=tmp_path / "w",
            source=SOURCE,
            env={},
            spawn=graph.spawn,
        )
    assert graph.thread is None


def test_chain_environment_matches_a_t4_rollout_and_ignores_the_shell(monkeypatch):
    """CON-5, HAR-1: tier, seed, epoch and results are set here; sim identity is never ambient."""
    import p3_chain_run as tool

    monkeypatch.setattr(
        tool,
        "resolve_sim_identity",
        lambda extra, engine: dict(ok=True, sim_backend="metal", sim_engine="genesis"),
    )
    plan = dict(turn_epoch=1, results="/x/episodes.jsonl")
    ambient = dict(
        AISLE_SIM_ENGINE="nexus", AISLE_TASK_TIER="T0", AISLE_TURN_EPOCH="9", PATH="/bin"
    )
    env = tool.chain_env(plan, 400, ambient)
    assert env["AISLE_SEEDS"] == "400" and env["AISLE_TIER"] == "T4"
    assert env["AISLE_TURN_EPOCH"] == "1" and env["AISLE_RESULTS"] == "/x/episodes.jsonl"
    assert env["AISLE_TIMEOUT_S"] == "60" and env["AISLE_EMBODIMENT"] == "franka"
    assert (env["AISLE_SIM_ENGINE"], env["AISLE_SIM_BACKEND"]) == ("genesis", "metal")
    assert "AISLE_TASK_TIER" not in env and env["PATH"] == "/bin"
    monkeypatch.setattr(tool, "resolve_sim_identity", lambda e, g: dict(ok=False, detail="absent"))
    with pytest.raises(ValueError, match="absent"):
        tool.chain_env(plan, 400, ambient)


class Dead:
    """A `dora run` that exits at once, as on a refused graph."""

    pid = 99

    def poll(self):
        return 1

    def wait(self, timeout=None):
        return 1


def test_a_graph_that_dies_at_launch_is_noticed_long_before_the_startup_bound(
    tmp_path, sockets, monkeypatch
):
    """TRT-10, CON-5: a dead graph ends the chain in about a second, as a retained exclusion."""
    import time

    graph = Graph(monkeypatch)
    started = time.monotonic()
    record, stopped = run(
        tmp_path,
        sockets,
        monkeypatch,
        graph,
        worker(),
        spawn=lambda *a: Dead(),
        startup_timeout_s=120,
    )
    assert time.monotonic() - started < 30
    assert record["reached_task"] is False and not record["worker_ok"]
    assert record["classification"] == "infrastructure_exclusion"
    assert record["graph"]["returncode"] == 1 and len(stopped) == 1


def test_an_error_while_stopping_the_graph_does_not_replace_the_chain_record(
    tmp_path, sockets, monkeypatch
):
    """HAR-4: a cleanup failure is recorded beside the chain's own result."""
    import p3_chain_run as tool

    graph = Graph(monkeypatch)

    def broken(process, plan, timer, *, acceptance_s, complete):
        graph.thread.join(10)
        raise OSError("lsof failed")

    record = tool.run_chain(
        **{**BASE(tmp_path, sockets, monkeypatch, graph, worker()), "stop": broken}
    )
    assert record["graph"]["stop_error"] == "OSError: lsof failed"
    assert record["worker_ok"] and record["classification"] == "success"


def test_batch_halts_after_a_chain_that_never_reached_its_task(
    tmp_path, sockets, monkeypatch, capsys
):
    """CON-8, CON-5: JSON on stdout, exit 0 iff ok, and no further launches after a dead start."""
    import p3_chain_run as tool

    calls = []

    def chain(**options):
        calls.append(options["session_id"])
        good = dict(
            session_id=options["session_id"],
            reached_task=len(calls) < 2,
            worker_ok=True,
            guard_traversal=dict(guard_traversal_verified=True),
            policy_export=dict(ok=True),
        )
        return good

    monkeypatch.setattr(tool, "run_chain", chain)
    (tmp_path / "bundle").mkdir()
    argv = ["--out", str(tmp_path / "out"), "--socket-dir", str(sockets), "--bundle"]
    argv += [str(tmp_path / "bundle"), "--seeds", "400,401", "--workspace-dir"]
    assert tool.main([*argv, str(tmp_path / "w")]) == 1
    report = json.loads(capsys.readouterr().out)
    assert (
        calls == ["seed400-history", "seed400-trace"] and report["halted_after"] == "seed400-trace"
    )
    assert (
        report["ok"] is False and json.loads((tmp_path / "out/report.json").read_text()) == report
    )
    calls.clear()
    monkeypatch.setattr(tool, "run_chain", lambda **o: {**chain(**o), "reached_task": True})
    argv[1] = str(tmp_path / "out2")
    assert tool.main([*argv, str(tmp_path / "w2")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and len(report["chains"]) == 4 and report["halted_after"] is None


def test_a_graph_that_never_exits_is_stopped_once_the_verdicts_are_complete(
    tmp_path, sockets, monkeypatch
):
    """TC-7, TRT-10: the guard and recorder outlive the chain; stopping them is the normal end."""
    import time

    graph = Graph(monkeypatch, verdict=True, hang=True)
    started = time.monotonic()
    record, stopped = run(tmp_path, sockets, monkeypatch, graph, worker(), acceptance_s=60)
    assert time.monotonic() - started < 30, "acceptance ended on the verdict, not on the window"
    assert stopped[0] == "terminated"
    assert record["graph"]["terminated"] is True and record["graph"]["verdicts_complete"] is True
    assert record["classification"] == "success" and record["timing"]["acceptance_s"] < 30


def test_missing_verdicts_run_out_the_acceptance_window_and_exclude_the_chain(
    tmp_path, sockets, monkeypatch
):
    """TC-7, HAR-4: a chain whose private verdict never arrives is not a success."""
    graph = Graph(monkeypatch, verdict=False, hang=True)
    record, _ = run(tmp_path, sockets, monkeypatch, graph, worker(), acceptance_s=1)
    assert record["graph"]["verdicts_complete"] is False and record["worker_ok"]
    assert record["timing"]["acceptance_s"] >= 1 and record["classification"] != "success"
