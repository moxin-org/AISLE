"""pick-at-so101-planner: so_arm101_node.pick waypoints -> dry run + SPEC move requests.

Skipped unless the vendor package is importable (install it or set
AISLE_SO101_NODE_SRC to a so-arm101-dora-node checkout with so_arm101_node.pick).
"""

from __future__ import annotations

import json
import os

import numpy as np
import pytest

from aisle.nodes import pick_at_so101_planner as pap
from aisle.nodes.spec_so101_planner import NS, plan_steps

pytestmark = pytest.mark.unit

try:
    pap.import_pick()
except ImportError:
    if os.environ.get("AISLE_SO101_NODE_SRC"):
        raise  # pointed at a checkout that does not import: a broken setup, not a skip
    pytest.skip("so_arm101_node.pick not importable", allow_module_level=True)

# grasp-planner-topdown's grasp_pose for seed 0 of the SPEC planner's baseline rollout
# (xyz, quaternion xyzw), with its approach distance (front grasp, 5.3 cm from the shelf).
SEED0_POSE = [0.29293, -0.014427, 0.224951, -0.487547, 0.51215, -0.51215, 0.487547]
SEED0_META = {"approach_m": 0.053, "place_tcp_z": 0.27}


def make_planner(sent):
    return pap.PickAtPlanner(
        lambda topic, value: sent.append(json.loads(value.to_pylist()[0])),
        stride_deg=8.0,
        max_speed_deg_s=57.3,
    )


def respond(planner, sent, **reply):
    request = sent[-1]
    return planner.on_response({"request_id": request["request_id"], **reply}, 1.0)


def test_stage_speeds_match_the_spec_planners_for_the_same_stages():
    from types import SimpleNamespace

    profile = {"trajectory_retract_vel_scale": 0.25, "trajectory_transfer_vel_scale": 0.2}
    speeds = pap.stage_speeds(profile, 57.3)
    for name, vel in [("lift", 0.5), ("retract", 0.25), ("transfer", 0.2), ("lower", 0.35)]:
        stage = SimpleNamespace(name=name, path=(np.zeros(5),), gripper=1.0, vel=vel)
        assert speeds[name] == plan_steps([stage], 8.0, 57.3)[0].params["speed_deg_s"]
    assert speeds["rise"] == speeds["home"] == 57.3


def test_a_grasp_becomes_enable_then_a_dry_run_before_every_move():
    sent: list = []
    planner = make_planner(sent)
    status = planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    assert status.startswith("plan ready: 13 stages")
    steps = planner.queue
    assert steps[0].verb == f"{NS}.enable_torque"
    pairs = list(zip(steps[1::2], steps[2::2], strict=True))
    for plan, move in pairs:
        assert plan.verb == pap.PLAN_VERB and move.verb == pap.MOVE_VERB
        assert plan.params == move.params and plan.stage == move.stage
    stages = list(dict.fromkeys(move.stage for _, move in pairs))
    assert stages == [
        "rise", "staging", "pregrasp", "preclose", "advance", "close", "lift", "retract",
        "transfer", "lower", "release", "clear", "home",
    ]  # fmt: skip
    grip = {move.stage: move.params["joints"]["gripper"] for _, move in pairs}
    assert (grip["pregrasp"], grip["advance"], grip["close"], grip["release"]) == (
        100.0,
        40.0,
        30.0,
        100.0,
    )
    close = next(move for _, move in pairs if move.stage == "close").params["joints"]
    # the SPEC planner's joints at this grasp (wrist roll 92.8: jaw across the box)
    assert close["wrist_roll"] == pytest.approx(92.79, abs=0.5)
    assert close["shoulder_lift"] == pytest.approx(-50.71, abs=0.5)


def test_a_blocked_dry_run_aborts_before_the_move():
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    planner.on_turn()
    respond(planner, sent, ok=True, code="OK")  # enable
    planner.on_turn()
    assert sent[-1]["verb"] == pap.PLAN_VERB
    line = respond(planner, sent, ok=True, code="OK", data={"blockers": ["NOT_ENABLED"]})
    assert "dry run was refused" in line and "NOT_ENABLED" in line
    assert not planner.busy
    planner.on_turn()
    assert sent[-1]["verb"] == pap.PLAN_VERB  # nothing more was sent


def test_a_refused_dry_run_aborts_whatever_its_code():
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    planner.on_turn()
    respond(planner, sent, ok=True, code="OK")
    planner.on_turn()
    line = respond(planner, sent, ok=False, code="NOT_REACHED", msg="floor")
    assert "dry run was refused: NOT_REACHED" in line
    assert not planner.busy


