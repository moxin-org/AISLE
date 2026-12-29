# ADR-g1-driver — G1 hardware driver (`g1-driver`)

Status: PROPOSED (G1-D/G1-D-r1, outer-loop entries #2/#3; draft amendment lane, not for main)

- Date: 2026-10-19
- Deciders: inner loop (octos lane2); outer loop (claude) reviews
- Requirement IDs: TC-2, TC-5, TC-6, HWP-5, HWP-6, HWP-7, HWP-8 (SPEC 010, SPEC 520)

## Context

AISLE's sim->real node-swap claim (SPEC 010) has one hardware bridge so far:
`so101-driver` (ADR-phase6-prep). The Unitree G1 campaign needs the same topic
surface on the `g1_right` embodiment: 7 right-arm joints + 2 Dex1-1 fingers
(`g1_29dof_mode_15_with_dex1_1`). The SO-101 driver carries three known gaps
the outer loop explicitly refused to inherit: no lease watchdog (the last
target keeps acting forever), `gripper_cmd` treated as radians, and
`gripper_state` published un-normalized.

Upstream facts (cited as `file:line@commit` in the code):

- `unitree_sdk2py` @ `814556d1` (`unitreerobotics/unitree_sdk2_python`), which
  pins `cyclonedds==0.10.2` (setup.py). Arm SDK = publisher `rt/arm_sdk`
  (`LowCmd_`), state = subscriber `rt/lowstate` (`LowState_`); right-arm
  motor slots 22–28, 0..1 takeover weight in `motor_cmd[29].q`; kp 60/kd 1.5,
  control_dt 0.02; CRC over every LowCmd
  (example/g1/high_level/g1_arm7_sdk_dds_example.py:69,74-75,107,111,135,168,173).
- Dex1-1 gripper: `unitreerobotics/dex1_1_service` @ `ced3216` is a C++
  serial↔DDS bridge over RS485↔USB speaking `rt/dex1/<side>/{cmd,state}`
  (`unitree_go::MotorCmds_/MotorStates_`, test_gripper.cpp:37, main.cpp:125);
  finger travel prismatic −0.02..0.0245 m (urdf/dex1_1.urdf:54). **No official
  Python interface is confirmed.**

## Decision

1. **Interface selection — injected protocol buses, not robot objects.**
   `g1_driver.py` defines `ArmBus`-shaped `write_arm(q7, weight)` /
   `read_state() -> {q, mode_machine, current_a?, temperature_c?}` and
   `GripperBus`-shaped `write(0..1)` / `read() -> 0..1`. `make_buses()` reads
   `AISLE_G1_NETWORK_INTERFACE` (interface name or `loopback`) and
   `AISLE_G1_GRIPPER_PORT` (serial or `loopback`). `loopback` never imports
   `unitree_sdk2py`/`cyclonedds` (asserted via `sys.modules` diff, the
   test_so101_driver.py:39 pattern).
2. **Weight ramp + lease semantics.** Takeover weight ramps 0→1 over
   `AISLE_G1_TAKEOVER_S` (default 0.5 s), release ramps 1→0; no torque step in
   either direction (mirrors the example's stage-4 release). The lease
   watchdog: no new command within `AISLE_G1_LEASE_S` (default 0.2 s) → stop
   following, ramp weight to 0, record `lease_expired` in telemetry/
   `bridge_info`. A later command never silently re-takes the arm; the ONLY
   re-arm path is the reset service reply (which always refuses the teleport,
   TC-6/ADR-34, and re-arms the lease).
3. **mode_machine gate.** `mode_machine != 15` → zero weight out, torque
   refused, `mode_mismatch` reason in `bridge_info` and telemetry.
4. **Finger mapping (CONTRACT semantics, G1-D-r1).**
   `gripper_cmd`/`gripper_state` are normalized with the AISLE CONTRACT
   semantics (env/CONTRACT.md:19,41; env/limits.toml:24-26):
   **0.0 = open … 1.0 = closed**. Which finger position is "open" is a
   geometry fact: unitree_ros@5994d4f
   `robots/g1_description/g1_29dof_mode_15_with_dex1_1.urdf:1113-1119` gives
   `right_dex1_finger_joint_1` axis `(0,-1,0)` and `:1142-1147` joint_2 axis
   `(0,1,0)` over prismatic travel −0.02..0.0245 m — +q moves finger1 −y and
   finger2 +y, so the fingers DIVERGE: the UPPER limit +0.0245 m is OPEN,
   the lower −0.02 m is CLOSED (same travel in dex1_1_service@ced3216
   urdf/dex1_1.urdf:54,139; the unitree_ros URDF is the geometry authority
   because it carries the axes). The two Dex1-1 finger positions in
   `joint_state[7:9]` are meters, symmetric:
   `finger = 0.0245 − grip × 0.0445`; `grip = (0.0245 − mean(fingers)) / 0.0445`.
   Exact inverse by construction; the same rule both directions.
5. **Dex1-1 real bus = HardwarePending.** `Dex1GripperBus.__init__` raises
   `HardwarePending` naming what is missing (either unitree_sdk2py
   MotorCmds_ bindings + the dex1_1_service daemon pinned to a commit, or an
   official Python service). We refuse to guess a protocol the vendor has not
   confirmed in Python.
6. **SDK2 install = out-of-lock (ADR-67/ADR-68 pattern).** `unitree_sdk2py` +
   `cyclonedds==0.10.2` are hardware-only; they never touch `pyproject.toml`/
   `uv.lock`. `tools/g1_runtime.py` (`install`/`verify`/`receipt`) installs
   via `uv pip` pinned to the SDK2 commit and writes a gitignored
   `.g1-runtime-receipt.json`; CON-8 (JSON stdout, logs stderr, exit 0 iff ok).
7. **Registry.** `g1-driver.yaml` manifest mirrors so101's topics
   (`arm: [g1_right]`, `safety_class: motion`); `g1_right` added to the
   capability schema arm enum (real + 7 byte-identical fixture copies),
   `curated_core.toml`, `EXPECTED_IDS`, the reserved_dists mirror, and the
   confinement `DENIED_IMPORTS` / fault-injector `FROZEN_ASSETS` tuples
   (symmetric with so101). `run_scenario(dof=...)` defaults to `SO101_DOF`
   (rows == 12 pin unchanged) and gains the G1-only `mode_mismatch` scenario
   outside the SO-101 `SCENARIOS` tuple.

## Consequences

- The G1 driver closes all three inherited SO-101 gaps; the lease/re-arm
  semantics are testable without hardware over loopback doubles (seeded,
  clock-injected, CON-5).
- `hardware_monotonic` (HWP-7 wording) labels every stamp; `joint_state` is
  wire 7+2 in the frozen `G1_RIGHT_JOINTS` order (TC-5).
- The real gripper path stays explicitly blocked rather than speculative;
  unblocking needs one upstream fact, not rework here.
- Freeze registry tests are expected red until G-I rolls the successor
  registration (outer-loop addendum): do not self-register.
- Drivers remain free-run; the budget guard stays the frozen authority and
  `clamp_step` (0.05 rad/tick) the belt under it.

## Amendment 2026-12-23 — faults the loopback doubles could not show

An audit ran the real-bus code against the message classes of the pinned SDK
(`814556d1`, on a Mac with a newer `cyclonedds` than the pin, no transport and
no robot). Requirement IDs: HWP-5, HWP-6, HWP-7, HWP-8, G1H-3.

- **The command did not construct.** `LowCmd_()` raises: the class has no
  field defaults. The driver now uses the SDK's factory (`idl/default.py:218`).
- **The first state stopped the node.** `temperature` is a pair, not a number.
  The hottest sensor of the seven arm motors is reported.
- **Torque was reported as current.** `tau_est` is now `tau_est_nm`. The SDK
  reports no current, so `current_a` is absent.
- **The lease belongs to `joint_cmd`.** Any command used to renew it, so
  gripper traffic held the arm on its last target after the arm's producer
  had died. This narrows decision 2.
- **A stopped `rt/lowstate` was not noticed.** The last pose was followed for
  ever. A state older than `AISLE_G1_STATE_TIMEOUT_S` (default 0.1 s) now
  releases the arm as a lease expiry does, and needs the same explicit reset.
  Age counts from the last message that moved the robot's `tick`; that the
  field advances on this robot is an assumption to check on the station.
- **`joint_state` is withheld** while there is no pose or it is too old. It
  was published as zeros before the first state.
- **Stopping the node ramps the weight down first.** A killed process still
  cannot, and what the robot does then is unknown until the HWP-10 drill.

The 0.1 s default is a judgment, not a measurement. The driver still accepts
`mode_machine` 15 only, so it refuses a 23-DOF robot.

## Amendment 2026-12-23 — arm authority

**Problem.** The driver sent kp 60 and no torque term, and clamped each
command to 0.05 rad from the *measured* pose. PD torque was therefore at most
3 Nm. By the vendored URDF the empty right arm needs 6.9 Nm at the shoulder
pitch to stay at home. The arm would have fallen as the takeover weight rose.
Simulation did not show it: `physics.toml` gives the simulated arm kp 250 to
4500 (HWP-5).

**Decision.**

1. The torque term carries the arm's weight: `aisle.hardware.g1_gravity`
   computes it from the URDF at the measured pose, for an upright torso and an
   empty hand.
2. The per-tick clamp applies to the reference sent to the bus, not to the
   measured pose. The reference may lead the arm by at most 0.15 rad, so a
   blocked arm pushes with at most 9 Nm of PD torque.
3. The torque term is limited so that it and the 9 Nm stay within each
   joint's URDF effort limit (25 Nm, wrist pitch and yaw 13.4 Nm).
4. During a release the reference stays where it was (G1H-3). Sending the
   measured pose, as before, removed the PD torque at once.

**Why 0.15 rad.** A mass model 20 percent off costs 0.023 rad at the shoulder
in the home pose, and the damping term at 1.5 rad/s costs 0.038 rad. 0.15 rad
leaves room for both and for a held box. It is a judgment, not a measurement.

**Not known until there is a robot.** Whether Unitree's controller already
adds gravity compensation under `rt/arm_sdk` (this term would then lift the
arm by up to 0.115 rad), the real masses, joint friction, and the effect of
torso lean. The first loaded step on the hoist must compare the arm with and
without the torque term before anything else moves. The tests use a
quasi-static model of the arm: they show the control law can hold the
weight, not how the arm moves.

## Amendment 2026-12-23 — review findings, and a real arm is refused

**A real arm is refused for now.** The pinned example commands 17 joints under
the one `arm_sdk` weight: both arms and the waist. This driver fills the seven
right-arm slots, so at weight 1 the left arm and the waist would be sent zero
gains. What the robot does then is not documented in the example. Holding the
left arm at its pose is possible, but G1H-4 forbids commanding the torso, so
the spec and the SDK disagree. `make_buses` raises `HardwarePending` for any
interface but `loopback` until the owner decides (CON-13).

Also changed, each with a test:

- A short or non-finite command is refused and does not renew the lease.
- The lease is checked before a command may renew it. A stalled loop let a
  late command take the arm back.
- A lease that runs out before the first robot state stays latched.
- The driver writes nothing to the bus until it is first commanded.
- A takeover window shorter than one tick is refused.
- Every change of the refusal reason is sent in `bridge_info`. Until now it
  stayed inside the process, against decisions 2 and 3.
- A reset forgets the last gripper command, and an arm command alone no
  longer opens the gripper.
- SIGTERM, SIGINT and SIGHUP run the release. The handler needs the tick
  timer to be running.

Open: a driver restarted after a kill at full weight does not know that
weight, and its first command starts the ramp from 0, a step down. This needs
a station procedure or a way to read the weight back.

## Amendment 2026-12-23 — both body-hold options are ready, none is chosen

Issue #706 asks what happens to the left arm and the waist under the
`arm_sdk` weight. Both answers are implemented and tested on the SDK's message
classes; `BODY_HOLD` in `g1_driver.py` selects one and ships as `None`, which
refuses a real arm.

- `left_arm`: the left arm keeps the pose it had at takeover. The waist slots
  stay at zero gain. Safe only if Unitree's controller keeps the waist then.
- `left_arm_and_waist`: the three waist joints are held too, as the pinned
  example does. This needs G1H-4 amended first (CON-14).

Choosing is a one-line change plus, for the second, the spec change. The held
joints get no gravity torque, so the left arm may sag by about 0.05 rad. A
23-DOF robot has one waist joint and five joints per arm; its slots are not
covered here.

## Amendment 2026-12-23 — system identification, rehearsed in simulation

**Decision.** The arm's latency, inertia, friction and static torque offset
will be measured, not guessed. `aisle.hardware.sysid` holds the excitation
(one joint at a time, 0.1 rad steps and slow ramps, 117 s for the arm), a
recorder that wraps the bus and keeps what was really sent, and the fit.
`tools/g1_sysid.py` rehearses it and fits a log.

**Rehearsal.** The excitation runs through the real `G1Driver` onto a
simulated arm with random dynamics the fit is not told. That arm has rising
friction near standstill, a constant torque missing from the model, jitter in
ticks and latency, states that arrive late, a noisy 14-bit encoder and torque
limits. Seeds 0 to 7, seven joints each, largest error:

| Parameter | Largest error |
|---|---|
| round-trip latency | 1.5 ms |
| inertia | 5.8 % |
| Coulomb friction | 1.9 % |
| viscous friction | 12.2 % |
| static offset | 0.011 Nm |

Seed 1 is an `accept` test; the other seeds were run once by hand. Seed 6 is
refused although nothing is wrong with it: one wrist joint reads a torque
ratio of 0.845, just outside the limit. The figures above include it. They are
for the 2 rad/s driver limit of the next amendment.

**A fit is refused, not returned,** when the log is incomplete, has gaps or
lost weight, when the encoder noise is above 3e-4 rad, when the latency is at
the edge of the search (60 ms), when inertia or friction is not positive, when
the repeats disagree, when the model leaves more than 15 % of the torque
unexplained, or when the motor's own torque estimate is more than 15 % off the
commanded torque. The last one matters most: a drive at 80 % torque makes
inertia and friction about 25 % too large, and nothing else shows it. Its limit
was set from the rehearsal, so a drive less than 15 % off goes unnoticed. At
the noise limit the largest inertia error was 6.4 % (seed 1); at 1e-3 rad it
was 63 %, with latency off by up to 14 ms.

**Limits.** This is `hardware_dry_run` material, not evidence about a robot.

- The simulated arm has no inertial coupling between joints, no backlash and
  no moving torso.
- One pose cannot tell a wrong mass from a payload, a leaning torso or a
  biased drive. The offset is their sum; a second pose has to separate them.
- The excitation does not check collisions: the hold pose needs 0.1 rad of
  free space around every joint.
- The torque check trusts the robot's `tau_est`, whose scale is unverified.
- The inertia is that of the whole moving arm about the joint. The
  simulator's rotor inertia is this value minus the links' part, or comes from
  running the same excitation in the simulator and fitting both logs.

**Not done here.** The excitation as a node and the driver's bus log are in
the amendment on the calibration graph. The tool accepts only simulated logs.

## Amendment 2026-12-24 — the driver keeps the guard's speed limit

**Problem.** `budget-guard` limits speed from the home pose, which it assumes
at start-up and after a reset (ADR-9). Nothing tells it where the arm is. On
hardware a reset is refused, so nothing corrects that either. With the arm
1.5 rad from home and one constant command, the arm in a live dataflow (guard,
driver, loopback arm, no simulator) moved at 5.0 rad/s, the driver's own limit
of 0.05 rad per tick. The guard allows 2 rad/s and reported nothing.

**Decision.** The driver's reference moves at most 0.02 rad per tick, the
guard's 2 rad/s at 100 Hz. `tests/graph/test_g1_loopback_graph.py` runs that
dataflow and also checks the lease and the refused reset end to end.

**Still open, for the owner.** The path from the arm's real pose to the
guard's reference is not checked against the workspace, because the guard does
not know that path exists. The guard should start from the measured pose or
refuse until the arm is near home. It is in the frozen set (CON-7), so that is
a separate change with human review.

## Amendment 2026-12-24 — the calibration runs as a dataflow

**Decision.** `aisle.hardware.sysid_node` sends the excitation through
`budget-guard` to the driver, like any other producer. With
`AISLE_G1_BUS_LOG=<path>` the driver writes what it measured and what it really
sent, one JSON line per command. It refuses to write over an existing file, and
a failed write ends the log, not the driver. The header's `source` comes from
the arm bus itself: `simulated`, `loopback` or `hardware`.

The node starts only when the driver would follow and every joint is within
0.05 rad of the guard's home pose, because the guard does not check the way
there (issue #712). It ends for good on any guard violation, any driver
refusal, a closed input, or a joint more than 0.08 rad from its command for
0.4 s. Twelve healthy simulated arms stayed below 0.054 rad over 0.3 s. It then
falls silent and the lease releases the arm.
It has no registry manifest: it is station maintenance, not a part an agent
may compose.

**Rehearsal.** `tests/graph/test_g1_sysid_graph.py` runs node, guard and the
real driver process in real time on the simulated arm, then fits the driver's
log. Four runs of seed 1, tick period 7.6 to 12.6 ms (1st to 99th percentile),
largest error over the seven joints:

| Parameter | Largest error |
|---|---|
| round-trip latency | 1.3 ms |
| inertia | 4.7 % |
| Coulomb friction | 1.6 % |
| viscous friction | 13.7 % |
| static offset | 0.001 Nm |

The lowest torque ratio was 0.87 on the last wrist joint, against a limit of
0.85, so a good log may now and then be refused and recorded again.

**Still open.** `fit` rejects `hardware` logs until there is a station to
define what such a log counts as. A joint that is stopped less than 0.08 rad
short of its command is not noticed while moving. A stop at half the swing is
refused by the fit; a light touch at the end of it may pass both. The driver
waits for each log write, so the log must be on a local disk.

## Amendment 2026-12-24 — the driver with the actuation gateway in front

**Decision.** `src/aisle/nodes/gated_g1.py` is `g1-driver` with the SPEC 460
gateway in the same process, as `gated_genesis.py` is for the simulator. A
command reaches the driver only after the gateway's own validation and clamp,
an audit row, a signature and a written receipt. A refused command does not
renew the lease, so when nothing good follows, the arm is released. A record
that cannot be written ends all motion, and a reset does not bring it back.

Three things differ from the simulator bridge:

- The driver runs free. A command goes on record when it arrives, and the
  gateway decides at the next control tick on the newest one of each channel,
  so a burst gets one rate step. While the driver has let go of the arm nothing
  is decided, so the rate reference stays where the arm was left.
- A command needs the stamp of the robot state it was decided on
  (`sim_time_ns`, host monotonic clock) and is refused when that is over 0.2 s
  old. Every producer in a hardware graph has to pass it on.
- The hardware refuses a reset and the arm stays where it is, so a reset does
  not move the gateway's rate reference to home.

The driver ignores the finger slots of a joint command, and so does this
gateway. `budget-guard` does not: a joint command that names open fingers pulls
its gripper reference back towards open. With joint commands at 100 Hz that
always name open fingers, the guard's clamp functions close the gripper fully
when gripper commands come at 33 Hz, and never past 15 % at 25 Hz. Producers
have to name the fingers they want.

**Checked.** `tests/graph/test_g1_loopback_graph.py` runs the same live graph
with both drivers. Behind the guard the gateway refused nothing, and the hashes
of what it released equal those of what the driver took. The calibration graph
runs through the gateway as well. A command and its
tick take 0.42 ms (median) instead of 0.26 ms for the plain driver; the slowest
of 20,000 took 9.4 ms, where the plain driver's slowest took 6.3 ms.

That run found a fault in the bus log: a state read twice, by a late tick and
the one right after it, got two times, the second 7 us earlier, and the fit
refused the log. The arm bus now reports the time of its state.

**Limits.** Loopback arm only: `hardware_dry_run` (THR-16). Both sides of the
signature are in one process, so it is no boundary against code in that
process. The gateway assumes that the arm starts at home, as the guard does
(#712). The guard's gripper step is meant for 30 Hz commands; one per 100 Hz
tick allows a faster producer about three times that speed. The import list of
`aisle.monolith.confinement` names `g1_driver` but not this module; that file is
pinned by the matched-session record and was left alone. There is no registry manifest yet: adding one changes the registry
hash, which needs the owner's approval, so agents cannot compose this node.

## Amendment 2026-12-24 — recorded frames in place of the camera

**Decision.** `src/aisle/nodes/camera_replay.py` sends recorded frames
(`frames/<camera>/<stamp>.npz`, with the VER-8 block as `calibration.json`) the
way a camera on the robot would: at their recorded spacing, stamped with the
capture time on the clock the arm driver uses, colour and depth of one frame
with one stamp. A late tick sends the newest frame only and `source_seq` shows
the gap. A frame whose size is not the calibrated one, or whose depth is not in
float metres, stops the node. The recording plays once. Simulator truth in it
is never sent (TC-9).

**Checked.** `tests/graph/test_g1_camera_graph.py` runs camera-replay, the
pinned detector, planner, trajectory node, guard, gateway and driver in free run
with no simulator. The committed rendered frame, with the camera mount moved so
that the boxes are on the G1's shelf, gave a pose within 5 mm and a whole pick
motion back to home, and the gateway refused nothing.

**Found.** Both are in the pose nodes (#716). The first is fixed since: pixels
with depth 0 are left out. The second is open:

- Depth 0 means invalid, but `estimate_pose` back-projected it, which put the
  point at the camera, above the box. Rendered depth has no such pixels; real
  depth cameras do. On the committed frame, with random pixels of the box set
  to 0 (100 draws per level and box, five boxes), 0.2 to 2 % of them moved the
  published pose by up to 14 mm without a sign of it, and at 5 % all but 3 of
  500 draws were refused.
- Nothing limits the age of the picture a pose comes from. In the live run it
  was 7.4 s, because frames queued up while the detector loaded.

**Limits.** Nothing in the repository records such a stream yet: a run's trace
folder keeps only the judged frames, seconds apart, and no `calibration.json`.
The test makes its own. One still rendered picture, a simulated arm and no box:
`hardware_dry_run`, and nothing about grasping. No registry manifest yet, for
the same reason as above.

## Amendment 2026-12-24 — a motion starts only with the arm at home

**Decision.** (#712, option 1, owner approval 2026-12-24.) The guard computes speed
and workspace limits from the home pose. In simulation a reset puts the arm
there; on a robot nothing does. With `AISLE_GUARD_START=measured` the guard reads
`joint_state` and passes nothing until every arm joint is measured within
0.05 rad of home, the distance the calibration node uses. After 0.2 s without a
joint command, the drivers' lease, it asks again, because the arm has been let
go. A running motion is not stopped by it. A new motion restarts the episode
timer, which on a robot has no reset to restart it.

The guard drops these commands instead of clamping them, so BG-6 is an exception
to BG-3. Passing home on as a hold would move the arm, and passing the measured
pose on would make the driver take the arm and hold it stiffly where the operator
wants to move it by hand.

**Consequences.** Someone has to bring the arm home before every motion, and after
every stop on the way. Every graph with a hardware driver has to set the switch;
`tests/unit/test_guard_measured_start.py` checks the committed ones.

## Amendment 2026-12-28 — nothing moves until the driver has the arm

**Fault.** (#722) The driver's weight rises over 0.5 s, but the motion node sent
waypoints from the first tick. The command ran 0.57 rad ahead, and the arm then cut
the corner instead of following the planned path, into the shelf.

**Decision.** `ik-trajectory` repeats the pose measured at the start of every motion
for `AISLE_TAKEOVER_HOLD_S`. A graph with the G1 driver sets it longer than
`AISLE_G1_TAKEOVER_S`; the camera graph uses 0.6 s. It counts `joint_state`
messages, because the driver sends one per tick and raises the weight by at most one
step per tick. Unset means no hold, so simulated graphs are unchanged.

The driver also lets go when the command gets more than 0.3 rad further from the arm
than it has been since the takeover, for more than 5 ticks in a row. It reports
`not_following` and needs a reset. An arm that starts far away is still brought in.
An arm held by a contact is now let go once the command is that far ahead; before,
the driver pushed with at most 9 Nm for as long as the command stood.

**Checked.** Simulation only: the driver class in front of the simulated arm, T0
expert, seeds 0 to 4, no carry latch, kp 60 and kd 1.5, true gravity.

| variant | picks | largest distance that lasted 6 ticks |
|---|---|---|
| hold | 5 of 5 | 0.14 rad |
| hold, commands 50 ms late | 5 of 5 | 0.14 rad |
| hold, friction 0.5, boxes 3 times heavier, 50 ms late | 3 of 5, 2 timeouts | 0.14 rad |
| no hold, driver check on | 0 of 5, let go about 0.5 s in every time | not measured |

The first three ran with the driver check off, to measure what it must allow. The
limit is twice that. In the last row the arm was let go before the point where it
collided without the check (1.2 s).

**Limits.** In these runs the weight blends the driver's command with a hold at
home. What the robot's own controller does with the arm in that half second is
unknown and has to be measured.

## Amendment 2026-12-28 — no pose from an old picture

**Fault.** (#716, second part.) Pictures queue while the detector model loads or a
detection runs, and nothing looked at their age. If a box moves in that time the arm
goes to where it was.

**Decision.** With `AISLE_MAX_PICTURE_AGE_S` the L2 pose node skips every picture that
is older than that when the detector would take it. The request stays pending, so a
newer picture answers it. If none is fresh enough, no pose is sent and the arm stays
where it is. A graph with a hardware driver sets it; the camera graph uses 0.5 s.
Unset means no limit. It must not be set in a simulated graph: the age is measured on
the host's monotonic clock, so every simulated picture would look too old.

**Checked.** The camera graph, live, one run each on this Mac (`hardware_dry_run`),
time since the picture was taken:

| | no limit | limit 0.5 s |
|---|---|---|
| pose sent | 10.5 s | 1.2 s |
| first arm command | 11.4 s | 2.1 s |

**Limits.** The setting bounds the age when the detector starts, not when the arm
moves. Detection (about 0.65 s here) and planning (about 0.9 s) come on top, and a
computer that stalls after the detection is not caught. Camera and node have to share
one clock, so a camera on another computer needs its stamps translated first.
