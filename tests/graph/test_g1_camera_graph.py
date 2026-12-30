"""From camera frames to arm motion with the nodes a robot would run and no
simulator: camera-replay, detector, planner, trajectory, guard, gateway and
driver (HWP-8, TC-9, BG-1; ADR-g1-driver). One rendered frame is replayed and
the arm is simulated: `hardware_dry_run`, not robot evidence. No box is in
the hand, so this says nothing about grasping."""

import json
import os
from pathlib import Path

import numpy as np
import pytest
import yaml
from test_g1_loopback_graph import with_operator

from aisle.harness.trace_recorder import write_camera_frame
from aisle.nodes.budget_guard import load_limits

pytestmark = pytest.mark.graph

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_NODES = REPO_ROOT / "tests" / "fixtures" / "nodes"
NODES = REPO_ROOT / "src" / "aisle" / "nodes"
FRAMES = REPO_ROOT / "tests" / "fixtures" / "verifier" / "golden_frames.npz"
TARGET = "amoxicillin"
# The frame shows the Franka shelf. With the camera mounted this much further
# along, the same picture shows the boxes on the G1's shelf.
MOUNT_SHIFT = np.array([-0.1115, 0.097, 0.77])
FRAME_NS = 66_666_667  # 15 Hz


def _q(source: str) -> dict:
    return {"source": source, "queue_size": 100}


def _record(folder: Path, seconds: float) -> np.ndarray:
    """One still scene for `seconds`; returns where the target box is."""
    with np.load(FRAMES) as data:
        calibration = json.loads(str(data["calibration"]))
        still = {"rgb": data["before_rgb_overhead"], "depth": data["before_depth_overhead"]}
        index = list(data["med_names"]).index(TARGET)
        truth = data["before_oracle_state"].reshape(-1, 7)[index, :3] + MOUNT_SHIFT
    mount = calibration["overhead"]["cam_to_base"]
    mount["pos"] = (np.array(mount["pos"]) + MOUNT_SHIFT).tolist()
    (folder / "calibration.json").write_text(json.dumps(calibration))
    first = write_camera_frame(folder / "frames", "overhead", 0, still)
    for i in range(1, int(seconds * 1e9 / FRAME_NS)):
        os.link(first, first.with_name(f"{i * FRAME_NS:020d}.npz"))
    return truth


def _node(name: str, path: Path, inputs: dict, outputs: list, **env: str) -> dict:
    spec = {"id": name, "path": str(path), "inputs": inputs, "outputs": outputs}
    return {**spec, "env": {"AISLE_EMBODIMENT": "g1_right", **env}}


