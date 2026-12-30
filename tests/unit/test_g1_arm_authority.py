"""The G1 driver holds its own arm up (HWP-5, G1H-3; ADR-g1-driver amendment
on arm authority).

The loopback arm follows whatever it is told, so it cannot show an arm that
is too weak. `SaggingArm` is a quasi-static PD arm under the URDF's gravity:
it settles where the PD torque plus the feedforward balances the load."""

import numpy as np
import pytest
from g1_operator import arm as operator_arm
from g1_operator import attended

from aisle.hardware.g1_gravity import right_arm_gravity
from aisle.nodes.budget_guard import load_limits
from aisle.nodes.g1_driver import (
    ARM_EFFORT_NM,
    ARM_KP,
    DT_NS,
    FOLLOW_LIMIT_RAD,
    FOLLOW_TICKS,
    MAX_LEAD_RAD,
    MAX_STEP_RAD,
    MODE_MACHINE_REQUIRED,
    G1Driver,
    LoopbackGripperBus,
)

pytestmark = pytest.mark.unit

HOME = np.array([-1.2, -0.1, 0.0, 0.3, 0.0, 1.5, 0.0], dtype=np.float32)


class SaggingArm:
    """Moves each tick toward the torque balance; `load` scales gravity and
    `blocked` stops the arm where it is, as a contact would."""

    MOBILITY = 0.005  # rad per tick per Nm: settles, and stays below 1/ARM_KP

    def __init__(self, q: np.ndarray, load: float = 1.0) -> None:
        self.q = np.asarray(q, dtype=float).copy()
        self.load = load
        self.blocked = False
        self.log: list[tuple[np.ndarray, float, np.ndarray]] = []

    def write_arm(self, q_cmd, weight, tau_ff) -> None:
        self.log.append((np.array(q_cmd, dtype=float), float(weight), np.array(tau_ff)))

    def read_state(self) -> dict:
        if self.log and not self.blocked:
            q_cmd, weight, tau_ff = self.log[-1]
            if weight >= 1.0:
                torque = ARM_KP * (q_cmd - self.q) + tau_ff
                self.q += self.MOBILITY * (torque - self.load * right_arm_gravity(self.q))
        return {"q": self.q.astype(np.float32), "mode_machine": MODE_MACHINE_REQUIRED}

    def torque(self) -> np.ndarray:
        q_cmd, _, tau_ff = self.log[-1]
        return ARM_KP * (q_cmd - self.q) + tau_ff


def _run(arm, target, ticks, clock=None, driver=None):
    clock = clock if clock is not None else [0]
    driver = driver or attended(G1Driver(arm, LoopbackGripperBus(), now_ns=lambda: clock[0]))
    for _ in range(ticks):
        driver.on_joint_cmd(np.asarray(target, dtype=np.float32))
        clock[0] += DT_NS
        driver.tick()
    return driver, clock


def test_gravity_torque_matches_the_gradient_of_potential_energy():
    """HWP-5: the feedforward is the gradient of the arm's potential energy,
    checked by finite differences on a pose with every joint off zero."""
    from aisle.hardware import g1_gravity

    prefixes, _, masses, coms = g1_gravity._model()

    def energy(q):
        frames = [chain.forward(q[: i + 1]) for i, chain in enumerate(prefixes)]
        heights = [(p + r @ coms[i])[2] for i, (p, r) in enumerate(frames)]
        return g1_gravity.GRAVITY_M_S2 * float(masses @ np.array(heights))

    q = np.array([-0.9, -0.3, 0.4, 0.7, -0.5, 0.6, 0.3])
    step = 1e-5 * np.eye(7)
    numeric = [(energy(q + d) - energy(q - d)) / 2e-5 for d in step]
    assert right_arm_gravity(q) == pytest.approx(numeric, abs=1e-6)


def test_the_arm_holds_home_under_its_own_weight():
    """HWP-5: held at home for 5 s the arm stays within 0.01 rad. With PD
    torque capped at 3 Nm and no feedforward it fell: home needs 6.9 Nm."""
    arm = SaggingArm(HOME)
    _run(arm, HOME, 500)
    assert np.abs(arm.q - HOME).max() < 0.01


def test_the_arm_reaches_a_target_with_a_wrong_mass_model():
    """HWP-5: masses are the URDF's. 20 percent more load than modelled
    leaves the static error the PD loop allows and no more."""
    arm = SaggingArm(np.zeros(7), load=1.2)
    _run(arm, HOME, 800)
    expected = 0.2 * np.abs(right_arm_gravity(HOME)).max() / ARM_KP
    assert np.abs(arm.q - HOME).max() == pytest.approx(expected, rel=0.2)


def test_a_blocked_arm_pushes_with_a_bounded_torque():
    """HWP-5: the reference may lead the arm by MAX_LEAD_RAD only, so an arm
    held by a contact pushes with at most that much PD torque and never past
    the joint's effort limit, however long the command stands. (Further than
    FOLLOW_LIMIT_RAD the driver lets go instead.)"""
    arm = SaggingArm(HOME)
    driver, clock = _run(arm, HOME, 100)
    arm.blocked = True
    _run(arm, HOME + (MAX_LEAD_RAD + FOLLOW_LIMIT_RAD) / 2, 500, clock, driver)
    assert driver.armed
    pushing = arm.torque() - right_arm_gravity(arm.q)
    assert np.abs(pushing).max() <= ARM_KP * MAX_LEAD_RAD + 1e-3
    assert np.all(np.abs(arm.torque()) <= ARM_EFFORT_NM)