def test_an_accepted_dry_run_is_followed_by_its_move():
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    planner.on_turn()
    respond(planner, sent, ok=True, code="OK")
    assert planner.enabled
    planner.on_turn()
    plan = sent[-1]
    respond(planner, sent, ok=True, code="OK", data={"blockers": []})
    planner.on_turn()
    assert sent[-1]["verb"] == pap.MOVE_VERB
    assert sent[-1]["params"] == plan["params"]


def test_an_unreachable_grasp_is_reported_and_nothing_is_queued():
    sent: list = []
    planner = make_planner(sent)
    far = [0.9, 0.0, 0.22, *SEED0_POSE[3:]]
    status = planner.on_grasp_pose(np.asarray(far, dtype=np.float32), SEED0_META)
    assert status.startswith("plan failed: ")
    assert not planner.busy


def test_a_second_grasp_while_busy_is_ignored():
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    queued = list(planner.queue)
    status = planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    assert status == "ignored: a plan is executing"
    assert planner.queue == queued


def test_the_graph_env_selects_the_waypoint_source():
    from aisle.nodes.spec_so101_planner import Planner, make_planner

    kwargs = {"stride_deg": 8.0, "max_speed_deg_s": 57.3}
    staged = make_planner("staged_plan", lambda *_: None, **kwargs)
    assert type(staged) is Planner
    assert isinstance(make_planner("so101_pick", lambda *_: None, **kwargs), pap.PickAtPlanner)
    with pytest.raises(ValueError, match="AISLE_PLANNER_WAYPOINTS='ik'"):
        make_planner("ik", lambda *_: None, **kwargs)


def _answer_ok_until(planner, sent, step):
    """Answer every request ok until ``step`` is the one pending."""
    planner.on_turn()
    while planner.queue[0] is not step:
        verb = planner.queue[0].verb
        data = {"blockers": []} if verb == pap.PLAN_VERB else {}
        planner.on_response({"request_id": sent[-1]["request_id"], "ok": True, "code": "0",
                             "data": data}, 1.0)  # fmt: skip
        planner.on_turn()


@pytest.mark.parametrize("code", ["NOT_REACHED", "PREEMPTED", "TRACKING_ERROR", "SOMETHING_NEW"])
def test_a_failed_advance_aborts_before_the_gripper_closes(code):
    """The dry run of the close checks limits and the floor, not that the advance arrived:
    a move that does not answer ok ends the plan."""
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    moves = [s for s in planner.queue if s.verb == pap.MOVE_VERB]
    last_advance = [s for s in moves if s.stage == "advance"][-1]
    _answer_ok_until(planner, sent, last_advance)
    assert sent[-1]["verb"] == pap.MOVE_VERB and planner.queue[1].stage == "close"
    line = planner.on_response(
        {"request_id": sent[-1]["request_id"], "ok": False, "code": code, "msg": "stopped"}, 2.0
    )
    assert f"plan aborted at advance: {code}" in line
    assert not planner.busy
    before = len(sent)
    planner.on_turn()
    assert len(sent) == before  # no close, no dry run of it
    assert all(r["params"].get("joints", {}).get("gripper") != 30.0 for r in sent)


def test_a_failed_enable_aborts_the_plan():
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    planner.on_turn()
    line = respond(planner, sent, ok=False, code="HARDWARE_ERROR", msg="servo 3")
    assert "plan aborted at enable: HARDWARE_ERROR" in line
    assert not planner.busy and not planner.enabled


@pytest.mark.parametrize("blocked", [False, True])
def test_release_must_open_before_clear_even_when_the_controller_answers_ok(blocked):
    """M0-5, TC-5: contact during grasp and carry is normal, a stuck release is not."""
    sent: list = []
    planner = make_planner(sent)
    planner.on_grasp_pose(np.asarray(SEED0_POSE, dtype=np.float32), SEED0_META)
    for stage in ("close", "lift", "release"):
        move = next(s for s in planner.queue if s.stage == stage and s.verb == pap.MOVE_VERB)
        _answer_ok_until(planner, sent, move)
        line = respond(
            planner,
            sent,
            ok=True,
            code="0",
            data={"gripper_blocked": stage != "release" or blocked},
        )
    before = len(sent)
    planner.on_turn()
    if blocked:
        assert "plan aborted at release" in line
        assert planner.log[-1]["gripper_blocked"] is True
        assert not planner.busy
        assert len(sent) == before
    else:
        assert planner.queue[0].stage == "clear"
        assert len(sent) == before + 1 and sent[-1]["verb"] == pap.PLAN_VERB
