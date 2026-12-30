"""g1-driver node (G1-D, ADR-g1-driver).

The Unitree G1 hardware bridge behind the SAME topic surface as
so101-driver (SPEC 010 sim->real node swap): `joint_state`/`gripper_state`
out at the TC-4 cadence, `joint_cmd`/`gripper_cmd`/`reset` in, TC-2 stamps
on a hardware monotonic clock (HWP-7). The wire order is the frozen
`g1_right` profile (TC-5): 7 right-arm joints + 2 Dex1-1 finger positions.

Three SO-101 gaps are closed here by design (outer-loop entry #2):
- a lease watchdog: no joint_cmd within AISLE_G1_LEASE_S stops following and
  ramps the arm_sdk weight to 0, and a LATER command never silently
  re-takes the arm — only the operator arms the driver (HLT-6). A robot
  state older than AISLE_G1_STATE_TIMEOUT_S does the same;
- `gripper_cmd`/`gripper_state` are normalized 0..1 with the CONTRACT
  semantics (env/CONTRACT.md:19,41: 0.0 = open … 1.0 = closed), never
  radians in a joint
  slot, and `gripper_state` reports the SAME normalized scalar back;
- `mode_machine` must be 15 (asset `g1_29dof_mode_15_with_dex1_1`); any
  other value refuses torque and says why in `bridge_info`/telemetry.

A `halt` (SPEC 560, ADR-77) stops the arm where it is and HOLDS it, gripper
unchanged, deaf to commands and to `reset` until an `operator_reset` (HLT-4);
`halt_done` says whether it did. The driver starts disarmed and disarms whenever
it lets the arm go. It takes the arm only after an `operator_arm` (HLT-6), and only
while `operator_present` keeps coming: silence halts it (HLT-5).

Upstream facts cited as file:line@commit:
- unitre_sdk2_python @ 814556d15970dd2ecf1c9984e845ca02ab07e206
  (`unitre_sdk2py`, install_requires `cyclonedds==0.10.2`, setup.py): the
  arm-SDK surface is `rt/arm_sdk` (`LowCmd_`) / `rt/lowstate` (`LowState_`)
  — example/g1/high_level/g1_arm7_sdk_dds_example.py:107,111; right-arm
  motor indices 22-28 and weight slot 29 — G1JointIndex :55-64; gradual
  weight takeover/release — :135,:168; kp 60 / kd 1.5, control_dt 0.02 —
  :74-75,:69; CRC on every LowCmd — :173.
- dex1_1_service @ ced3216290bb22dae356213993786beeaa7143ab: the Dex1-1
  gripper is an RS485 device behind a C++ serial<->DDS bridge (main.cpp
  MotorUnit) speaking `rt/dex1/<side>/{cmd,state}` with
  `unitree_go::msg::dds_::MotorCmds_/MotorStates_` (test/test_gripper.cpp:37,
  main.cpp:125); finger travel is prismatic -0.02..0.0245 m
  (urdf/dex1_1.urdf:54,:139). No official Python service interface is
  confirmed, so the real GripperBus raises HardwarePending instead of
  guessing a protocol.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from collections import deque

import numpy as np

from aisle.embodiment import G1_RIGHT_ARM_JOINTS, G1_RIGHT_JOINTS
from aisle.hardware.arming import ABSENT, START, Arming
from aisle.hardware.g1_gravity import right_arm_gravity
from aisle.hardware.g1_loopback import LoopbackArmBus, LoopbackGripperBus
from aisle.hardware.halt import Halt, halt_id_of, halt_text
from aisle.hardware.sysid import LogFile, RecordingArmBus
from aisle.nodes.so101_driver import clamp_step

DT_NS = 10_000_000  # node tick cadence (100 Hz, manifest parity with so101)
#: per-tick clamp on the reference: the guard's 2 rad/s for this arm at 100 Hz.
#: The guard limits speed from the home pose it assumes; an arm that starts
#: elsewhere is brought to the guard's reference at this speed, not faster.
MAX_STEP_RAD = 0.02
ARM_KP, ARM_KD = 60.0, 1.5  # g1_arm7_sdk_dds_example.py:74-75@814556d1
#: how far the reference may lead the measured arm. Bounds the PD torque at
#: ARM_KP * MAX_LEAD_RAD = 9 Nm, which is what a blocked arm pushes with.
MAX_LEAD_RAD = 0.15
#: the arm is let go when the command gets this much further from it than it has
#: been since the takeover, for more than FOLLOW_TICKS ticks in a row (#722)
FOLLOW_LIMIT_RAD = 0.3
FOLLOW_TICKS = 5
#: gripper travel per tick above which it counts as moving when a halt comes
GRIP_MOVING = 0.002
#: commands written to the gripper in this many ticks may not show in it yet
GRIP_MEMORY = 10
#: joint effort limits of the vendored URDF, wire order
ARM_EFFORT_NM = np.array([25.0, 25.0, 25.0, 25.0, 25.0, 13.4, 13.4])
N_ARM = len(G1_RIGHT_ARM_JOINTS)
JOINT_NAMES = G1_RIGHT_JOINTS  # re-export, never redefined (outer-loop addendum)
MODE_MACHINE_REQUIRED = 15  # g1_29dof_mode_15_with_dex1_1
AWAITING = "awaiting_state: no rt/lowstate yet; not following, not refused"
#: Dex1-1 prismatic finger travel, urdf/dex1_1.urdf:54@ced3216 (-0.02..0.0245 m)
FINGER_LOWER_M = -0.02
FINGER_UPPER_M = 0.0245
#: CONTRACT semantics (env/CONTRACT.md:19,41): 0.0 = open … 1.0 = closed.
#: Geometry derivation — unitree_ros@5994d4f
#: robots/g1_description/g1_29dof_mode_15_with_dex1_1.urdf:1113-1119:
#: right_dex1_finger_joint_1 axis (0,-1,0) and :1142-1147 joint_2 axis
#: (0,1,0) over travel -0.02..0.0245 m: +q moves finger1 -y and finger2
#: +y — the fingers DIVERGE, so the UPPER limit +0.0245 m is OPEN and the
#: lower -0.02 m is CLOSED. Same travel in dex1_1_service@ced3216
#: urdf/dex1_1.urdf:54,139 (no axes there; the unitree_ros URDF is the
#: geometry authority).
FINGER_TRAVEL_M = FINGER_UPPER_M - FINGER_LOWER_M
SDK2_PIN = "814556d15970dd2ecf1c9984e845ca02ab07e206"  # unitree_sdk2_python


#: what to do with the ten other joints under the arm_sdk weight (issue #706).
#: Slots are G1JointIndex@814556d1: waist 12-14, left arm 15-21.
BODY_HOLDS = {
    "left_arm": tuple(range(15, 22)),
    "left_arm_and_waist": tuple(range(12, 22)),
}
#: The owner's choice of a BODY_HOLDS key. None: a real arm is refused.
#: "left_arm_and_waist" also needs G1H-4 amended (CON-14).
BODY_HOLD: str | None = None


class HardwarePending(RuntimeError):
    """The real device path exists upstream but is not implementable yet."""


def fingers_from_grip(grip: float) -> np.ndarray:
    """Both Dex1-1 finger positions (meters) for a normalized 0..1 command
    (CONTRACT: 0.0 = open … 1.0 = closed); symmetric — one DOF, two fingers.
    Grip 1.0 (closed) maps to the lower limit, 0.0 (open) to the upper."""
    finger = FINGER_UPPER_M - float(np.clip(grip, 0.0, 1.0)) * FINGER_TRAVEL_M
    return np.array([finger, finger], dtype=np.float32)


def grip_from_fingers(fingers: np.ndarray) -> float:
    """The normalized 0..1 closing (CONTRACT semantics) implied by finger
    positions (meters);
    the inverse of fingers_from_grip, clamped to the physical travel."""
    fingers = np.asarray(fingers, dtype=np.float32).reshape(-1)
    mean = float(np.clip(fingers, FINGER_LOWER_M, FINGER_UPPER_M).mean())
    return (FINGER_UPPER_M - mean) / FINGER_TRAVEL_M


def as_floats(value) -> np.ndarray:
    """Flat float32 values; empty when they are not numbers, which every
    shape check then refuses."""
    try:
        return np.asarray(value, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return np.empty(0, dtype=np.float32)


class Sdk2ArmBus:
    """The real arm bus: unitree_sdk2py behind write_arm/read_state.

    Message construction follows example/g1/high_level/
    g1_arm7_sdk_dds_example.py@814556d1, for the right arm only: publisher
    `rt/arm_sdk` with LowCmd_ (:107), right-arm motor_cmd slots 22-28 with
    kp=60, kd=1.5 (:74-75, indices :55-64), the 0..1 takeover
    weight in motor_cmd[29].q (:135,:168), and CRC over the whole LowCmd
    before every write (:173). The example sends tau=0; this driver sends the
    gravity torque there. The message comes from the SDK's own factory
    (idl/default.py:218): LowCmd_ has no field defaults. State comes from the
    `rt/lowstate` LowState_ subscription (:111-112), including mode_machine,
    with its age: the time since a message last moved the robot's `tick`."""

    source = "hardware"

    def __init__(self, network_interface: str, body_hold: str, now_ns=time.monotonic_ns) -> None:
        from unitree_sdk2py.core.channel import (
            ChannelFactoryInitialize,
            ChannelPublisher,
            ChannelSubscriber,
        )
        from unitree_sdk2py.idl.default import unitree_hg_msg_dds__LowCmd_
        from unitree_sdk2py.idl.unitree_hg.msg.dds_ import LowCmd_, LowState_
        from unitree_sdk2py.utils.crc import CRC

        ChannelFactoryInitialize(0, network_interface)
        self._held_slots = BODY_HOLDS[body_hold]
        self._held_pose: dict[int, float] = {}
        self._new_low_cmd = unitree_hg_msg_dds__LowCmd_
        self._now_ns = now_ns
        self._crc = CRC()
        #: (message, host time its robot tick was first seen), replaced as one
        #: value because the SDK calls the handler from its own thread
        self._received: tuple | None = None
        self.last_weight = 0.0
        self.connected = False
        self._pub = ChannelPublisher("rt/arm_sdk", LowCmd_)  # :107
        self._pub.Init()
        self._sub = ChannelSubscriber("rt/lowstate", LowState_)  # :111
        self._sub.Init(self._on_low_state, 10)
        self.connected = True

    def _on_low_state(self, msg) -> None:
        last = self._received
        fresh = last is None or msg.tick != last[0].tick
        self._received = (msg, self._now_ns() if fresh else last[1])

    def write_arm(self, q_cmd: np.ndarray, weight: float, tau_ff: np.ndarray) -> None:
        cmd = self._new_low_cmd()
        for i in range(N_ARM):  # right-arm slots 22-28 (:55-64)
            slot = cmd.motor_cmd[G1_MOTOR_OFFSET + i]
            slot.tau = float(tau_ff[i])
            slot.q = float(q_cmd[i])
            slot.dq = 0.0
            slot.kp = ARM_KP
            slot.kd = ARM_KD
        for index, q in self._hold_body(weight).items():
            slot = cmd.motor_cmd[index]
            slot.q = q
            slot.kp = ARM_KP
            slot.kd = ARM_KD
        cmd.motor_cmd[G1_WEIGHT_SLOT].q = float(np.clip(weight, 0.0, 1.0))  # :135
        cmd.crc = self._crc.Crc(cmd)  # :173
        self._pub.Write(cmd)
        self.last_weight = float(weight)

    def _hold_body(self, weight: float) -> dict[int, float]:
        """The pose the held joints had when this takeover began. It stays
        fixed until the weight is back at 0; following the measured pose
        would let them drift. No torque term: the hanging left arm may sag by
        its gravity torque over ARM_KP, about 0.05 rad."""
        if weight <= 0.0:
            self._held_pose = {}
        elif not self._held_pose and self._received is not None:
            motors = self._received[0].motor_state
            self._held_pose = {i: float(motors[i].q) for i in self._held_slots}
        return self._held_pose

    def read_state(self) -> dict:
        if self._received is None:
            return {"q": None, "mode_machine": None}
        msg, fresh_ns = self._received
        motors = [msg.motor_state[G1_MOTOR_OFFSET + i] for i in range(N_ARM)]
        # current is not in MotorState_: left out, never derived from tau_est
        return {
            "q": np.array([float(m.q) for m in motors], dtype=np.float32),
            "mode_machine": int(msg.mode_machine),
            "age_ns": max(self._now_ns() - fresh_ns, 0),
            "t_ns": fresh_ns,
            "tau_est_nm": [float(m.tau_est) for m in motors],
            "temperature_c": float(max(t for m in motors for t in m.temperature)),
        }

    def disconnect(self) -> None:
        self.connected = False


