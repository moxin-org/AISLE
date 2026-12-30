"""An operator without a keyboard for live G1 graphs (SPEC 560 HLT-5, HLT-6): is
there all the time, and arms every release after a delay. The console itself is
tested in test_g1_operator_graph.py."""

import json
import os

import pyarrow as pa
from dora import Node

#: seconds from hearing of a release to arming: the first one, the later ones
FIRST_S, LATER_S = 0.0, float(os.environ["OPERATOR_REARM_S"])

node = Node()
arm_at: tuple[int, str] | None = None
heard: set[str] = set()
now = 0
for event in node:
    if event["type"] != "INPUT":
        continue
    if event["id"] == "tick":
        now += 1
        here = {"operator": "fixture", "stamp_ns": now}
        node.send_output("operator_present", pa.array([json.dumps(here)]))
        if arm_at is not None and now >= arm_at[0]:
            body = {**here, "disarm_id": arm_at[1], "reason": "test"}
            node.send_output("operator_arm", pa.array([json.dumps(body)]))
            arm_at = None
    elif event["id"] == "bridge_info":
        info = json.loads(event["value"][0].as_py())
        if info["armed"] or info["halted"] or "awaiting_state" in (info["reason"] or ""):
            continue
        if info["disarm_id"] in heard:  # said again when the operator appeared
            continue
        arm_at = now + int((LATER_S if heard else FIRST_S) * 20), info["disarm_id"]
        heard.add(info["disarm_id"])
