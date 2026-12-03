"""Reset and goal change during active motion over the actual Dora host and transport.

No simulator, worker confinement or provider is involved: a scripted Dora node
plays the coordinator, and the controller side (TaskLink, TaskSession) runs here.
"""

import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/unit"))

pytestmark = pytest.mark.accept

TASK_OUTPUTS = ["robot_msg", "target_request", "return_request", "episode_feedback", "turn_done"]
TASK_INPUTS = ["reset_done", "human_msg", "plan_done", "turn"]

# One stage per coordinator turn. The next stage starts only when the host has
# acknowledged the current turn, which it does once the controller asks for more.
DRIVER = """
import json, os
from pathlib import Path
import pyarrow as pa
from dora import Node
stages = json.loads(os.environ["FIXTURE_STAGES"])
node = Node(); stage = -1
def start(stage):
    meta = dict(env_id=0, seq=stage + 1, turn_epoch=7, turn_id=stage, sim_time_ns=stage * 10000000)
    names = []
    for topic, payload, extra in stages[stage]:
        value = (pa.array([1], type=pa.uint32()) if topic == "reset_done"
                 else pa.array([json.dumps(payload)]))
        node.send_output(topic, value, dict(meta, **extra))
        names.append(topic)
    node.send_output("turn", pa.array([stage], type=pa.uint64()),
                     dict(meta, target_node="task", expected_inputs=sorted(names),
                          expected_counts=[1] * len(names)))
with Path("outputs.jsonl").open("a") as log:
    for event in node:
        if event["type"] != "INPUT":
            continue
        topic = event["id"]
        if topic == "tick":
            if stage == -1:
                stage = 0
                start(stage)
            continue
        identity = {k: v for k, v in event["metadata"].items() if k in ("goal_id", "request_id")}
        log.write(json.dumps(dict(stage=stage, topic=topic, value=event["value"].to_pylist(),
                                  identity=identity)) + "\\n")
        log.flush()
        if topic == "turn_done":
            if stage == len(stages) - 1:
                break
            stage += 1
            start(stage)
"""

RESET = ["reset_done", None, {"seed": 300}]
CLEANUP = ["reset_done", None, {"seed": 300, "request_id": "reset-cleanup"}]


def human(kind, med, goal):
    return ["human_msg", dict(kind=kind, med=med, text=kind), {"goal_id": goal}]


def plan_done(goal, request):
    return ["plan_done", {"ok": True}, {"goal_id": goal, "request_id": request}]


class Chain:
    def __init__(self, session, controller):
        self.session, self.controller = session, controller

    def next(self):
        return self.session.call(dict(operation="next", arguments={}))["event"]

    def act(self, kind, med):
        arguments = dict(revision=self.session.boundary.revision, kind=kind, med=med)
        return self.session.call(dict(operation="act", arguments=arguments))

    def outputs(self, topic):
        rows = [json.loads(line) for line in (self.controller / "outputs.jsonl").open()]
        return [(json.loads(r["value"][0]), r["identity"]) for r in rows if r["topic"] == topic]


