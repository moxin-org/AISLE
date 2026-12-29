# ADR-g1-embodiment — Unitree G1 support, scope A: `g1_right` wire, mode-15 machine, held-DOF mechanism

Status: PROPOSED — draft for owner review under CON-14/CON-7. This work
lives on `task/g1-a` (off `g1/base`, to be fast-forwarded into
`feat/g1-support`); it MUST NOT merge to `main` until the owner rules on
both the TC-5 amendment (spec-change draft in this branch) and the
frozen-set widening (assets/g1 in `tools/env_hash.py`). Relationship to
ADR-66: ADR-66 sequences evidence (pilot tier before confirmatory);
nothing here claims a measured result — this is embodiment plumbing for a
lane the blueprint scopes, and it inherits ADR-66's rule that draft work
stays out of the record until ratified.

## Scope A: why right arm + right hand only (7+2)

The G1 campaign's first slice controls the right arm's seven revolute
joints plus the right Dex1-1's two prismatic fingers — the same 7+2 wire
shape as `franka`, so the bridge, verifier workspace checks, and topic
contract semantics transfer unchanged (`n_dof=9`, `names` metadata
disambiguates per TC-5). Wiring all 33 actuated DOFs now would grow the
action space the campaign does not study yet and couple this lane to
balance/locomotion decisions nobody has ratified. The cost of scope A is
the held-DOF mechanism below; the cost of full-body scope is every later
decision being load-bearing on an unreviewed contract. Scope A is the
recoverable choice.

## Why `g1_29dof_mode_15_with_dex1_1`

The official `unitree_ros` table (vendored as
`assets/g1/UPSTREAM_README.md`) pins the mode: mode_machine 15, hip gear
{22.5, 22.5}, new 5010 wrists, unlocked waist, 6·2 leg + 3 waist + 7·2
arm + 2·2 Dex1-1 finger DOFs = 29 body + 4 fingers = **33 actuated
DOFs** (`floating_base_joint` is not a DOF). mode 15 is the up-to-date
variant with the 5010 wrist and unlocked waist — matching the physical
lane robot — and `with_dex1_1` is the only official description carrying
the Dex1-1 gripper the campaign actually grasps with. Pinned at upstream
commit `5994d4f` (BSD-3-Clause), vendored verbatim with all 39 referenced
meshes (`assets/g1/PROVENANCE.toml`), mirroring ADR-27's SO-101
provenance discipline (CON-5, SCN-4).

## Held-DOF mechanism: `held_joint_names`, not `hold_unlisted_joints`

Two designs were on the table:

