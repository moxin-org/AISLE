"""The guard on hardware sends nothing until the measured arm is near the pose
it computes from (BG-6; issue #712). Simulated graphs keep the old behaviour."""

import json
import sys
import types
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest
import yaml

from aisle.nodes.budget_guard import START_SILENCE_S, StartGate, load_limits, main

pytestmark = pytest.mark.unit

LIMITS = load_limits("g1_right")
HOME = np.array(LIMITS.fallback_qpos, dtype=np.float32)
AWAY = HOME + np.float32(0.2)
GRAPHS = Path(__file__).resolve().parents[2] / "graphs"
HARDWARE_DRIVERS = {"g1_driver.py", "gated_g1.py", "so101_driver.py", "gated_so101.py"}


class FakeNode:
    def __init__(self, timed_events):
        self.now = 0.0
        self.sent = []
        self._events = timed_events

    def __iter__(self):
        for now, topic, value in self._events:
            self.now = now
            yield {
                "type": "INPUT",
                "id": topic,
                "value": pa.array(np.atleast_1d(np.asarray(value, dtype=np.float32))),
                "metadata": {"env_id": 0},
            }

    def send_output(self, topic, value, metadata=None):
        self.sent.append((round(self.now, 3), topic, value.to_pylist()))


def _run(events, monkeypatch, start="measured"):
    node = FakeNode(events)
    fake = types.ModuleType("dora")
    fake.Node = lambda: node
    monkeypatch.setitem(sys.modules, "dora", fake)
    monkeypatch.setenv("AISLE_EMBODIMENT", "g1_right")
    monkeypatch.setenv("AISLE_GUARD_START", start)
    main(clock=lambda: node.now)
    return node


def _passed(node):
    return [(t, topic) for t, topic, _ in node.sent if topic.endswith("_safe")]


def _reasons(node):
    return [json.loads(v[0])["reason"] for _, topic, v in node.sent if topic == "violation"]


def _stream(pose, start, n=5, dt=0.01):
    """The arm at `pose`, and a command for home after every state."""
    rows = []
    for i in range(n):
        t = start + i * dt
        rows += [(t, "joint_state", pose), (t, "joint_cmd", HOME)]
    return rows


def test_nothing_passes_while_the_arm_is_away_from_home(monkeypatch):
    """BG-6: neither channel, and one violation says why, not one per command."""
    events = _stream(AWAY, 0.0) + [(0.05, "gripper_cmd", 0.5)]
    node = _run(events, monkeypatch)
    assert _passed(node) == []
    assert _reasons(node) == ["not_at_home"]


def test_commands_pass_once_the_arm_is_near_home(monkeypatch):
    """BG-6: the arm was brought home, and nothing else has to be done."""
    node = _run(_stream(AWAY, 0.0) + _stream(HOME + np.float32(0.03), 1.0), monkeypatch)
    assert [t for t, _ in _passed(node)] == [1.0, 1.01, 1.02, 1.03, 1.04]


def test_a_motion_that_begins_with_the_gripper_is_no_violation(monkeypatch):
    """BG-6: ik-trajectory sends the gripper first, and that step is kept."""
    events = [(0.0, "joint_state", HOME), (0.0, "gripper_cmd", 0.01), (0.0, "joint_cmd", HOME)]
    node = _run(events, monkeypatch)
    assert [topic for _, topic in _passed(node)] == ["gripper_cmd_safe", "joint_cmd_safe"]
    assert _reasons(node) == []


def test_gripper_commands_alone_do_not_keep_the_start_valid(monkeypatch):
    """BG-6, G1H-3: the driver's arm lease runs on joint commands only."""
    grips = [(0.1 * i, "gripper_cmd", 0.0) for i in range(1, 9)]
    node = _run(_stream(HOME, 0.0) + grips + _stream(AWAY, 0.85), monkeypatch)
    assert len([t for t, topic in _passed(node) if topic == "joint_cmd_safe"]) == 5


