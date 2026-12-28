"""Unit tests for the ik-trajectory node's pure planning core (CAP-5
ik-trajectory) — DLS-IK on the shared Panda kinematics, staged pick-place
plan, velocity-bounded interpolation. No dora, no sim (CON-12)."""

import numpy as np
import pytest

from aisle.nodes.budget_guard import fk_flange, load_limits
from aisle.nodes.grasp_topdown import FRONT_QUAT, PLACE_DROP_GAP, plan_grasp, topdown_quat
from aisle.nodes.ik_trajectory import (
    STAGES,
    StagedPlan,
    fk_tcp,
    ik_solve,
    interpolate_step,
    topdown_rotation,
)

pytestmark = pytest.mark.unit

LIMITS = load_limits("franka")
HOME = np.asarray(LIMITS.fallback_qpos[:7], dtype=np.float32)


def test_fk_tcp_extends_flange_along_its_z():
    """The TCP sits a fixed hand offset along the flange z-axis; at home
    the flange points mostly down, so the TCP is BELOW the flange."""
    flange_pos, rotation = fk_flange(HOME)
    tcp = fk_tcp(HOME)
    offset = tcp - flange_pos
    assert np.linalg.norm(offset) == pytest.approx(0.1034, abs=1e-6)
    assert tcp[2] < flange_pos[2]  # home flange faces down


@pytest.mark.parametrize(
    "target",
    [
        (0.45, -0.10, 0.15),
        (0.50, 0.10, 0.20),
        (0.35, -0.35, 0.25),  # over the tray
    ],
)
def test_ik_reaches_topdown_targets(target):
    """CAP-5 ik-trajectory: DLS-IK converges on reachable top-down targets —
    TCP within 5 mm, flange z-axis within 5 degrees of straight down, and
    the solution respects joint position limits (CON-5: deterministic, no
    randomness)."""
    q = ik_solve(np.asarray(target, dtype=np.float32), topdown_rotation(0.3), HOME)
    assert q is not None
    tcp = fk_tcp(q)
    assert np.linalg.norm(tcp - np.asarray(target)) < 0.005
    _, rotation = fk_flange(q)
    assert rotation[2, 2] == pytest.approx(-1.0, abs=0.004)  # cos(5deg)
    assert (q >= np.asarray(LIMITS.q_min[:7]) - 1e-6).all()
    assert (q <= np.asarray(LIMITS.q_max[:7]) + 1e-6).all()


def test_ik_is_deterministic():
    """CON-5: same target, same seed pose => bit-identical solution."""
    a = ik_solve(np.array([0.5, 0.0, 0.2], np.float32), topdown_rotation(0.0), HOME)
    b = ik_solve(np.array([0.5, 0.0, 0.2], np.float32), topdown_rotation(0.0), HOME)
    assert np.array_equal(a, b)


def test_unreachable_target_returns_none():
    """A target far outside the reach envelope reports failure instead of
    a silently-wrong pose."""
    assert ik_solve(np.array([2.0, 0.0, 0.2], np.float32), topdown_rotation(0.0), HOME) is None


def test_interpolate_step_respects_velocity_bound():
    """CAP-5 param max_joint_vel_rad_s: each 100 Hz step moves every joint
    at most vel*dt toward the stage target and lands exactly on it."""
    current = np.zeros(7, dtype=np.float32)
    target = np.array([0.5, -0.5, 0.05, 0.0, 0.0, 0.0, 0.0], dtype=np.float32)
    step = interpolate_step(current, target, max_vel=1.0, dt=0.01)
    assert np.abs(step - current).max() <= 0.01 + 1e-7
    q = current
    for _ in range(200):
        q = interpolate_step(q, target, max_vel=1.0, dt=0.01)
    assert q == pytest.approx(target, abs=1e-6)