def _graph(tmp_path: Path, recording: Path, out: Path) -> Path:
    recorded = {
        "target_pose": "detected-pose/target_pose",
        "joint_cmd_safe": "budget-guard/joint_cmd_safe",
        "violation": "budget-guard/violation",
        "joint_state": "g1-driver/joint_state",
        "gripper_state": "g1-driver/gripper_state",
        "driver_info": "g1-driver/bridge_info",
        "plan_done": "ik-trajectory/plan_done",
    }
    nodes = [
        _node(
            "camera-replay",
            NODES / "camera_replay.py",
            {"tick": "dora/timer/millis/5"},
            ["bridge_info", "rgb_overhead", "depth_overhead", "rgb_wrist"],
            AISLE_CAMERA_RECORDING=str(recording),
        ),
        _node(
            "request",
            FIXTURE_NODES / "target_request.py",
            {"joint_state": "g1-driver/joint_state"},
            ["target_request"],
            TARGET_MED=TARGET,
        ),
        _node(
            "detected-pose",
            NODES / "l2_pose.py",
            {
                "bridge_info": _q("camera-replay/bridge_info"),
                "rgb_overhead": _q("camera-replay/rgb_overhead"),
                "depth_overhead": _q("camera-replay/depth_overhead"),
                "target_request": _q("request/target_request"),
            },
            ["target_pose"],
            AISLE_MAX_PICTURE_AGE_S="0.5",
        ),
        _node(
            "grasp-planner",
            NODES / "grasp_topdown.py",
            {"target_pose": _q("detected-pose/target_pose")},
            ["grasp_pose"],
        ),
        _node(
            "ik-trajectory",
            NODES / "ik_trajectory.py",
            {
                "grasp_pose": _q("grasp-planner/grasp_pose"),
                "joint_state": {"source": "g1-driver/joint_state", "queue_size": 1},
            },
            ["joint_cmd", "gripper_cmd", "plan_done"],
            AISLE_TURN_OUTPUTS="plan_done",  # what makes it say so when done
            AISLE_TAKEOVER_HOLD_S="0.6",  # longer than the driver's takeover
        ),
        _node(
            "budget-guard",
            NODES / "budget_guard.py",
            {
                "tick": "dora/timer/millis/5000",
                "joint_state": "g1-driver/joint_state",
                "joint_cmd": _q("ik-trajectory/joint_cmd"),
                "gripper_cmd": _q("ik-trajectory/gripper_cmd"),
            },
            ["joint_cmd_safe", "gripper_cmd_safe", "violation", "guard_stats"],
            AISLE_GUARD_START="measured",
        ),
        _node(
            "g1-driver",
            FIXTURE_NODES / "g1_rehearsal_driver.py",
            {
                "tick": "dora/timer/millis/10",
                "joint_cmd": _q("budget-guard/joint_cmd_safe"),
                "gripper_cmd": _q("budget-guard/gripper_cmd_safe"),
            },
            ["joint_state", "gripper_state", "bridge_info", "reset_refused"],
            REHEARSAL_START_OFFSET="0",
            REHEARSAL_BLOCKED="0",
            REHEARSAL_GATED="1",
            AISLE_GATEWAY_RECORDS=str(tmp_path),
        ),
        _node(
            "recorder",
            FIXTURE_NODES / "recorder.py",
            {topic: _q(source) for topic, source in recorded.items()},
            [],
            RECORDER_OUT=str(out),
            RECORDER_DURATION_S="1",
            RECORDER_AWAIT="plan_done:1",
        ),
    ]
    graph = tmp_path / "dataflow.yaml"
    graph.write_text(yaml.safe_dump({"nodes": with_operator(nodes)}, sort_keys=False))
    return graph


@pytest.fixture
def run(tmp_path, dataflow):
    # the detector can take more than 20 s to load; every frame is a link to one file
    truth = _record(tmp_path, seconds=120)
    out = tmp_path / "records.jsonl"
    dataflow.run_until_settled(_graph(tmp_path, tmp_path, out), out, deadline_s=150)
    return dataflow.read(out), truth


def test_a_camera_frame_becomes_a_whole_pick_motion(run, tmp_path):
    """HWP-8, TC-9, BG-1: every stage from pixels to the driver, in free run."""
    records, truth = run
    rows = {name: [r for r in records if r["id"] == name] for name in {r["id"] for r in records}}
    found = np.array(rows["target_pose"][0]["values"][:3])
    assert np.abs(found - truth).max() < 0.005
    # the picture was fresh when the detector took it (#716): without the limit it was 7 to
    # 11 s old, because pictures queue while the model loads. Detection itself takes 0.7 s
    pose = rows["target_pose"][0]
    assert pose["wall_t"] - pose["metadata"]["sim_time_ns"] / 1e9 < 4.0
    assert "violation" not in rows
    infos = [(r["wall_t"], json.loads(r["text"])) for r in rows["driver_info"]]
    armed = next(n for n, (_, info) in enumerate(infos) if info["armed"])
    let_go = [t for t, info in infos[armed:] if info["reason"]]
    assert all(t > rows["joint_cmd_safe"][-1]["wall_t"] for t in let_go)  # only once it is over
    arm = np.array([r["values"][:7] for r in rows["joint_state"]])
    assert np.abs(arm - arm[0]).max() > 0.5  # it went somewhere
    grip = np.array([r["values"][0] for r in rows["gripper_state"]])
    assert grip.max() > 0.85 and grip[-1] < 0.05  # closed, then opened
    home = np.array(load_limits("g1_right").fallback_qpos[:7])
    assert np.abs(arm[-1] - home).max() < 0.1
    audit = [
        json.loads(line) for line in (tmp_path / "actuation-audit.jsonl").read_text().splitlines()
    ]
    assert not {r["decision"] for r in audit} & {"hold", "refuse", "stop"}