#: right-arm motor indices inside LowCmd_.motor_cmd (22-28) and the
#: 0..1 arm_sdk weight slot (29) — G1JointIndex@814556d1 :55-64
G1_MOTOR_OFFSET = 22
G1_WEIGHT_SLOT = 29


class Dex1GripperBus:  # pragma: no cover — hardware pending, never guessed
    """The real Dex1-1 path is NOT implementable yet (HardwarePending).

    unitreerobotics/dex1_1_service@ced3216 is a C++ serial<->DDS bridge:
    RS485 motor over USB (main.cpp MotorUnit), topics
    `rt/dex1/right/cmd` / `rt/dex1/right/state` carrying
    unitree_go MotorCmds_/MotorStates_ (test_gripper.cpp:37, main.cpp:125),
    finger travel -0.02..0.0245 m (urdf/dex1_1.urdf:54). No official
    Python service/topic interface is confirmed, so constructing this bus
    raises instead of inventing a protocol. Missing for implementation:
    either (a) unitree_sdk2py MotorCmds_ bindings + the dex1_1_service
    daemon running, pinned to a commit, or (b) an official Python gripper
    service — whichever lands first."""

    def __init__(self, port: str) -> None:
        raise HardwarePending(
            "Dex1GripperBus: no confirmed Python interface for the Dex1-1 gripper "
            "(unitreerobotics/dex1_1_service@ced3216 is a C++ serial<->DDS bridge; "
            "topics rt/dex1/right/{cmd,state}; finger travel -0.02..0.0245 m). "
            f"Serial port {port!r} recorded; refusing to guess the protocol."
        )