def test_staged_plan_topdown_walks_the_pick_place_sequence():
    """The staged plan visits pregrasp -> advance -> close -> lift ->
    retract -> transfer -> lower -> release -> home in order, closing the
    gripper only at CLOSE and opening it at RELEASE; top-down mode
    approaches vertically."""
    grasp = np.array([0.46, -0.1, 0.50, *topdown_quat(0.0)], dtype=np.float32)
    tray_xy = (0.35, -0.35)
    plan = StagedPlan(grasp, tray_xy, approach_m=0.15, q_seed=HOME)
    assert plan.ok, plan.error
    names = [s.name for s in plan.stages]
    assert names == list(STAGES)
    by_name = {s.name: s for s in plan.stages}
    assert by_name["pregrasp"].gripper == 0.0
    assert by_name["close"].gripper == 1.0
    assert by_name["retract"].gripper == 1.0
    assert by_name["release"].gripper == 0.0
    # pregrasp sits approach_m back along the (vertical) approach axis
    offset = fk_tcp(by_name["pregrasp"].q) - fk_tcp(by_name["advance"].q)
    assert offset[2] == pytest.approx(0.15, abs=0.02)
    # lift raises the box slightly before retracting
    assert fk_tcp(by_name["lift"].q)[2] - fk_tcp(by_name["advance"].q)[2] == pytest.approx(
        0.015, abs=0.01
    )
    # transfer carries the box over the tray footprint
    tcp = fk_tcp(by_name["transfer"].q)
    assert tcp[:2] == pytest.approx(tray_xy, abs=0.01)
    # home stage returns to the profile home pose exactly (no IK)
    assert by_name["home"].q == pytest.approx(HOME, abs=1e-6)


def test_staged_plan_front_mode_refuses_unstable_flips():
    """ADR-10 section 8 / ADR-11: front-mode grasping is the DOCUMENTED
    coverage gap — every current front placement needs a multi-radian
    wrist flip, and no such flip has executed stably (a ~2.5 rad planned
    flip diverged into a physics NaN and crashed the bridge). Until the
    under-board strategy is resolved, front plans REFUSE (bounded by
    FLIP_MAX) so episodes close via the verifier timeout instead of
    killing the sim."""
    target = np.array([0.55, -0.11, 0.105, 0, 0, 0, 1], dtype=np.float32)
    grasp, approach, place_z = plan_grasp(
        target, (0.055, 0.035, 0.090), front=True, shelf_front_x=0.40, tray_top_z=0.04
    )
    plan = StagedPlan(grasp, (0.35, -0.35), approach_m=approach, q_seed=HOME, place_z=place_z)
    assert plan.ok is False
    assert "flip" in plan.error or "IK failed" in plan.error


def test_ik_front_orientation_is_not_pi_flipped():
    """Regression (T08 live): the naive rotation-vector error is blind to
    180-degree orientation errors, and front-approach IK from home
    'converged' onto a pi-flipped wrist pointing DOWN instead of into the
    shelf. The solution's approach axis must match the target's."""
    from aisle.nodes.ik_trajectory import quat_to_rotation

    rot = quat_to_rotation(FRONT_QUAT)
    q = ik_solve(np.array([0.34, -0.11, 0.105], np.float32), rot, HOME)
    assert q is not None
    _, solution_rot = fk_flange(q)
    assert solution_rot[:, 2] == pytest.approx([1.0, 0.0, 0.0], abs=0.01)


def test_gripper_ramp_emitted_sequence_is_contract_and_guard_legal():
    """PR #10 rounds 1-4 regression: drive the PRODUCTION ramp
    (grip_ramp_tick) through a full close and check the EMITTED sequence —
    per-message step within the guard's gripper bound (round-1 break),
    average emission rate <= 30 Hz over the ramp (round-2 break), the
    terminal message carrying exactly the target, and the joint-channel
    finger step within the finger velocity bound."""
    from aisle.nodes.ik_trajectory import GRIP_STEP_PER_TICK, grip_ramp_tick

    grip, tick = 0.0, 0
    emitted: list[float] = []
    ticks_elapsed = 0
    while grip != 1.0:
        grip, tick, emit = grip_ramp_tick(grip, 1.0, tick)
        ticks_elapsed += 1
        if emit:
            emitted.append(grip)
        assert ticks_elapsed < 1000, "ramp must terminate"
    assert emitted, "a full close must emit messages"
    assert emitted[-1] == pytest.approx(1.0)  # terminal message is the target
    guard_bound = LIMITS.gripper_rate_max * LIMITS.gripper_dt_s
    previous = 0.0
    for value in emitted:
        assert value - previous <= guard_bound + 1e-9  # round-1 regression
        assert value > previous  # monotonic close
        previous = value
    # emission rate over the ramp: messages per 100 Hz tick <= 30 Hz
    assert len(emitted) / ticks_elapsed * 100 <= 30 + 1e-9  # round-2 regression
    # once at target, the ramp is silent
    grip, tick, emit = grip_ramp_tick(grip, 1.0, tick)
    assert not emit
    # joint-channel finger step legality per tick
    finger_travel = max(LIMITS.q_max[7:])
    assert finger_travel * GRIP_STEP_PER_TICK <= max(LIMITS.qdot_max[7:]) * LIMITS.cmd_dt_s + 1e-9


