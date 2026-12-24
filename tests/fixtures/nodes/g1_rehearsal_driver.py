"""The real g1-driver process on the simulated arm of `sysid_rehearsal`,
which moves in wall-clock time."""

import os
import time

import numpy as np

from aisle.hardware.sysid_rehearsal import SimulatedArm, random_truth
from aisle.nodes import g1_driver, gated_g1
from aisle.nodes.budget_guard import load_limits

HOME = np.array(load_limits("g1_right").fallback_qpos[:7])
START = HOME + float(os.environ["REHEARSAL_START_OFFSET"])
BLOCKED = os.environ["REHEARSAL_BLOCKED"] == "1"


class BlockedArm(SimulatedArm):
    """No joint can move, whatever torque it is given."""

    def _step(self, *_args) -> None:
        pass


def make_buses(*_args):
    arm = (BlockedArm if BLOCKED else SimulatedArm)(random_truth(1), START, 1, time.monotonic_ns)
    return arm, g1_driver.LoopbackGripperBus()


g1_driver.make_buses = make_buses
(gated_g1 if os.environ["REHEARSAL_GATED"] == "1" else g1_driver).main()