def make_buses(
    network_interface: str, gripper_port: str, *, now_ns=time.monotonic_ns
) -> tuple[LoopbackArmBus | Sdk2ArmBus, LoopbackGripperBus | Dex1GripperBus]:
    """The injection point (HWP-8): `loopback` selects the pure doubles —
    importing unitree_sdk2py ONLY on the real path, so CI never needs it."""
    if not network_interface:
        raise ValueError("AISLE_G1_NETWORK_INTERFACE must be set (interface name or 'loopback')")
    if network_interface == "loopback":
        arm: LoopbackArmBus | Sdk2ArmBus = LoopbackArmBus(now_ns=now_ns)
    elif BODY_HOLD is None:
        raise HardwarePending(
            "Sdk2ArmBus: the arm_sdk weight is shared by both arms and the waist "
            "(g1_arm7_sdk_dds_example.py@814556d1 commands 17 joints). Which of the other ten "
            "this driver holds is an open owner decision (issue #706, BODY_HOLD). "
            f"Interface {network_interface!r} recorded; refusing to take the arm."
        )
    else:
        arm = Sdk2ArmBus(network_interface, BODY_HOLD, now_ns=now_ns)
    if gripper_port == "loopback":
        gripper: LoopbackGripperBus | Dex1GripperBus = LoopbackGripperBus(now_ns=now_ns)
    else:
        gripper = Dex1GripperBus(gripper_port)  # raises HardwarePending (documented)
    return arm, gripper


