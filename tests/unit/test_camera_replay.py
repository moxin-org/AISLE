"""camera-replay: recorded frames on the wire as a hardware camera sends them
(TC-2, TC-3, TC-9, HWP-7, HWP-8; ADR-g1-driver)."""

import json

import numpy as np
import pytest

from aisle.harness.trace_recorder import write_camera_frame
from aisle.nodes.camera_replay import CameraReplay
from aisle.verifier.calibration import build_calibration_v1

MS = 1_000_000
STAMPS = [5_000 * MS, 5_033 * MS, 5_067 * MS]  # depth on every other frame
START = 777_000 * MS


def _calibration(resolution=(8, 6)) -> dict:
    return build_calibration_v1(
        (0.5, 0.0, 1.2), (0.5, 0.0, 0.0), resolution, 55, (0, 0, 0.05), (4, 3), 70, np.eye(3)
    )


@pytest.fixture
def recording(tmp_path):
    for i, stamp in enumerate(STAMPS):
        arrays = {"rgb": np.full((6, 8, 3), i, np.uint8)}
        if i % 2 == 0:
            arrays |= {
                "depth": np.full((6, 8), 1.0 + i, np.float32),
                "seg": np.ones((6, 8), np.int32),
            }
        write_camera_frame(tmp_path / "frames", "overhead", stamp, arrays)
    write_camera_frame(
        tmp_path / "frames", "wrist", STAMPS[1], {"rgb": np.zeros((3, 4, 3), np.uint8)}
    )
    (tmp_path / "calibration.json").write_text(json.dumps(_calibration()))
    return tmp_path


def _play(replay, times_ms):
    return [[(t, a, m) for t, a, m in replay.tick(START + ms * MS)] for ms in times_ms]


def test_frames_leave_at_their_recorded_spacing_on_the_host_clock(recording):
    """HWP-7, TC-2: the stamp is the capture time on the clock the arm uses."""
    sent = [m for tick in _play(CameraReplay(recording), range(0, 80, 5)) for _, _, m in tick]
    stamps = sorted({m["sim_time_ns"] - START for m in sent})
    assert stamps == [0, 33 * MS, 67 * MS]
    assert all(0 <= m["host_receipt_ns"] - m["sim_time_ns"] < 5 * MS for m in sent)
    assert {m["clock"] for m in sent} == {"hardware_monotonic"}
    assert {m["device_ns"] for m in sent} == set(STAMPS)


def test_colour_and_depth_of_one_frame_share_their_stamp(recording):
    """TC-9: the pose estimate pairs them by stamp."""
    first = {t: m for t, _, m in CameraReplay(recording).tick(START)}
    assert set(first) == {"rgb_overhead", "depth_overhead"}
    assert first["rgb_overhead"]["sim_time_ns"] == first["depth_overhead"]["sim_time_ns"]


def test_payloads_follow_the_image_contract(recording):
    """TC-3: flat arrays with h, w and enc."""
    topics = {t: (a, m) for t, a, m in CameraReplay(recording).tick(START)}
    rgb, meta = topics["rgb_overhead"]
    assert (rgb.dtype, rgb.shape) == (np.uint8, (6 * 8 * 3,))
    assert (meta["h"], meta["w"], meta["enc"]) == (6, 8, "rgb8")
    depth, meta = topics["depth_overhead"]
    assert (depth.dtype, depth.shape) == (np.float32, (6 * 8,))
    assert meta["enc"] == "depth32f"


def test_no_simulator_truth_is_ever_sent(recording):
    """TC-9: a recorded segmentation mask stays in the file."""
    sent = {t for tick in _play(CameraReplay(recording), range(0, 80, 5)) for t, _, _ in tick}
    assert sent == {"rgb_overhead", "depth_overhead", "rgb_wrist"}


def test_a_late_tick_sends_the_newest_frame_and_the_gap_shows(recording):
    """HWP-7: frames that were skipped are visible in source_seq."""
    replay = CameraReplay(recording)
    replay.tick(START)
    late = {t: (a, m) for t, a, m in replay.tick(START + 70 * MS)}
    rgb, meta = late["rgb_overhead"]
    assert rgb[0] == 2 and meta["source_seq"] == 2


def test_after_the_last_frame_nothing_is_sent_again(recording):
    """HWP-8: an old scene is never shown as a new one."""
    replay = CameraReplay(recording)
    _play(replay, [0, 40, 70])
    assert replay.done and replay.tick(START + 500 * MS) == []


def test_invalid_depth_leaves_as_zero(recording):
    """TC table: depth in metres, 0 = invalid."""
    depth = np.ones((6, 8), np.float32)
    depth[0, :3] = [np.nan, np.inf, -1.0]
    frame = {"rgb": np.zeros((6, 8, 3), np.uint8), "depth": depth}
    write_camera_frame(recording / "frames", "overhead", STAMPS[0], frame)
    sent = {t: a for t, a, _ in CameraReplay(recording).tick(START)}["depth_overhead"]
    assert list(sent[:4]) == [0, 0, 0, 1]


def test_the_announcement_carries_the_calibration_and_says_replay(recording):
    """VER-8, HWP-8, THR-16: never mistaken for a camera on a robot."""
    info = CameraReplay(recording).info()
    assert info["calibration"] == _calibration()
    assert info["backend"] == "camera-replay"
    assert info["evidence"] == "hardware_dry_run"


def test_a_frame_of_another_size_than_the_calibration_is_refused(recording):
    """HWP-3: the intrinsics would give a wrong pose without a sign of it."""
    (recording / "calibration.json").write_text(json.dumps(_calibration((640, 480))))
    with pytest.raises(ValueError, match="resolution"):
        CameraReplay(recording).tick(START)


def test_depth_that_is_not_in_metres_is_refused(recording):
    """TC table: a depth camera's own integers are millimetres."""
    frame = {"rgb": np.zeros((6, 8, 3), np.uint8), "depth": np.full((6, 8), 750, np.uint16)}
    write_camera_frame(recording / "frames", "overhead", STAMPS[0], frame)
    with pytest.raises(ValueError, match="metres"):
        CameraReplay(recording).tick(START)


def test_an_overhead_recording_without_depth_is_refused_at_the_start(recording):
    """TC-9: the pose node would wait for ever and not say why."""
    for stamp in STAMPS:
        frame = {"rgb": np.zeros((6, 8, 3), np.uint8)}
        write_camera_frame(recording / "frames", "overhead", stamp, frame)
    with pytest.raises(ValueError, match="depth"):
        CameraReplay(recording)


@pytest.mark.parametrize("missing", ["calibration.json", "frames"])
def test_an_incomplete_recording_is_refused_at_the_start(recording, missing):
    """HWP-3: no default calibration, no silent camera."""
    (recording / missing).rename(recording / "elsewhere")
    with pytest.raises((ValueError, FileNotFoundError)):
        CameraReplay(recording)
