"""so101-driver contract behavior over the loopback bus (Phase 6 prep,
ADR-phase6-prep; CON-12 — no hardware, no lerobot import)."""

import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

from aisle.embodiment import SO101_JOINTS
from aisle.nodes.so101_driver import (
    GRIP_CLOSE_RAD,
    GRIP_OPEN_RAD,
    MAX_STEP_RAD,
    LoopbackBus,
    clamp_step,
    from_lerobot,
    grip_to_rad,
    make_bus,
    rad_to_grip,
    to_lerobot,
)

pytestmark = pytest.mark.unit


def test_clamp_step_bounds_every_joint_per_tick():
    current = np.zeros(6, dtype=np.float32)
    wild = np.array([2.0, -2.0, 0.01, 0.0, 3.0, -0.02], dtype=np.float32)
    stepped = clamp_step(current, wild)
    assert float(np.abs(stepped).max()) <= MAX_STEP_RAD + 1e-7
    assert stepped[2] == pytest.approx(0.01)


def test_the_gripper_topics_are_normalized_over_the_profiles_range():
    """TC-3, TC-4, env/CONTRACT.md: 0.0 = open, 1.0 = closed, as in simulation."""
    physics = Path(__file__).resolve().parents[2] / "src/aisle/scenes/physics.toml"
    profiles = [
        v
        for v in _tables(tomllib.loads(physics.read_text()))
        if v.get("gripper_open_qpos") == GRIP_OPEN_RAD
    ]
    assert [p["gripper_close_qpos"] for p in profiles] == [GRIP_CLOSE_RAD]
    assert (grip_to_rad(0.0), grip_to_rad(1.0)) == pytest.approx((GRIP_OPEN_RAD, GRIP_CLOSE_RAD))
    assert rad_to_grip(grip_to_rad(0.3)) == pytest.approx(0.3)
    assert (grip_to_rad(-1), grip_to_rad(7)) == pytest.approx((GRIP_OPEN_RAD, GRIP_CLOSE_RAD))


def _tables(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _tables(value)


def test_lerobot_gets_degrees_for_the_arm_and_percent_open_for_the_gripper():
    """lerobot 0.3.2 with use_degrees; its gripper is 0..100 in every mode."""
    q = np.array([0.1, -0.2, np.pi / 2, 0.0, 1.0, GRIP_OPEN_RAD], dtype=np.float32)
    sent = to_lerobot(q)
    assert list(sent) == [f"{name}.pos" for name in SO101_JOINTS]
    assert sent["elbow_flex.pos"] == pytest.approx(90.0, abs=1e-4)
    assert sent["gripper.pos"] == pytest.approx(100.0)
    q[5] = GRIP_CLOSE_RAD
    assert to_lerobot(q)["gripper.pos"] == pytest.approx(0.0, abs=1e-4)
    assert from_lerobot(to_lerobot(q)) == pytest.approx(q, abs=1e-6)


def test_loopback_bus_tracks_commands_with_lag():
    bus = LoopbackBus()
    assert bus.read_positions().shape == (len(SO101_JOINTS),)
    bus.write_positions(np.full(len(SO101_JOINTS), 0.3, dtype=np.float32))
    first = bus.read_positions()
    assert float(np.abs(first).max()) <= MAX_STEP_RAD + 1e-7  # one tick, one step
    for _ in range(20):
        q = bus.read_positions()
    assert np.allclose(q, 0.3, atol=1e-6)


def test_make_bus_refuses_empty_and_never_imports_lerobot_for_loopback():
    with pytest.raises(ValueError, match="AISLE_SO101_PORT"):
        make_bus("")
    before = set(sys.modules)
    bus = make_bus("loopback")
    assert isinstance(bus, LoopbackBus)
    assert not any(m.startswith("lerobot") for m in set(sys.modules) - before), (
        "loopback must never import lerobot (CI has no vla extra)"
    )


def test_disconnect_is_idempotent_state():
    bus = LoopbackBus()
    bus.disconnect()
    assert not bus.connected


def test_hw_calibration_template_builds_and_self_checks(tmp_path):
    """ADR-phase6-prep: the documented template must survive its own
    stage-0 parity check — a fresh station starts from a self-consistent
    artifact and drift is measured against it, never against sim."""
    import subprocess
    import sys as _sys
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parents[2]
    tool = root / "tools" / "hw_calibration.py"
    template = subprocess.run(
        [_sys.executable, str(tool), "--template"], capture_output=True, text=True
    )
    assert template.returncode == 0
    artifact = tmp_path / "calibration.toml"
    artifact.write_text(template.stdout)
    check = subprocess.run(
        [_sys.executable, str(tool), "--check", "--artifact", str(artifact)],
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stdout + check.stderr
    import json as _json

    assert _json.loads(check.stdout) == {"ok": True, "problems": []}
