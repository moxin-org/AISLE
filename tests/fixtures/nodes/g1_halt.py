"""Asks the G1 driver for a halt in the middle of the script's motion, twice,
and leaves: whoever asked may be gone before the arm rests (HWP-23)."""

import json
import os

import pyarrow as pa
from dora import Node

AFTER = int(os.environ["HALT_AFTER_STATES"])

node = Node()
seen = 0
for event in node:
    if event["type"] != "INPUT":
        continue
    seen += 1
    if seen == AFTER:
        stamp = event["metadata"]["sim_time_ns"]
        request = {"halt_id": "h1", "reason": "test", "goal_id": None, "stamp_ns": stamp}
        node.send_output("halt", pa.array([json.dumps(request)]), {"sim_time_ns": stamp})
        node.send_output("halt", pa.array(["{broken"]), {"sim_time_ns": stamp})
        break