def test_the_reference_moves_one_step_per_tick():
    """HWP-5: the per-tick clamp now bounds the reference sent to the bus."""
    arm = SaggingArm(HOME)
    _run(arm, HOME - 1.0, 200)
    sent = np.array([q for q, _, _ in arm.log])
    assert np.abs(np.diff(sent, axis=0)).max() <= MAX_STEP_RAD + 1e-6


def test_the_release_holds_a_fixed_pose():
    """G1H-3: while the weight ramps down the reference stays where it was.
    Sending the measured pose instead removes the PD torque at once, so the
    arm would drop during a release that is meant to be gradual."""
    clock = [0]
    arm = SaggingArm(HOME, load=1.2)
    driver, _ = _run(arm, HOME, 200, clock)
    held = arm.log[-1][0]
    driver.on_reset()
    start = len(arm.log)
    while driver.weight > 0.0:
        clock[0] += DT_NS
        driver.tick()
    released = [q for q, weight, _ in arm.log[start:] if weight > 0.0]
    assert len(released) >= 49
    assert all(np.allclose(q, held) for q in released)


def test_a_new_takeover_starts_from_the_measured_pose():
    """G1H-3: after a full release the arm may have been moved by hand; the
    next takeover starts where it is, not at the old reference."""
    clock = [0]
    arm = SaggingArm(HOME)
    driver, _ = _run(arm, HOME, 100, clock)
    driver.on_reset()
    while driver.weight > 0.0:
        clock[0] += DT_NS
        driver.tick()
    clock[0] += DT_NS
    driver.tick()
    arm.q = HOME.astype(float) + 0.4
    driver.on_joint_cmd(HOME)
    clock[0] += DT_NS
    driver.tick()
    assert np.abs(arm.log[-1][0] - arm.q).max() <= MAX_STEP_RAD + 1e-6


def test_the_driver_never_asks_for_more_speed_than_the_guard_allows():
    """BG-2: the guard's rate limit starts from the home pose it assumes, so
    an arm that starts elsewhere has only this one."""
    limits = load_limits("g1_right")
    assert MAX_STEP_RAD / (DT_NS / 1e9) <= min(limits.qdot_max[: limits.n_arm_dof]) + 1e-9


def test_the_driver_lets_go_when_the_command_runs_away_from_the_arm():
    """G1H-3, HWP-6 (#722): the driver follows the newest target, not the path
    to it. An arm that is left behind would cut the corner, so it is let go,
    gradually, with the reason, and only the operator brings it back."""
    arm = SaggingArm(HOME)
    driver, clock = _run(arm, HOME, 100)
    arm.blocked = True
    _run(arm, HOME + FOLLOW_LIMIT_RAD + 0.05, FOLLOW_TICKS, clock, driver)
    assert driver.armed and driver.weight == 1.0
    _run(arm, HOME + FOLLOW_LIMIT_RAD + 0.05, 1, clock, driver)
    assert driver.reason.startswith("not_following") and 0.9 < driver.weight < 1.0
    arm.blocked = False
    _run(arm, HOME, 100, clock, driver)
    assert driver.weight == 0.0
    driver.on_reset()
    _run(arm, HOME, 100, clock, driver)
    assert driver.weight == 0.0
    assert operator_arm(driver)
    _run(arm, HOME, 100, clock, driver)
    assert driver.reason is None and driver.weight == 1.0


def test_a_short_jump_of_the_command_is_not_a_runaway():
    """G1H-3 (#722): the count starts again when the arm is close again."""
    arm = SaggingArm(HOME)
    driver, clock = _run(arm, HOME, 100)
    arm.blocked = True
    for _ in range(5):
        _run(arm, HOME + FOLLOW_LIMIT_RAD + 0.05, FOLLOW_TICKS, clock, driver)
        _run(arm, HOME, 1, clock, driver)
    assert driver.armed


def test_an_arm_that_starts_far_away_is_still_brought_in():
    """G1H-3 (#722): what counts is the distance growing, not a distance the
    takeover began with; the driver closes that at its own speed."""
    arm = SaggingArm(HOME + 3 * FOLLOW_LIMIT_RAD)
    driver, _ = _run(arm, HOME, 800)
    assert driver.armed and np.abs(arm.q - HOME).max() < 0.05


def test_the_runaway_check_works_during_the_takeover():
    """G1H-3 (#722): the fault itself. The command leaves at full speed while
    the weight is still rising and the arm has not moved yet."""
    arm = SaggingArm(HOME)
    arm.blocked = True
    clock = [0]
    driver = None
    for tick in range(50):
        driver, _ = _run(arm, HOME + 0.02 * tick, 1, clock, driver)
    assert driver.reason.startswith("not_following")