def run_chain(tmp_path, stages, play):
    """Launch the two-node graph, let `play` drive the controller, return the retained records."""
    if shutil.which("dora") is None:
        pytest.skip("Dora CLI required")
    pytest.importorskip("dora")
    from test_p3_task_boundary import Evidence

    from aisle.harness.p3_dora_host import TaskLink, source_hashes
    from aisle.harness.p3_task_boundary import TaskSession
    from aisle.harness.reaper import reap_orphans

    controller = tmp_path.resolve() / "controller"
    controller.mkdir()
    with tempfile.TemporaryDirectory(prefix="p3-host-", dir="/tmp") as directory:
        socket_path = Path(directory).resolve() / "s"
        binding = dict(session_id="fixture", source_sha256="a" * 64, token="b" * 64)
        with TaskLink(socket_path, timeout_s=20, startup_timeout_s=30, **binding) as link:
            raw = json.dumps(
                dict(
                    version=2,
                    socket=str(socket_path),
                    timeout_s=20,
                    startup_timeout_s=30,
                    turn_epoch=7,
                    source_hashes=source_hashes(),
                    output=str(controller / "host-result.json"),
                    **binding,
                )
            ).encode()
            (controller / "host.json").write_bytes(raw)
            driver = controller / "driver.py"
            driver.write_text(DRIVER)

            def q(source):
                return dict(source=source, queue_size=100)

            host_args = [
                "-m",
                "aisle.harness.p3_dora_host",
                "--config",
                str(controller / "host.json"),
                "--config-sha256",
                hashlib.sha256(raw).hexdigest(),
            ]
            nodes = [
                dict(
                    id="driver",
                    path=sys.executable,
                    args=shlex.join([str(driver)]),
                    env=dict(FIXTURE_STAGES=json.dumps(stages)),
                    inputs={
                        "tick": "dora/timer/millis/100",
                        **{k: q(f"task/{k}") for k in TASK_OUTPUTS if k != "return_request"},
                    },
                    outputs=TASK_INPUTS,
                ),
                dict(
                    id="task",
                    path=sys.executable,
                    args=shlex.join(host_args),
                    env=dict(
                        PYTHONPATH=str(ROOT / "src"),
                        AISLE_LOCKSTEP="1",
                        AISLE_TURN_NODE="task",
                        AISLE_TURN_OUTPUTS=",".join(TASK_OUTPUTS),
                    ),
                    inputs={k: q(f"driver/{k}") for k in TASK_INPUTS},
                    outputs=TASK_OUTPUTS,
                ),
            ]
            graph = controller / "graph.yaml"
            graph.write_text(yaml.safe_dump(dict(nodes=nodes)))
            with (controller / "dora.log").open("w") as log:
                process = subprocess.Popen(
                    ["dora", "run", str(graph)],
                    cwd=controller,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    link.accept()
                    with TaskSession(
                        evidence=Evidence(),
                        transport=link,
                        output=controller / "task",
                        medicines=["a", "b"],
                        source_sha256=binding["source_sha256"],
                    ) as session:
                        chain = Chain(session, controller)
                        play(chain)
                        assert chain.next() is None, "the cleanup reset ends participant input"
                    assert process.wait(timeout=10) == 0, (controller / "dora.log").read_text()
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                    reap_orphans(controller, patterns=(str(driver), "aisle.harness.p3_dora_host"))
    receipt = json.loads((controller / "host-result.json").read_text())
    summary = json.loads((controller / "task/summary.json").read_text())
    return chain, receipt, summary


def test_reset_during_active_motion_over_dora(tmp_path):
    """TC-6/7, TRT-9: over Dora, a mid-motion reset starts clean; the stale completion is inert."""
    stages = [
        [RESET, human("request", "a", "g1")],
        [human("confirm_reply", "a", "g1")],
        [RESET],
        [plan_done("g1", "fixture/1/1"), human("request", "b", "g2")],
        [CLEANUP],
    ]

    def play(chain):
        assert chain.next()["kind"] == "reset"
        assert chain.next()["kind"] == "request"
        assert chain.act("confirm", "a")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "a")["motion_id"] == "motion-1-1"
        reset = chain.next()
        assert reset["kind"] == "reset" and reset["generation"] == 2
        assert reset["state"]["active"] is None
        fresh = chain.next()
        assert fresh["kind"] == "request" and fresh["med"] == "b"
        assert fresh["state"]["active"] is None
        assert chain.act("confirm", "b")["ok"]

    chain, receipt, summary = run_chain(tmp_path, stages, play)
    assert receipt["ok"] and receipt["termination"] == "cleanup_acknowledged"
    assert receipt["physical_completion"] == "unknown"
    assert summary["ok"] and summary["active"] is None and summary["motion_requests"] == 1
    assert [identity["goal_id"] for _, identity in chain.outputs("target_request")] == ["g1"]


def test_goal_change_during_active_motion_over_dora(tmp_path):
    """TC-7, TRT-9: over Dora, a new goal cannot start a motion until the previous one returns."""
    stages = [
        [RESET, human("request", "a", "g1")],
        [human("confirm_reply", "a", "g1")],
        [human("request", "b", "g2")],
        [human("confirm_reply", "b", "g2")],
        [plan_done("g1", "fixture/1/1")],
        [plan_done("g2", "fixture/1/2")],
        [CLEANUP],
    ]

    def play(chain):
        assert chain.next()["kind"] == "reset"
        assert chain.next()["kind"] == "request"
        assert chain.act("confirm", "a")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "a")["motion_id"] == "motion-1-1"
        changed = chain.next()
        assert changed["kind"] == "request" and changed["state"]["active"]["med"] == "a"
        assert chain.act("confirm", "b")["ok"]
        assert chain.next()["kind"] == "confirm_reply"
        assert chain.act("deliver", "b") == dict(ok=False, error="task_request_refused")
        assert chain.next()["motion_id"] == "motion-1-1"
        assert chain.act("deliver", "b")["motion_id"] == "motion-1-2"
        assert chain.next()["motion_id"] == "motion-1-2"

    chain, receipt, summary = run_chain(tmp_path, stages, play)
    assert receipt["ok"] and receipt["termination"] == "cleanup_acknowledged"
    assert summary["ok"] and summary["refused_calls"] == 1 and summary["motion_requests"] == 2
    requests = chain.outputs("target_request")
    assert [(p["target_med"], i["goal_id"]) for p, i in requests] == [("a", "g1"), ("b", "g2")]
    feedback = [(p["phase"], i["goal_id"]) for p, i in chain.outputs("episode_feedback")]
    blocked = feedback.index(("waiting_previous", "g2"))
    assert ("delivering", "g1") in feedback[:blocked]
    assert ("delivering", "g2") in feedback[blocked:]