1. an explicit `held_joint_names` list in the profile, or
2. a boolean `hold_unlisted_joints = true` ("everything not in the wire
   is held").

We choose (1). Reasons:

- **Fail-loud coverage.** With a list, `profile_dof_indices` can enforce
  the partition — wire ∪ held must equal the robot's DOF set, disjoint —
  and reject both overlap and gaps at startup. A boolean cannot detect a
  gap: if a new URDF revision renames a joint, "hold unlisted" silently
  holds a DOF nobody audited, and the failure surfaces only as degraded
  sim behavior. Explicitness turns an asset drift into a hard error,
  which is the CON-5 instinct.
- **Symmetry with the existing contract.** `arm_joint_names` /
  `gripper_joint_names` are already explicit lists; the held set gets the
  same shape, the same resolution path (`robot.get_joint` by name), and
  the same "never trust parser order" rule.
- **The boolean's only advantage** — profiles never go stale when the
  robot model changes — is exactly the property we do NOT want here: a
  G1 wire must fail loudly when the embodiment changes underneath it.

Semantics (implemented in `src/aisle/embodiment.py`, frozen file — this
ADR is the CON-7 authorization trail):

- `profile_held_joint_names(profile)`: `()` for every profile that does
  not declare held joints — including legacy full-coverage wires
  (`franka`/`so101`/`mobile`), whose behavior and return values are
  unchanged.
- `profile_dof_indices(robot, profile)`: without `held_joint_names`, the
  legacy rule stands verbatim (wire alone must cover every DOF, coverage
  and uniqueness enforced). With `held_joint_names`: resolve both by
  name, reject overlap, reject under-coverage, return **wire indices
  only** — the wire shape on the bus does not change.
- `held_dof_indices(robot, profile)`: the held DOF indices, in declared
  name order; `()` when none.
- `from_wire_joint_order(values, indices, base=None)`: `base=None` is
  bit-identical to the old behavior. With `base` (a full-length native
  vector, held joints already at home), the result is a copy of `base`
  with only the wire positions overwritten — the bridge's command path
  for partial-coverage wires.
- `held_joint_names` without `arm_joint_names`/`gripper_joint_names` is a
  `ValueError` (there is no wire to hold complement to).

## mode_machine consistency

Any physics engine this description loads into MUST run mode 15 — the
same `mode_machine` number the upstream table assigns to
`g1_29dof_mode_15_with_dex1_1`. A mismatched mode (e.g. a 23dof or
lock-waist variant) changes the joint set under the wire contract and
the partition check will (by design) fail; that failure is the mechanism
working, not a bug to suppress. Downstream config (physics.toml, scene
bridge) is out of scope here and lands with the next board item.

## Tests

`tests/unit/test_g1_contract.py` (mirrors `test_so101_contract.py`):
PROVENANCE/license/mesh closure; right-arm order vs
`G1_RIGHT_ARM_JOINTS`; Dex1-1 prismatic limits [-0.02, 0.0245]; total 33;
robot name `g1_29dof_mode_15`; fake-DOF-indexer tests for shuffled
parser order, partition rejection, held-position preservation, wire
round-trip, legacy non-regression. `tests/unit/test_env_hash.py` gains
the G1 asset-mutation case (CON-7).

## Guard velocity envelope (G1-F1 addendum)

`env/limits.toml [embodiment.g1_right] qdot_max` does NOT take the URDF's
declared motor velocities. The URDF rates — 37 rad/s at the shoulder/elbow
and 27 rad/s at the wrist, effort 25/13.4 Nm — are the raw actuator
envelope of a 25 Nm-class humanoid arm; a guard that admitted them would
sanction wrist flicks near 4 m/s at the 0.42 m chain, which no table-top
retail scene needs and no co-located operator should stand near. The guard
enforces a conservative envelope instead: arm joints `min(URDF, 2.0)`
rad/s (≈ 0.84 m/s at full extension), fingers at the URDF's own 0.2 m/s
(the Dex1-1 is travel-limited and slow by construction). Tightening the
guard below the actuator envelope is safety margin, never a claim about
the hardware's capability; if a task ever needs more, the owner amends
this section with measured justification, not a URDF copy-through. The
URDF rates stay visible in `chain.qdot_max` for provenance.

## G1-F2 known limitation: cross-body far-column transfers

The staged planner solves the full pick/place ladder for the C1 near
columns (x=0.28 and the right-biased x=0.24 slots), verified end-to-end
(rise, transit descent, in-place wrist roll, advance, lift, retract,
free-yaw transfer with tray roll, lower, home). The cross-body far column
[0.24, +0.16] — the RIGHT arm reaching across the torso — stalls the
transfer-stage DLS in an elbow-family switch: warm starts plateau ~0.04 m
out, and the cold solution lands on a different branch (3.5 rad away).
Every remediation was measured and rejected by a safety gate: five
Cartesian routes (direct, flipped parity, side-column, near-column hop,
high arc) with free-yaw all stall; the joint-space sweep between the two
families clears the shelf footprint (min TCP z 0.999 over boxes topping at
~0.92) but flips the palm mid-sweep (worst rot[2,2] +0.85 vs the required
palm-down -0.90). The planner therefore fails LOUD there (plan.error set,
no waypoints execute) rather than emitting an unverified swing — the same
discipline the front-flip sweep enforces. Lifting this needs either a
measured transfer-route profile (like so101's trajectory_transfer_route)
or a smarter solver; tracked for the follow-up. Grasp-side reachability
of that column is NOT affected (direct IK solves it; the sim parity test
uses seed-0 cetirizine at [0.24, -0.16] and passes).

## G1-F3 resolution: the same-side far slot plans

The cross-body column is gone from the C1 lattice (outer-loop ruling);
its replacement, the same-side far slot [0.28, -0.24], hit the SAME
solver family and was lifted with three planner fixes, all measured on
that slot: (1) the free-yaw transfer lands the wrist ~0.94 rad of yaw
from the place frame and the direct tray roll misses its basin while the
180-degree tool-z parity converges — the tray roll now retries both
parities; (2) the tallest box (cetirizine, place_z 1.075) needs the
flipped parity for the tray descent too — the lower stage retries both;
(3) the rise hop from home arcs the executor's interpolation above the
1.30 m workspace ceiling (measured peak 1.341 from the home-seed
solution vs 1.144 from a different seed) — the rise waypoint is now
solved cold over the fixed seed ladder (both parities) and the FIRST
solution whose interpolated arc keeps the TCP inside the workspace AABB
wins. With those, all five slots x five meds plan guard-clean
(tests/unit/test_g1_scene_plan.py, 0 xfail; far-slot planning cost
~5-6 s per med). The cross-body limitation above remains recorded for
the removed column; no slot in the current lattice is unplannable.
## G1-H-r2: kinematic carry latch — a sim aid, not real-grasp evidence

The smoke evidence (run 20261019-215328-9e8aeb, seed 1) shows the Dex1-1
fingers DO close onto the box (normalized grip plateaus at 0.726 against
the box surface — the physical contact stops them short of the 1.0
command) and the box lifts ~0.12 m, then slides out of the pinch in
transit and falls down the slot column. Genesis does not retain the
Dex1-1 pinch under motion — the exact precedent SO-101 hit (ADR-27 /
ADR-18 pattern). The decision: enable the bridge's kinematic carry latch
for g1_right (close 0.65, below the measured on-box plateau; release
0.20; max distance 0.15 m). The latch captures the nearest in-envelope
box in the hand frame from grip close and returns it to physics at open
— no target identity, no contact forces.

**This is a simulation aid only.** It is NOT evidence that the real
Dex1-1 can retain the box: real retention is a force-controlled pinch
whose characterization belongs to the hardware phase. Any real-robot
grasp claim must be re-established with measured finger forces.

## G1-H-r4: grasp command and latch threshold consistency

The r3 smoke dropped the box because two lanes' parameters were each
locally sane and JOINTLY contradictory: `gripper_grasp_cmd` 0.55 closed
BELOW `carry_latch_close` 0.65, so the latch could never fire (and the
command was a dead stop, not a squeeze). The invariant, now pinned by
tests/unit/test_g1_grasp_consistency.py for every med and for so101:

- per-med contact plateau (finger qpos at two-face contact, normalized
  grip `g = (0.0245 - f)/0.0445`, `f` = grasp-axis width / 2):

  | med | grasp-axis width | contact plateau |
  |---|---|---|
  | omeprazole | 0.045 m | 0.045 |
  | amoxicillin | 0.040 m | 0.101 |
  | ibuprofen | 0.035 m | 0.157 |
  | metformin | 0.035 m | 0.157 |
  | cetirizine | 0.030 m | 0.213 |

- `gripper_grasp_cmd` 0.90 is a SQUEEZE above every plateau (the PD
  keeps holding force after contact);
- `carry_latch_close` 0.03 sits under the LOWEST plateau (0.045) — the
  latch engages mid-close BEFORE two-face contact, mirroring so101's
  design (its 0.68 fires under the measured 0.75 contact onset);
- an empty-hand close ramps g through 0.03 but cannot mis-latch: the
  planner opens fully (`gripper_pregrasp_cmd` 0) before every approach,
  so a close stroke only begins with the target box already the nearest
  neighbour, and `carry_latch_max_distance_m` 0.15 bounds the capture to
  the pinched volume;
- `carry_latch_release` 0.01 keeps a wide hysteresis band (no chatter).

Still a sim aid only — NOT evidence of real-robot grasp capability.

## G1-C4: arm PD gains — the tracking-failure root cause

G1-F6 traced the gripper-reopen loop to TRACKING failure: the 7 wire arm
joints rode Genesis's URDF default kp=100 (nexus_physics.toml) — the
profile carried gripper and held-DOF gains but none for the arm —
producing the ~0.075 m gravity droop per 0.1 m commanded lift. SO-101's
light arm made the default adequate; the G1's 3.55 kg arm + 0.73 kg
Dex1 did not.

physics.toml now carries arm_kp/arm_kv, sized from MEASURED static
gravity torques (err x kp with the heaviest box pinned to the hand in
home/shelf/tray holds): shoulder pitch ~11.8 N·m, roll ~21.8, yaw
~15.0, elbow ~5.5, wrist roll ~4.2, pitch ~0.7, yaw ~0.9. kp = tau /
0.005 rad (2x under the 0.01 rad budget): [2500, 4500, 3000, 1200, 900,
250, 250]; kv = 2*sqrt(kp*J_eff) at zeta ~ 1.0-1.5: [50, 70, 55, 35,
12, 8, 8] — no overshoot ring at dt=0.01 in the 200-step holds. The
loader applies them to EXACTLY the wire arm DOFs; profiles without the
keys (franka/so101) are bit-identical.

## G1-C5: the render warmup runs BEFORE the dora Node()

The outer-loop pinned smoke (outer-smoke-g1, dora 48e96b5) caught the
C3 warmup's placement bug: with `warmup_render` AFTER `node = Node()`,
the 11.2 s first-render compile blocked the event loop, >1100 10 ms tick
events piled into the zenoh channel, and the bridge DROPPED the first
reset ("event channel full; dropping zenoh input") — episode 0 sat at
"holding at sim step 0 until the first reset" until the 9.5 min wall
budget died. The fix: hoist the warmup to BEFORE `Node()` — before the
subscription exists, nothing can pile up. The channel set is derived
locally from env + cfg (rung_topic_rates + the lockstep
AISLE_TURN_OUTPUTS filter); nothing between the scene build and the
warmup needs the node. The result stays DISCARDED (CON-5 zero state
impact — the C3 bit-identity sim test still pins it), and
tests/unit/test_g1_warmup_order.py pins the source-level ordering.

## G1-C5: the latch-offset hypothesis REFUTED (9 cm place offset)

The outer loop hypothesized the latch captured an un-centered box
offset at the 0.03 grip crossing (fingers just starting to close), and
the kinematic carry dragged it to the tray, doubled by the F3 tool-z
flip. Forensics on the pinned relaunch-1 traces (cetirizine, the 9 cm
episode; grip/joint/oracle traces joined on sim_time) REFUTE it:

- at the latch capture tick (grip first >= 0.03 near the hand, oracle
  row 818): box (0.279, −0.079, 0.885) vs TCP (0.281, −0.080, 0.912) —
  lateral capture offset 0.002 m (the dominant component is vertical,
  the TCP hovering above the box center);
- at the release tick (grip falls < 0.01 with the box high, row 1158):
  box (0.151, −0.344, 1.034) vs TCP (0.151, −0.341, 1.060) — the
  carried offset grew to only 0.003 m (drift 0.001 m over the whole
  transit; the latch carried faithfully), and the RELEASED box sits
  0.022 m from the tray center (0.13, −0.35), essentially ON it;
- the 9 cm error appears only AFTER the release: the box's final rest
  is (0.221, −0.325, 0.035) — 0.094 m from the tray center, on the
  floor — i.e. the box was placed correctly and then swept off during
  the post-release withdrawal, the same failure family G1-F7's
  withdrawal clearance fixes (this run predates 0d38613's dz +0.08
  tracking-plateau margin).

No latch change was made (the capture/release offsets are millimetres;
there is nothing to center). The carry latch remains a simulation aid
only, NOT evidence of real-robot grasp capability.

## G1-H: cold-build budget — warmup, not budget inflation

Genesis caches CoACD convex decompositions and compiled kernels per
machine. Measured (outer-loop probe, lane1, metal backend): the G1's
FIRST scene build costs ~470 s (import+init ≈20 s, add_entity ≈280 s —
almost entirely per-link CoACD — scene.build ≈170 s of kernel compile),
while a warm build costs ~20 s and 100 steps ~3 s.

`rollout.py`'s `GENESIS_BUILD_BUDGET_S = 420` therefore fails a COLD G1
build (~470 s). The decision: **the budget stays**. The build budget
protects every embodiment's steady-state expectations; inflating it for
a one-time per-machine cost would loosen protection for every future
run. The one-time cost is paid deliberately instead:

- `tools/sim_warmup.py --embodiment g1_right` builds the scene once,
  reports per-stage wall times, and infers cache warmth (warm if the
  scene build is < 60 s — between the measured warm ~27 s and cold
  ~470 s). New machines run warmup before their first rollout; the M0-6
  gate and rollout docs say so.
- No relock of the budget, no silent retry-inside-rollout: a cold build
  inside rollout still fails loudly, which is the correct signal that
  warmup was skipped.
- G1-H-r1: the FIRST camera render pays a one-time shader/kernel compile
  too (measured 10.6 s/frame — the wall_clamp root cause of the first
  M0-6 gate run). sim_warmup therefore renders one frame per camera on
  the channels the bridge publishes (overhead rgb+depth+seg, wrist rgb);
  scene-build warmth alone does not cover render compilation.

## G1-F5: execution-duration budget and first-launch planning bound

Execution duration (ep1, smoke 20261019-234952): the 13-stage plan did
not finish inside the tier's 60 s episode. Measured with the real
StageStreamer cadence over the whole slot lattice under a sagging
actuator (qpos = cmd - 0.08 rad, the MJCF gravity droop the integral
comment documents): worst 32.4 s at the 0.5 velocity scale, 28.3 s at
0.8, 27.0 s at 1.0; transfer alone was 10.7 s at 0.5 vs 5.6 s at 1.0.
The free-space stages (retract/transfer) now run at 0.8 rad/s — 40% of
the guard's 2.0 rad/s qdot envelope — and the systematic test
(test_g1_scene_plan.py::test_every_slot_execution_fits_the_episode_
budget) asserts every slot's modeled duration fits the tier budget read
from tier_budgets minus a 20 s stabilization margin. Shelf-proximate
insertion stages keep their slower scales; the episode budget and the
guard limits are untouched.

First-launch planning bound (ep0, same smoke): planning burned 9 minutes
of lockstep wall clock with no crash and no verdict. Root cause: ONE
unreachable cold ik_solve walks the full 32-seed x 2-rotation ladder
(measured 37.5 s wall), and the staged chain multiplies that across
stages and parity retries with no global bound. StagedPlan now runs
under the profile's ik_plan_budget_s (30 s — legitimate plans measure
4.7-5.8 s, so ~5x headroom); every stage-boundary failure reports the
budget by name when the deadline has passed, and the unreachable-pose
test pins a loud plan.error inside 90 s wall (measured ~40 s).

## G1-F8: the planning budget is bounded by the turn watchdog

Planning runs SYNCHRONOUSLY inside a lockstep turn, so the F5 planning
budget is subordinate to the ordinary turn watchdog (ADR-30,
ORDINARY_TURN_WATCHDOG_S = 10 s): the outer smoke outer-smoke-f7b saw
`plan ready` land 3 s AFTER the watchdog expired at turn 1:8 and the
dataflow freeze at sim 0.07 s. The profile budget is now 5.5 s (0.55 x
the watchdog, read from turn_barrier at planning time —
test_plan_budget_respects_the_turn_watchdog pins the relation), and the
deadline is threaded through every solver call (seed ladder, per-DLS
iteration, backtracking, rolls, the rise arc sweep) so a stalled plan
fails LOUD inside the budget instead of burning through the watchdog.
Reaching it took measured work cuts, not looser gates: tolerance early
exit in _dls (also enabled for so101 — 12-15 s full-budget plans dropped
to ~0.15 s), ik_max_solver_iters 200 -> 80 and ik_max_starts 32 -> 16
(now actually read from the profile), a batched FK/Jacobian/line-search
path for g1 (equivalent to the serial path within 1.6e-11), and roll
ladders carrying their hover tolerances. The whole 25-case lattice plans
with zero failures; worst wall 5.53 s under load (independent probe),
and the wall-clock test walks the same lattice under the 0.6 x watchdog
cap. So101 and franka are pinned by the same cap assertion (franka
measures 2.9-3.7 s; so101 needed the early exit above).

## Amendment 2026-12-29 — the box decides the grip friction

**Fault.** (#721) Genesis takes the higher friction of two touching surfaces. The robot
had none set, which means 1.0, so the box's 0.80 and its jitter never reached the
grasp.

**Decision.** `[materials.robot] friction = 0.30`, for every part of every robot. It is
below the shelf, the tray and the lowest jittered box, so the surface the robot touches
decides. The number is a way to say that, not a measurement; a contact between two
robot parts or with the ground plane is the only place where it could count itself.
`kinematic_carry_latch` stays on for the G1 and the SO-101.

**Why the G1 keeps the latch.** (#718) Switching it off was tried and looked fine at the
scene's one substep per 10 ms: 10 of 10. At five substeps the same version delivered
only 4 of 10. One substep is too coarse to judge a contact grasp.

**Checked.** T0 expert graph, teleport reset, oracle verifier, Genesis, seeds from 0.

| arm | substeps | before | robot 0.30, latch as before | robot 0.30, G1 latch off |
|---|---|---|---|---|
| G1 | 1 (the scene) | 10 of 10 | 10 of 10 | 10 of 10 |
| G1 | 5 | 5 of 5 | 10 of 10 | 4 of 10 |
| Franka (no latch) | 1 (the scene) | 10 of 10 | 10 of 10 | same |
| Franka (no latch) | 5 | not run | 10 of 10 | same |
| SO-101 | 1 (the scene) | 10 of 10 | 10 of 10 | same |

**Limits.** With the latch on, a delivered box does not show that the G1's hand can hold
it. That needs the friction of the real gripper pads on the real cartons; the box's 0.80
and the width of its jitter are not measured either. Earlier recorded runs used a grip
friction of 1.0 and are not comparable at this level. The optional engines are unchanged
by this: they were not run here.