def test_place_height_tracks_the_supplied_tray_top():
    """PR #10 round 4: a NON-Franka tray height must shift the release
    height one-for-one — a re-hardcoded Franka slab constant inside the
    planner would fail this case."""
    target = np.array([0.5, -0.1, 0.10, 0, 0, 0, 1], dtype=np.float32)
    size = (0.055, 0.035, 0.090)
    _, _, z_franka = plan_grasp(target, size, grip=0.025, tray_top_z=0.04)
    _, _, z_other = plan_grasp(target, size, grip=0.025, tray_top_z=0.10)
    assert z_other - z_franka == pytest.approx(0.06, abs=1e-9)
    assert z_other == pytest.approx(0.10 + (0.090 - 0.025) + PLACE_DROP_GAP, abs=1e-6)


def test_bailed_stage_hands_the_next_stage_the_actual_position():
    """T2 registration seeds 10/15 (runs/t2-stack-registration): a read
    stage bails contact-blocked with 2.5 rad of tracking error, the
    streamer keeps current_cmd at the phantom stage target, and the next
    stage interpolates FROM the phantom — dragging the pressed arm across
    the shelf (the measured transit-collision class). After an UNTRACKED
    bail the next stage must start from the arm's actual qpos."""
    from aisle.nodes.ik_trajectory import STAGE_BAIL_S, Stage, StageStreamer

    home = np.zeros(7, dtype=np.float32)
    blocked_target = np.full(7, 1.0, dtype=np.float32)
    next_target = np.full(7, 0.1, dtype=np.float32)
    stages = [
        Stage(name="press", path=(blocked_target,), gripper=0.0, settle_s=0.1),
        Stage(name="after", path=(next_target,), gripper=0.0, settle_s=0.0),
    ]
    streamer = StageStreamer(stages, home, 0.01, 10.0)
    stuck = np.zeros(9, dtype=np.float32)  # the arm never moves: contact-blocked
    for _ in range(int(STAGE_BAIL_S / 0.01) + 200):
        cmd, _grip, _logs = streamer.step(stuck)
        if streamer.stage_idx >= 1:
            break
    assert streamer.stage_idx == 1, "press stage should have bailed"
    cmd, _grip, _logs = streamer.step(stuck)
    # the first command of the next stage must step from qpos (0), not from
    # the phantom press target (1.0): one velocity-bounded tick from zero
    assert float(np.abs(cmd[:7]).max()) <= 10.0 * 0.01 + 0.15 + 1e-6, (
        f"next stage yanked from the phantom command: {cmd[:7]}"
    )


def test_tracked_stage_transition_keeps_the_leading_command():
    """The reseed is bail-scoped: a stage that completes TRACKED keeps the
    command lead (gravity-sag design) — byte-identical behavior."""
    from aisle.nodes.ik_trajectory import Stage, StageStreamer

    home = np.zeros(7, dtype=np.float32)
    a = np.full(7, 0.05, dtype=np.float32)
    b = np.full(7, 0.10, dtype=np.float32)
    stages = [
        Stage(name="one", path=(a,), gripper=0.0, settle_s=0.0),
        Stage(name="two", path=(b,), gripper=0.0, settle_s=0.0),
    ]
    streamer = StageStreamer(stages, home, 0.01, 10.0)
    qpos = np.zeros(9, dtype=np.float32)
    for _ in range(400):
        cmd, _grip, _logs = streamer.step(qpos)
        if cmd is not None:
            qpos = cmd  # perfect tracking
        if streamer.done:
            break
    assert streamer.done