def test_the_arm_may_leave_home_while_commands_keep_coming(monkeypatch):
    """BG-6 is about the start: a running motion is not stopped by it."""
    node = _run(_stream(HOME, 0.0) + _stream(AWAY, 0.05), monkeypatch)
    assert len(_passed(node)) == 10 and _reasons(node) == []


def test_after_silence_the_arm_has_to_be_home_again(monkeypatch):
    """BG-6, G1H-3: the driver has let go of the arm, so the reference is stale."""
    later = 0.04 + START_SILENCE_S + 0.05
    node = _run(_stream(HOME, 0.0) + _stream(AWAY, later), monkeypatch)
    assert len(_passed(node)) == 5 and _reasons(node) == ["not_at_home"]


@pytest.mark.parametrize(
    "pose", [None, np.full(9, np.nan), HOME[:3]], ids=["never seen", "not a number", "too short"]
)
def test_an_unknown_pose_is_not_home(monkeypatch, pose):
    """BG-6, BG-3: fails closed and never raises."""
    states = [] if pose is None else [(0.0, "joint_state", pose)]
    node = _run([*states, (0.01, "joint_cmd", HOME)], monkeypatch)
    assert _passed(node) == [] and _reasons(node) == ["not_at_home"]


def test_an_old_pose_is_not_home():
    """BG-6: the state stream may have stopped while the arm moved."""
    gate = StartGate(LIMITS)
    gate.on_state(HOME, 0.0)
    assert not gate.passes(1.0)


def test_simulated_graphs_are_unchanged(monkeypatch):
    """BG-3: without the setting a command is never dropped."""
    node = _run(_stream(AWAY, 0.0), monkeypatch, start="")
    assert len(_passed(node)) == 5 and _reasons(node) == []


def test_a_misspelt_setting_stops_the_guard_at_the_start(monkeypatch):
    """BG-6: a typo must not switch the check off."""
    with pytest.raises(SystemExit, match="AISLE_GUARD_START"):
        _run([], monkeypatch, start="mesured")


def test_every_hardware_graph_switches_the_check_on():
    """BG-6: forgetting it would bring the unchecked start back."""
    checked = 0
    for path in GRAPHS.glob("*.yaml"):
        nodes = yaml.safe_load(path.read_text())["nodes"]
        drivers = {n["id"] for n in nodes if Path(n.get("path", "")).name in HARDWARE_DRIVERS}
        for guard in (n for n in nodes if Path(n.get("path", "")).name == "budget_guard.py"):
            if drivers:
                checked += 1
                assert guard["env"]["AISLE_GUARD_START"] == "measured", path.name
                state = guard["inputs"]["joint_state"]
                source = state["source"] if isinstance(state, dict) else state
                assert source.split("/")[0] in drivers, path.name
    assert checked


def _moves_during_the_takeover(nodes: list[dict]) -> bool:
    """A motion node in front of a driver that takes the arm over gradually."""
    env = {Path(n.get("path", "")).name: n.get("env", {}) for n in nodes}
    drivers = env.keys() & {"g1_driver.py", "gated_g1.py"}
    if not drivers or "ik_trajectory.py" not in env:
        return False
    takeover = max(float(env[d].get("AISLE_G1_TAKEOVER_S", 0.5)) for d in drivers)
    return float(env["ik_trajectory.py"].get("AISLE_TAKEOVER_HOLD_S", 0)) <= takeover


def test_every_hardware_graph_holds_still_during_the_takeover():
    """G1H-3 (#722): a motion that starts before the driver has the arm leaves
    the arm behind. No committed graph has both nodes yet; this waits for it."""
    pair = [{"path": "a/g1_driver.py"}, {"path": "a/ik_trajectory.py"}]
    assert _moves_during_the_takeover(pair)
    pair[1]["env"] = {"AISLE_TAKEOVER_HOLD_S": "0.6"}
    assert not _moves_during_the_takeover(pair)
    for path in GRAPHS.glob("*.yaml"):
        assert not _moves_during_the_takeover(yaml.safe_load(path.read_text())["nodes"]), path.name
