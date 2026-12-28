"""The fingers have one motion allowance in time, whichever command moves them
(BG-7, THR-5; issue #726). Before, each gripper message was allowed a 30 Hz step
however often messages arrived."""

import json
import sys
import types

import numpy as np
import pyarrow as pa
import pytest

from aisle.harness.actuation_gateway import AuditStream
from aisle.harness.gateway_wire import LiveGateway, mint_capability
from aisle.nodes.budget_guard import (
    FingerAllowance,
    fingers_to_gripper,
    gripper_to_fingers,
    load_limits,
    main,
)

pytestmark = pytest.mark.unit

TICK_NS = 10_000_000
EMBODIMENTS = ("franka", "so101", "g1_right")


class FakeNode:
    def __init__(self, events):
        self.now = 0.0
        self.sent = []
        self._events = events

    def __iter__(self):
        for now, topic, value, metadata in self._events:
            self.now = now
            yield {
                "type": "INPUT",
                "id": topic,
                "value": pa.array(np.atleast_1d(np.asarray(value, dtype=np.float32))),
                "metadata": {"env_id": 0, **metadata},
            }

    def send_output(self, topic, value, metadata=None):
        self.sent.append((topic, value.to_pylist()))


def _arm(gripper, limits):
    q = np.array(limits.fallback_qpos, dtype=np.float32)
    q[limits.n_arm_dof :] = gripper_to_fingers(gripper, limits)
    return q


def _guard(commands, monkeypatch, embodiment="franka", stamped=True):
    """Finger positions on the gripper scale after each command, and the
    violations. `commands` are (tick, topic, gripper value)."""
    limits = load_limits(embodiment)
    events = []
    for tick, topic, value in commands:
        payload = _arm(value, limits) if topic == "joint_cmd" else value
        meta = {"sim_time_ns": tick * TICK_NS} if stamped else {}
        # a stamped stream runs on simulated time: the wall clock stands still
        events.append((0.0 if stamped else tick / 100, topic, payload, meta))
    node = FakeNode(events)
    fake = types.ModuleType("dora")
    fake.Node = lambda: node
    monkeypatch.setitem(sys.modules, "dora", fake)
    monkeypatch.setenv("AISLE_EMBODIMENT", embodiment)
    monkeypatch.delenv("AISLE_GUARD_START", raising=False)
    monkeypatch.delenv("AISLE_LOCKSTEP", raising=False)
    main(clock=lambda: node.now)
    positions = [
        fingers_to_gripper(np.array(v, np.float32), limits) if t == "joint_cmd_safe" else v[0]
        for t, v in node.sent
        if t.endswith("_safe")
    ]
    violations = [json.loads(v[0]) for t, v in node.sent if t == "violation"]
    return positions, violations


def _gateway(commands, embodiment="franka"):
    """The same through the gateway, one turn per tick."""
    limits = load_limits(embodiment)
    gateway = LiveGateway(mint_capability("fingers"), limits, AuditStream())
    results = []
    for tick in sorted({t for t, _, _ in commands}):
        now = tick * TICK_NS
        for _, topic, value in (c for c in commands if c[0] == tick):
            payload = _arm(value, limits) if topic == "joint_cmd" else np.array([value], np.float32)
            result, _ = gateway.submit(topic, payload, sim_time_ns=now, now_ns=now)
            results.append(result)
        gateway.end_turn()
    return gateway.reference()[1], results


def _step(limits):
    return limits.gripper_rate_max * limits.gripper_dt_s


@pytest.mark.parametrize("embodiment", EMBODIMENTS)
def test_full_gripper_steps_at_100_hz_keep_the_finger_speed_limit(embodiment, monkeypatch):
    """BG-7: messages faster than 30 Hz earn no extra motion, and say so."""
    limits = load_limits(embodiment)
    ticks = 6
    commands = [(t, "gripper_cmd", 1.0) for t in range(1, ticks + 1)]
    positions, violations = _guard(commands, monkeypatch, embodiment)
    allowed = _step(limits) + limits.gripper_rate_max * (ticks - 1) / 100
    assert positions[-1] == pytest.approx(allowed, abs=1e-4)
    assert {v["reason"] for v in violations} == {"velocity"}


def test_the_two_channels_draw_on_one_allowance(monkeypatch):
    """BG-7: joint steps between gripper steps cannot add their own speed."""
    limits = load_limits("franka")
    commands = [(t, "gripper_cmd" if t % 4 == 0 else "joint_cmd", 1.0) for t in range(12)]
    positions, _ = _guard(commands, monkeypatch)
    assert positions[-1] <= _step(limits) + limits.gripper_rate_max * 0.11 + 1e-4


def test_the_gateway_applies_the_allowance_itself():
    """BG-7, THR-5: the gateway does not rely on the guard for it."""
    limits = load_limits("franka")
    reached, results = _gateway([(t, "gripper_cmd", 1.0) for t in range(1, 7)])
    assert reached == pytest.approx(_step(limits) + limits.gripper_rate_max * 0.05, abs=1e-4)
    assert {r["decision"] for r in results} == {"clamp"}


