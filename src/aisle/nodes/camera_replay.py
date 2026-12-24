"""camera-replay: recorded frames, sent the way a camera on the robot would.

It stands in for the camera driver in a hardware graph that has no camera yet
(HWP-8), so what it sends is `hardware_dry_run`, never robot evidence. A
recording is `frames/<camera>/<stamp>.npz`, the layout of
`aisle.harness.trace_recorder`, and the VER-8 block the frames were taken with
as `calibration.json`. A run's trace folder is not one as it stands: it has no
such file, and its frames are the judged ones only, seconds apart.

Frames leave at their recorded spacing. `sim_time_ns` is the capture time on
the host's monotonic clock, the one the arm driver stamps its states with
(HWP-7; the uncertainty of that alignment is not measured). Colour and depth of
one frame share it. A late tick sends the newest frame only and `source_seq`
shows the gap. The recording plays once: repeating it would show an old scene as
a new one. Simulator truth in the recording is not sent
(TC-9).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from aisle.verifier.calibration import CALIBRATION_VERSION, calibration_sha256

CLOCK = "hardware_monotonic"
CAMERAS = ("overhead", "wrist")


class CameraReplay:
    def __init__(self, recording: Path) -> None:
        self.calibration = json.loads((recording / "calibration.json").read_text())
        if self.calibration.get("calibration_version") != CALIBRATION_VERSION:
            raise ValueError(f"{recording}: unsupported calibration version")
        self._left = {
            camera: [
                (seq, int(path.stem), path)
                for seq, path in enumerate(sorted((recording / "frames" / camera).glob("*.npz")))
            ]
            for camera in CAMERAS
        }
        if not self._left["overhead"]:
            raise ValueError(f"{recording}: no overhead frames")
        if not any(self._has_depth(path) for _, _, path in self._left["overhead"]):
            raise ValueError(f"{recording}: no overhead frame has depth")
        self._first_ns = min(rows[0][1] for rows in self._left.values() if rows)
        self._start_ns: int | None = None

    @property
    def done(self) -> bool:
        return not any(self._left.values())

    def info(self) -> dict:
        return {
            "backend": "camera-replay",
            "clock": CLOCK,
            "evidence": "hardware_dry_run",
            "calibration": self.calibration,
            "calibration_sha256": calibration_sha256(self.calibration),
        }

    def tick(self, now_ns: int) -> list[tuple[str, np.ndarray, dict]]:
        """What the cameras have delivered since the last tick."""
        if self._start_ns is None:
            self._start_ns = now_ns
        out = []
        for camera, rows in self._left.items():
            due = [r for r in rows if r[1] - self._first_ns <= now_ns - self._start_ns]
            if not due:
                continue
            self._left[camera] = rows[len(due) :]
            seq, device_ns, path = due[-1]
            stamps = {
                "sim_time_ns": self._start_ns + device_ns - self._first_ns,
                "env_id": 0,
                "source_seq": seq,
                "device_ns": device_ns,
                "host_receipt_ns": now_ns,
                "clock": CLOCK,
            }
            out += [
                (f"{kind}_{camera}", image.reshape(-1), {**stamps, **self._shape(image)})
                for kind, image in self._images(camera, path)
            ]
        return out

    @staticmethod
    def _has_depth(path: Path) -> bool:
        with np.load(path, allow_pickle=False) as data:
            return "depth" in data

    def _images(self, camera: str, path: Path) -> list[tuple[str, np.ndarray]]:
        with np.load(path, allow_pickle=False) as data:
            images = [("rgb", data["rgb"].astype(np.uint8, casting="safe"))]
            if camera == "overhead" and "depth" in data:
                depth = data["depth"]
                if not np.issubdtype(depth.dtype, np.floating):
                    raise ValueError(f"{path}: depth is {depth.dtype}, not float metres")
                depth = depth.astype(np.float32)
                valid = np.isfinite(depth) & (depth > 0)
                images.append(("depth", np.where(valid, depth, np.float32(0))))
        width, height = self.calibration[camera]["resolution"]
        for kind, image in images:
            if image.shape != ((height, width, 3) if kind == "rgb" else (height, width)):
                raise ValueError(
                    f"{path}: {kind} {image.shape} does not have the calibrated "
                    f"resolution {width}x{height}"
                )
        return images

    @staticmethod
    def _shape(image: np.ndarray) -> dict:
        enc = "rgb8" if image.ndim == 3 else "depth32f"
        return {"h": image.shape[0], "w": image.shape[1], "enc": enc}


def main() -> None:  # pragma: no cover - dora runtime
    import os
    import sys
    import time

    import pyarrow as pa
    from dora import Node

    from aisle.topics import make_sender

    replay = CameraReplay(Path(os.environ["AISLE_CAMERA_RECORDING"]))
    node = Node()
    send = make_sender(node)
    announced = False
    for event in node:
        if event["type"] == "STOP":
            break
        if event["type"] != "INPUT":
            continue
        now_ns = time.monotonic_ns()
        if not announced:
            meta = {"sim_time_ns": now_ns, "env_id": 0}
            send("bridge_info", pa.array([json.dumps(replay.info())]), meta)
            announced = True
        for topic, image, meta in replay.tick(now_ns):
            send(topic, pa.array(image), meta)
        if replay.done:
            print("camera-replay: the recording is over", file=sys.stderr)
            break


if __name__ == "__main__":  # pragma: no cover
    main()
