"""Asks for one medicine, once, when the arm driver is up."""

import json
import os

import pyarrow as pa
from dora import Node

node = Node()
for event in node:
    if event["type"] == "INPUT":
        request = json.dumps({"target_med": os.environ["TARGET_MED"]})
        node.send_output("target_request", pa.array([request]), {"env_id": 0, "sim_time_ns": 0})
        break