def test_a_legal_ramp_passes_unchanged(monkeypatch):
    """BG-7: the ramps in use today are not touched: 0.04 per 40 ms on the
    gripper channel, repeated or refined on the joint channel."""
    refined = []
    for t in range(1, 80):
        value = min(1.0, 0.01 * t)
        if t % 4 == 0:
            refined.append((t, "gripper_cmd", value))
        refined.append((t, "joint_cmd", value))
    positions, violations = _guard(refined, monkeypatch)
    assert violations == []
    assert positions == pytest.approx([v for _, _, v in refined], abs=1e-6)
    assert max(r["clamp_delta"] for r in _gateway(refined)[1]) <= 1e-6
    steps = [(4 * i, "gripper_cmd", min(1.0, 0.04 * i)) for i in range(1, 26)]
    assert _guard(steps, monkeypatch)[1] == []


@pytest.mark.parametrize("embodiment", EMBODIMENTS)
def test_a_joint_ramp_at_the_limit_is_no_violation(embodiment, monkeypatch):
    """BG-7: float rounding must not turn a legal stream into violations."""
    limits = load_limits(embodiment)
    per_tick = limits.gripper_rate_max / 100 * 0.99999
    ramp = [(t, "joint_cmd", min(1.0, per_tick * t)) for t in range(1, 90)]
    assert _guard(ramp, monkeypatch, embodiment)[1] == []
    assert max(r["clamp_delta"] for r in _gateway(ramp, embodiment)[1]) <= 1e-6


def test_what_the_guard_passes_the_gateway_passes(monkeypatch):
    """BG-7, THR-5: the same rule on both sides, so a guard-safe stream is not
    limited a second time beyond rounding."""
    rng = np.random.default_rng(5)
    asked = [(t, "gripper_cmd", float(rng.uniform(0, 1))) for t in range(1, 300)]
    safe, _ = _guard(asked, monkeypatch)
    replay = [(t, topic, value) for (t, topic, _), value in zip(asked, safe, strict=True)]
    assert max(r["clamp_delta"] for r in _gateway(replay)[1]) <= 1e-6


def test_a_pause_earns_one_step_and_no_more(monkeypatch):
    """BG-7: the allowance does not pile up while the fingers rest."""
    limits = load_limits("franka")
    commands = [(0, "gripper_cmd", 0.0), (500, "gripper_cmd", 1.0), (500, "gripper_cmd", 1.0)]
    positions, _ = _guard(commands, monkeypatch)
    assert positions[-1] == pytest.approx(_step(limits), abs=1e-4)


def test_an_old_stamp_earns_nothing(monkeypatch):
    """BG-7: repeating or turning back the time stamp is no way to more motion."""
    limits = load_limits("franka")
    commands = [(t, "gripper_cmd", 1.0) for t in (9, 3, 9, 3, 9)]
    positions, _ = _guard(commands, monkeypatch)
    assert positions[-1] == pytest.approx(_step(limits), abs=1e-4)


def test_commands_without_a_stamp_use_the_guards_clock(monkeypatch):
    """BG-7: a graph that does not stamp keeps moving, at the same limit."""
    limits = load_limits("franka")
    commands = [(t, "gripper_cmd", 1.0) for t in range(6)]
    positions, _ = _guard(commands, monkeypatch, stamped=False)
    assert positions[-1] == pytest.approx(_step(limits) + limits.gripper_rate_max * 0.05, abs=1e-4)


@pytest.mark.parametrize("first_stamped", [True, False])
def test_a_stream_that_stamps_only_some_commands_keeps_moving(first_stamped):
    """BG-7: the guard's clock and the simulated stamps have different origins.
    Once a command was stamped, stamps are the time: one without a stamp earns
    nothing, and neither origin can freeze the fingers or refill them."""
    limits = load_limits("franka")
    fingers, wall = FingerAllowance(limits), 5 * 86_400 * 10**9
    travelled = 0.0
    for tick in range(1, 101):
        stamped = (tick % 2 == 1) == first_stamped
        left = fingers.at(tick * TICK_NS if stamped else wall + tick * TICK_NS, stamped=stamped)
        fingers.spend(left)
        travelled += left
    assert travelled == pytest.approx(_step(limits) + limits.gripper_rate_max * 0.98, abs=0.02)


def test_a_stale_open_joint_command_opens_slowly(monkeypatch):
    """BG-7: one finger position for both channels. A joint command that still
    says open after the gripper closed must not throw the fingers open."""
    close = [(4 * i, "gripper_cmd", min(1.0, 0.04 * i)) for i in range(1, 26)]
    positions, violations = _guard([*close, (101, "joint_cmd", 0.0)], monkeypatch)
    assert positions[-1] == pytest.approx(1.0 - 0.0125, abs=1e-4)
    assert {v["reason"] for v in violations} == {"velocity"}