class G1Driver:
    """The contract brain, bus-agnostic and clock-injected (HWP-8/CON-5):
    lease watchdog, gradual arm_sdk weight takeover/release, mode_machine
    gate, normalized gripper round-trip, and the arming by the operator."""

    def __init__(
        self,
        arm: LoopbackArmBus | Sdk2ArmBus,
        gripper: LoopbackGripperBus | Dex1GripperBus,
        *,
        lease_s: float = 0.2,
        takeover_s: float = 0.5,
        state_timeout_s: float = 0.1,
        halt_timeout_s: float = 2.0,
        now_ns=time.monotonic_ns,
    ) -> None:
        if takeover_s * 1e9 < DT_NS:
            raise ValueError(
                f"takeover_s={takeover_s} is shorter than one tick: the weight would step (G1H-3)"
            )
        self.arm = arm
        self.gripper = gripper
        self.lease_ns = int(float(lease_s) * 1e9)
        self.takeover_ns = int(float(takeover_s) * 1e9)
        self.state_timeout_ns = int(float(state_timeout_s) * 1e9)
        #: how long to look for rest before answering `not_stopped`. Not the
        #: station's stop bound (HWP-21), which only a measurement can give.
        self.halt_timeout_ns = int(float(halt_timeout_s) * 1e9)
        self._now_ns = now_ns
        self._halt: Halt | None = None
        self._grip_seen: deque[float] = deque(maxlen=2)
        self._grip_sent: deque[float] = deque(maxlen=GRIP_MEMORY)
        self.arming = Arming(now_ns)
        self.stopping = False
        self.weight = 0.0
        self.target: np.ndarray | None = None
        self.ref: np.ndarray | None = None  # what the bus was last told to hold
        self.engaged = False  # has this process ever taken the arm?
        self._closest = np.inf  # smallest command-to-arm distance since the takeover
        self._runaway_ticks = 0
        self.grip_target: float | None = None
        self.last_cmd_ns: int | None = None
        self.last_tick_ns: int | None = None
        self.reason: str | None = START
        #: the last minute at 100 Hz; the reason also leaves in bridge_info
        self.telemetry: deque[dict] = deque(maxlen=6000)
        self.rejected = 0
        self._tick_count = 0
        self._sent_state: tuple | None = None
        self._let_go = False  # by the operator's reset, until armed again
        self._unclaimed = False  # armed during a release, and no command since

    # -- inputs -----------------------------------------------------------
    def on_joint_cmd(self, wire: np.ndarray, _stamp_ns=None) -> None:
        """joint_cmd takes the FIRST 7 wire slots (arm only; fingers ride
        gripper_cmd). A short or non-finite command is refused and does not
        renew the lease; nor does one that arrives after the lease ran out."""
        q = as_floats(wire)[:N_ARM]
        self._check_operator()
        self._check_lease()
        if self.deaf or q.shape != (N_ARM,) or not np.all(np.isfinite(q)):
            self.rejected += 1
            return
        self._unclaimed = False
        self.target = q.copy()
        self.last_cmd_ns = self._now_ns()

    def on_gripper_cmd(self, grip, _stamp_ns=None) -> None:
        """Never renews the lease: the lease is about the arm's producer."""
        values = as_floats(grip)
        self._check_operator()
        if self.deaf or values.shape != (1,) or not np.isfinite(values[0]):
            self.rejected += 1
            return
        self.grip_target = float(np.clip(values[0], 0.0, 1.0))  # normalized, never radians

    @property
    def halted(self) -> bool:
        return self._halt is not None

    @property
    def armed(self) -> bool:
        return self.arming.armed

    @property
    def deaf(self) -> bool:
        """HLT-1, HLT-6: no command counts."""
        return self.halted or not self.armed

    def _disarm(self, reason: str) -> None:
        """HLT-6. Another reason is another release: the operator has not seen it."""
        if self.armed or reason != self.reason:
            self.arming.disarm()
        self.reason = reason

    def on_operator_present(self, raw) -> None:
        """HLT-5. A gap is noticed before it is closed, and a console that joins
        is told the state."""
        self._check_operator()
        if self.arming.on_present(raw):
            self._sent_state = None

    def _check_operator(self) -> None:
        """HLT-5: nobody could stop the arm any more. It is held if the driver
        has it; a driver that only waits for a command is disarmed."""
        if self.arming.present or self.deaf or self.stopping:
            return
        if self.weight <= 0.0 or self._unclaimed:
            self._disarm(f"{ABSENT}; operator_arm required")
            return
        now = self._now_ns()
        request = {"halt_id": f"operator-absent-{now}", "reason": ABSENT}
        self.on_halt(json.dumps({**request, "goal_id": None, "stamp_ns": now}))
        if self.armed:
            self.reason = f"halted: {ABSENT}; holding the arm; operator reset required"

    def on_halt(self, raw) -> None:
        """HLT-1: stop here and hold until an operator reset, whatever `raw` says. The
        reference stays where it is, so the arm comes to rest within the lead
        and speed limits it already had, and needs no command to stay there:
        the lease is about the producer, and a halt is for when that failed.
        An arm this driver does not have is not taken; that is no hold."""
        now = self._now_ns()
        if self._halt is None:
            self._check_lease()
            self._halt = Halt(self.halt_timeout_ns)
            if self._let_go and self.weight > 0.0:
                self.arming.arm()  # the operator's own release is not over: hold again
            if self.armed and (self.ref is None or self.weight <= 0.0 or self._unclaimed):
                self._disarm("halted: the driver did not have the arm; operator reset required")
            elif self.armed:
                self.reason = "halted: holding the arm; operator reset required"
                if self.target is None:
                    # a reset was letting it go: hold where it is by now
                    self.ref = None
            self._halt_gripper()
        self._halt.ask(halt_id_of(raw), now)

    def _halt_gripper(self) -> None:
        """HLT-1: a gripper that is moving stops where it is. One that stands
        keeps what it was last sent, and with it its grip. Never a command that
        was not sent yet; and of the last few the most closed, because an opening
        that the fingers do not show yet would drop the load after the halt."""
        seen = self._grip_seen
        if len(seen) == 2 and abs(seen[1] - seen[0]) > GRIP_MOVING:
            self.grip_target = seen[1]
        else:
            self.grip_target = max(self._grip_sent, default=None)

    def _write_grip(self, grip: float) -> None:
        self.gripper.write(grip)
        self._grip_sent.append(grip)

    def _halt_answers(self, state: dict, state_ok: bool, joint_state) -> list[dict]:
        if self._halt is None:
            return []
        holding = self.armed and not self.stopping
        if holding and state["q"] is not None:
            self._halt.observe(state.get("t_ns", self.last_tick_ns), state["q"])
        final = None if joint_state is None else [float(v) for v in joint_state]
        reason = "shutdown: the driver lets go of the arm" if self.stopping else self.reason
        return self._halt.answers(
            self.last_tick_ns,
            holding=holding,
            full=self.weight >= 1.0,
            reason=reason,
            final=final,
            meant=self.stopping,
        )

    def _check_lease(self) -> None:
        """Latch an expired lease. Checked on every tick and before a command
        may renew it, so a stalled loop cannot let a late command through. A
        halt that found the lease running needs none to hold the arm."""
        if self.halted:
            return
        expired = self.last_cmd_ns is not None and self._now_ns() - self.last_cmd_ns > self.lease_ns
        if self.armed and expired:
            self._disarm(
                f"lease_expired: no joint_cmd within {self.lease_ns / 1e9:.3f}s "
                "(AISLE_G1_LEASE_S); weight ramped to 0, operator_arm required to re-arm"
            )

    def _check_following(self, q7: np.ndarray) -> None:
        """Latch a command that runs away from the arm. The driver follows the
        newest target and not the path to it, so an arm left behind would take
        another way than the planned one (#722). The guard cannot see this: the
        command is legal, it is the arm that is somewhere else. A distance the
        takeover began with is not a runaway; the driver closes it."""
        if not self.armed or self.target is None or self.halted:
            return
        distance = float(np.abs(self.target - q7).max())
        self._closest = min(self._closest, distance)
        away = distance > self._closest + FOLLOW_LIMIT_RAD
        self._runaway_ticks = self._runaway_ticks + 1 if away else 0
        if self._runaway_ticks > FOLLOW_TICKS:
            self._disarm(
                f"not_following: the command is {distance:.2f} rad from the arm; "
                "weight ramped to 0, operator_arm required to re-arm"
            )

    def on_reset(self, request_id: str = "") -> tuple[dict, dict]:
        """TC-6: hardware has no teleport — always refuse. While armed the arm
        is let go until the next command, as between two episodes.

        G1H-3: the weight on the bus is kept, not zeroed. The command target
        is dropped instead, so the arm releases over the takeover window while
        holding its pose, and only a command sent after the reset takes it
        back, ramping from whatever weight the release had reached.

        HLT-4, HLT-6: it ends no halt and arms nothing; only the operator does."""
        reason = "hardware has no teleport (G1): behavioral reset only"
        self._check_operator()
        self._check_lease()
        if self.halted:
            reason = "halted: only an operator_reset ends a halt (HLT-4)"
        elif not self.armed:
            reason = f"only an operator_arm arms the driver (HLT-6): {self.reason}"
        else:
            self._rearm()
        payload = {"refused": True, "reason": reason}
        return payload, {"request_id": request_id, **payload}

    def on_operator_reset(self, raw) -> bool:
        """HLT-4: whether it ended the halt, and with it the hold. The arm is let
        go as after a reset, but no command takes it back before an
        `operator_arm`: whatever the halt was for may still be sending."""
        if self._halt is None or not self._halt.ends_with(raw):
            return False
        self._halt = None
        self._rearm()
        self._let_go = True
        self._disarm("disarmed: operator reset, the arm is let go; operator_arm required")
        return True

    def on_operator_arm(self, raw) -> bool:
        """HLT-6: whether it armed the driver. The next command may take the arm."""
        if self.halted or self.stopping or not self.arming.allows(raw):
            return False
        state = self.arm.read_state()
        fresh = state.get("age_ns", 0) <= self.state_timeout_ns
        if state["mode_machine"] != MODE_MACHINE_REQUIRED or not fresh:
            return False
        # HLT-6: arming alone does not turn a release into a hold, and a halt that
        # comes before a command must not either
        unclaimed = self.weight > 0.0 and not self._let_go
        self._rearm()
        self._unclaimed = unclaimed
        return True

    def _rearm(self) -> None:
        self.arming.arm()
        self._let_go = False
        self.target = None
        self.grip_target = None
        self.last_cmd_ns = None
        self.reason = None
        self._closest, self._runaway_ticks = np.inf, 0

    # -- one control tick --------------------------------------------------
    def tick(self) -> dict:
        now = self._now_ns()
        dt = DT_NS if self.last_tick_ns is None else max(now - self.last_tick_ns, 0)
        self.last_tick_ns = now
        self._tick_count += 1
        self._check_operator()
        state = self.arm.read_state()
        mode = state["mode_machine"]
        # Startup (G1-D-r1 def. 3): before the first rt/lowstate the SDK2
        # bus reports mode_machine None — await it WITHOUT latching a
        # mode_mismatch (that refusal is reserved for an integer that is
        # present and wrong, and once latched only the operator recovers).
        mode_ok = mode is not None and mode == MODE_MACHINE_REQUIRED
        state_ok = state.get("age_ns", 0) <= self.state_timeout_ns
        if mode is not None and not mode_ok:
            self._disarm(
                f"mode_mismatch: mode_machine={state['mode_machine']} "
                f"but {MODE_MACHINE_REQUIRED} (g1_29dof_mode_15_with_dex1_1) is required; "
                "refusing torque"
            )
        elif self.armed and not state_ok:
            self._disarm(
                f"state_stale: no new robot state within {self.state_timeout_ns / 1e9:.3f}s "
                "(AISLE_G1_STATE_TIMEOUT_S); weight ramped to 0, operator_arm required to re-arm"
            )
        else:
            self._check_lease()
            if mode_ok:
                self._check_following(state["q"])
        if mode is None and self.reason == START:
            self.reason = AWAITING  # not latched: the first valid state clears it
        elif mode is not None and self.reason == AWAITING:
            self.reason = START
        wanted = self.halted or self.target is not None
        following = self.armed and mode_ok and state_ok and wanted and not self.stopping
        # G1H-3: one tick moves the weight by at most one nominal beat. Time
        # the loop spent stalled was never transmitted as a ramp, so it does
        # not count toward one: a late tick resumes the ramp where it stopped.
        step = min(dt, DT_NS) / self.takeover_ns if self.takeover_ns > 0 else 1.0
        self.weight = float(np.clip(self.weight + (step if following else -step), 0.0, 1.0))
        q7 = state["q"]
        if following:
            start = q7 if self.ref is None else self.ref
            # halted: no way back to a target, so a pushed arm stays pushed
            stepped = start if self.halted else clamp_step(start, self.target, MAX_STEP_RAD)
            self.ref = np.clip(stepped, q7 - MAX_LEAD_RAD, q7 + MAX_LEAD_RAD)
            self._write_arm(self.ref, q7)
            self.engaged = True
            if self.grip_target is not None:  # none since the reset: leave it
                self._write_grip(self.grip_target)
        elif q7 is not None and self.engaged:  # before that the bus is not ours
            # G1-D-r1 def. 1: the release is GRADUAL — write the ramped
            # weight (not 0) while the reference stays where it was, so the
            # motion controller resumes torque smoothly. At weight 0 the bus
            # is hands-off and the next takeover starts from the measured pose.
            hold = q7 if self.weight == 0.0 or self.ref is None else self.ref
            self._write_arm(hold, q7)
            self.ref = hold if self.weight > 0.0 else None
            # G1-D-r1 def. 4: frozen, not chasing the stale target.
            keep = self.halted and self.grip_target is not None  # HLT-1: keep the load
            self._write_grip(self.grip_target if keep else self.gripper.read())
        grip_q = self.gripper.read()
        self._grip_seen.append(grip_q)
        # HWP-6: a pose never received, or too old to act on, is not published
        joint_state = (
            np.concatenate([q7, fingers_from_grip(grip_q)]) if q7 is not None and state_ok else None
        )
        self.telemetry.append(
            {"tick": self._tick_count, "weight": self.weight, "reason": self.reason}
        )
        out = {
            "joint_state": joint_state,
            "gripper_state": grip_q,
            "weight": self.weight,
            "reason": self.reason,
            "sim_time_ns": int(now),  # hardware monotonic, HWP-7 wording in bridge_info
            "halt_done": self._halt_answers(state, state_ok, joint_state),
        }
        said = (self.reason, self.halted, self.arming.disarm_id)
        if said != self._sent_state:  # first tick, every change, and a console that joins
            out["bridge_info"] = {
                "backend": "g1-hardware",
                "clock": "hardware_monotonic",  # HWP-7: never described as sim time
                "perception": "hardware",
                "n_envs": 1,
                "mode_machine_required": MODE_MACHINE_REQUIRED,
                "sdk2_pin": SDK2_PIN,
                "reason": self.reason,
                "halted": self.halted,
                "armed": self.armed,
                "disarm_id": self.arming.disarm_id,
            }
            self._sent_state = said
        return out

    def _write_arm(self, reference: np.ndarray, q7: np.ndarray) -> None:
        """The reference with the torque that carries the arm's weight, kept
        low enough that PD torque and feedforward together respect the
        joint's effort limit."""
        room = ARM_EFFORT_NM - ARM_KP * MAX_LEAD_RAD
        tau_ff = np.clip(right_arm_gravity(q7), -room, room)
        self.arm.write_arm(reference, self.weight, tau_ff)

    def shutdown(self, sleep=time.sleep) -> list[dict]:
        """G1H-3: ramp the weight to 0 before the node stops publishing. A
        killed process cannot do this, and a driver restarted after a kill
        does not know the weight it left behind; both are drills for the
        station (HWP-10). Returns the answers to a halt this release ends."""
        self.stopping = True
        answers = self.tick()["halt_done"] if self.halted else []
        while self.weight > 0.0:
            self.tick()
            sleep(DT_NS / 1e9)
        return answers


