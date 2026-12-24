"""Scripted arm producer for the G1 loopback graph: holds one pose at 100 Hz,
falls silent, asks for a reset, and then commands again."""

import os

import numpy as np
import pyarrow as pa
from dora import Node

HOLD_TICKS = int(os.environ["SCRIPT_HOLD_TICKS"])
SILENT_TICKS = 50  # longer than the driver's 0.2 s lease
POSE = np.array([float(v) for v in os.environ["SCRIPT_POSE"].split(",")], dtype=np.float32)

node = Node()
tick = 0
started = False
state_ns = 0
for event in node:
    if event["type"] != "INPUT":
        continue
    if event["id"] == "joint_state":
        started = True  # the driver is up: nothing is lost before this
        state_ns = event["metadata"]["sim_time_ns"]
        continue
    if not started:
        continue
    tick += 1
    if tick == HOLD_TICKS + SILENT_TICKS:
        node.send_output("reset", pa.array(np.array([0], dtype=np.uint32)), {"request_id": "r1"})
    if tick <= HOLD_TICKS or tick > HOLD_TICKS + 2 * SILENT_TICKS:
        node.send_output("joint_cmd", pa.array(POSE), {"env_id": 0, "sim_time_ns": state_ns})