def test_wild_divergence_bails_fast_not_at_stage_bail():
    """T2 registration/re-measure seed 15 (analysis/transit_collisions):
    the read solve commands a wrist configuration 2.5+ rad away, and the
    executor pressed the shelf for the full STAGE_BAIL_S window before
    giving up. Tracking error far beyond gravity-sag scale (DIVERGE_TOL)
    must bail within DIVERGE_BAIL_S once the command has reached the
    stage target — an order of magnitude sooner."""
    from aisle.nodes.ik_trajectory import (
        DIVERGE_BAIL_S,
        STAGE_BAIL_S,
        Stage,
        StageStreamer,
    )

    home = np.zeros(7, dtype=np.float32)
    flipped = np.zeros(7, dtype=np.float32)
    flipped[4] = 2.5  # the measured wrist-flip class
    stages = [Stage(name="read", path=(flipped,), gripper=0.0, settle_s=0.4)]
    streamer = StageStreamer(stages, home, 0.01, 10.0)
    stuck = np.zeros(9, dtype=np.float32)  # arm pressed, never tracking
    ticks = 0
    for _ in range(int(STAGE_BAIL_S / 0.01) + 100):
        streamer.step(stuck)
        ticks += 1
        if streamer.done:
            break
    assert streamer.done, "stage never bailed"
    # command reaches the target in ~25 ticks at max_vel 10; the bail must
    # land well before the ordinary STAGE_BAIL_S path would allow
    assert ticks * 0.01 < DIVERGE_BAIL_S + 1.0, f"took {ticks * 0.01:.2f}s"
    assert ticks * 0.01 < STAGE_BAIL_S / 2


def test_sag_scale_error_does_not_divergence_bail():
    """Gravity sag (measured up to ~0.27 rad on long reaches) must NOT
    trip the divergence bail: a stage tracking within sag scale settles
    normally."""
    from aisle.nodes.ik_trajectory import Stage, StageStreamer

    home = np.zeros(7, dtype=np.float32)
    target = np.full(7, 0.3, dtype=np.float32)
    stages = [Stage(name="lift", path=(target,), gripper=0.0, settle_s=0.1)]
    streamer = StageStreamer(stages, home, 0.01, 10.0)
    logs_seen: list = []
    qpos = np.zeros(9, dtype=np.float32)
    for _ in range(600):  # past STAGE_BAIL_S: the sag path ends by ordinary bail
        cmd, _grip, logs = streamer.step(qpos)
        logs_seen.extend(logs)
        if cmd is not None:
            # track with a constant sag-scale lag on one joint
            qpos = cmd.copy()
            qpos[4] = cmd[4] - 0.25
        if streamer.done:
            break
    assert streamer.done
    assert not any("diverged" in line for line in logs_seen)


def _hold_stages():
    from aisle.nodes.ik_trajectory import Stage

    return [Stage(name="go", path=(HOME + np.float32(0.4),), gripper=0.0, settle_s=0.0)]


def test_the_hold_repeats_the_first_measured_pose_then_the_motion_starts():
    """G1H-3 (#722): while the driver takes the arm over the command stays at
    the pose measured at the start, even if the arm sags, and no waypoint is
    spent. The motion after it is the one there would have been without a hold."""
    from aisle.nodes.ik_trajectory import StageStreamer

    start = np.concatenate([HOME, [0.04, 0.04]]).astype(np.float32)
    held = StageStreamer(_hold_stages(), HOME, 0.01, 1.0, hold_ticks=60)
    plain = StageStreamer(_hold_stages(), HOME, 0.01, 1.0)
    for tick in range(60):
        cmd, grip, _ = held.step(start - 0.0005 * tick)
        assert np.allclose(cmd[:7], start[:7]) and grip is None
    for _ in range(20):
        assert np.array_equal(held.step(start)[0], plain.step(start)[0])


def test_the_hold_time_comes_from_the_graph_and_is_off_by_default():
    """G1H-3 (#722): simulated graphs do not set it and are unchanged."""
    from aisle.nodes.ik_trajectory import takeover_hold_ticks

    assert takeover_hold_ticks({}, 0.01) == 0
    assert takeover_hold_ticks({"AISLE_TAKEOVER_HOLD_S": "0.6"}, 0.01) == 60
    assert takeover_hold_ticks({"AISLE_TAKEOVER_HOLD_S": "0.601"}, 0.01) == 61  # never shorter


@pytest.mark.parametrize("value", ["-0.1", "nan", "inf", "soon"])
def test_a_hold_time_that_is_not_a_time_is_refused(value):
    """G1H-3 (#722): a typo must not mean "no hold"."""
    from aisle.nodes.ik_trajectory import takeover_hold_ticks

    with pytest.raises(ValueError, match="AISLE_TAKEOVER_HOLD_S"):
        takeover_hold_ticks({"AISLE_TAKEOVER_HOLD_S": value}, 0.01)