def stop_on_signals() -> None:
    """The first stop signal unwinds the event loop so the release runs; the
    ones after it are ignored, or they would cut the release short. Python
    runs a handler only between events, so this relies on the tick timer."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def stop(signum, _frame) -> None:
        for each in signals:
            signal.signal(each, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for each in signals:
        signal.signal(each, stop)


def main(make_driver=G1Driver) -> None:  # pragma: no cover — dora runtime, exercised on hardware
    import pyarrow as pa
    from dora import Node

    from aisle.topics import stamp

    network = os.environ.get("AISLE_G1_NETWORK_INTERFACE", "")
    gripper_port = os.environ.get("AISLE_G1_GRIPPER_PORT", "")
    lease_s = float(os.environ.get("AISLE_G1_LEASE_S", "0.2"))
    takeover_s = float(os.environ.get("AISLE_G1_TAKEOVER_S", "0.5"))
    state_timeout_s = float(os.environ.get("AISLE_G1_STATE_TIMEOUT_S", "0.1"))
    halt_timeout_s = float(os.environ.get("AISLE_G1_HALT_TIMEOUT_S", "2.0"))
    log_path = os.environ.get("AISLE_G1_BUS_LOG", "")
    arm, gripper = make_buses(network, gripper_port)
    if log_path:
        header = {"source": arm.source, "kp": ARM_KP, "kd": ARM_KD}
        arm = RecordingArmBus(arm, time.monotonic_ns, LogFile(log_path, header))
    print(
        f"g1-driver: arm={'loopback' if network == 'loopback' else network} "
        f"gripper={'loopback' if gripper_port == 'loopback' else gripper_port}",
        file=sys.stderr,
    )
    driver = make_driver(
        arm,
        gripper,
        lease_s=lease_s,
        takeover_s=takeover_s,
        state_timeout_s=state_timeout_s,
        halt_timeout_s=halt_timeout_s,
    )

    node = Node()
    stop_on_signals()
    seq: dict[str, int] = {}

    def send(topic: str, value, metadata: dict | None = None) -> None:
        seq[topic] = seq.get(topic, 0) + 1
        node.send_output(topic, value, stamp({**(metadata or {})}, seq[topic]))

    def answer(answers: list[dict], meta: dict) -> None:
        for each in answers:
            print(f"g1-driver: halt_done {json.dumps(each)}", file=sys.stderr)
            send("halt_done", pa.array([json.dumps(each)]), meta)

    try:
        for event in node:
            if event["type"] != "INPUT":
                continue
            eid = event["id"]
            metadata = event.get("metadata") or {}
            if eid in ("joint_cmd", "gripper_cmd"):  # the gripper is normalized 0..1
                take = driver.on_joint_cmd if eid == "joint_cmd" else driver.on_gripper_cmd
                take(event["value"].to_numpy(zero_copy_only=False), metadata.get("sim_time_ns"))
            elif eid == "halt" or eid.startswith("halt_"):  # one input per producer (HLT-3)
                driver.on_halt(halt_text(event["value"]))
            elif eid == "reset":
                payload, meta = driver.on_reset(metadata.get("request_id", ""))
                send(
                    "reset_refused",
                    pa.array(np.array([0], dtype=np.uint32)),
                    {"request_id": meta["request_id"], "reason": payload["reason"]},
                )
            elif eid == "operator_present":
                driver.on_operator_present(halt_text(event["value"]))
            elif eid in ("operator_reset", "operator_arm"):
                act = getattr(driver, f"on_{eid}")
                print(f"g1-driver: {eid}: {act(halt_text(event['value']))}", file=sys.stderr)
            elif eid == "tick":
                out = driver.tick()
                meta = {"sim_time_ns": out["sim_time_ns"], "env_id": 0}
                if out["joint_state"] is not None:
                    send("joint_state", pa.array(out["joint_state"]), meta)
                send(
                    "gripper_state",
                    pa.array(np.array([out["gripper_state"]], dtype=np.float32)),
                    meta,
                )
                answer(out["halt_done"], meta)
                if "bridge_info" in out:
                    print(f"g1-driver: reason={out['reason']}", file=sys.stderr)
                    send("bridge_info", pa.array([json.dumps(out["bridge_info"])]), meta)
    finally:
        try:
            answer(driver.shutdown(), {"sim_time_ns": time.monotonic_ns(), "env_id": 0})
        finally:
            arm.disconnect()
            gripper.disconnect()


if __name__ == "__main__":
    main()
