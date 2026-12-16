# The actuation-gateway in a live dataflow

Status: development check on Genesis. Not a measured result and not a
confinement claim. Stage 2 of ADR-75 (issue #682).

SPEC 460 specifies an `actuation-gateway`: every motion command is validated,
clamped, recorded and signed before the driver applies it. Until now the
gateway existed as a library with a fixture result and ran in no dataflow.
`graphs/gated_t0.yaml` runs it under the T0 expert.

## What runs

- `src/aisle/nodes/gated_genesis.py` is the bridge node of the gated graph.
  It starts the unchanged bridge (`dora_genesis.main`) and wraps the dora
  node object the bridge reads from. The bridge source is hash-pinned and is
  not edited.
- `src/aisle/harness/gateway_wire.py` holds the gateway side (`LiveGateway`,
  a thin layer over `ActuationGateway`) and the driver side
  (`DriverVerifier`), plus the append-only record files.
- `graphs/gated_t0.yaml` is `graphs/expert_t0.yaml` with only the bridge's id
  and path and the turn plan's name changed. A unit test holds that equality.
- `registry/manifests/gated-genesis.yaml` declares the same ports and
  capabilities as `dora-genesis`. Adding it moved the registry hash, so
  `bnd-task-band-calibration-v21` is a successor that changes only identity,
  lineage and that hash (owner approval 2026-12-14).

## Why the gateway is inside the bridge process

VAL-5 requires every input of every node that feeds a bridge motion input to
trace back to `budget-guard`. A separate gateway node between the guard and
the bridge has a `turn` input that does not, so the validator refuses the
graph. The validator is hash-pinned and correct to refuse; the gateway moved
into the bridge process instead. Two consequences:

- The check does not depend on graph wiring. Whatever sent a command, the
  bridge process validates and clamps it again before applying it.
- The capability key is minted in the bridge process at start-up. It is not
  written to a file or an environment variable.

## What each command goes through

The lockstep bridge buffers a turn's inputs, keeps the newest per channel,
discards the motion inputs of a reset turn, and for 20 ticks after a reset
drops what it reads. So the gateway decides when the bridge reads a command,
not when the command arrives.

1. On arrival the request is written to `actuation-audit.jsonl` beside the
   run's results (decision `arrival`) with an arrival number. The number is
   in the `source` of every later audit row for that request and in its
   receipt row, so the files can be joined. Nothing else happens yet.
2. When the bridge reads the surviving command of a turn, the gateway
   validates shape, finiteness and the simulation time stamp, and clamps
   against the target of the previous physics step with the same functions
   `budget-guard` uses (THR-5). A gripper request must be exactly one value.
   The bridge reads a turn's joint command and then its gripper command
   before one step, and both move the fingers. Both are limited against the
   same pre-turn target, and the combined target becomes the reference when
   the turn closes, so the fingers get one rate allowance per step.
   A joint command may place the fingers of one gripper differently; see
   "Fingers that stand apart" below.
3. It writes its decision to the audit file, then a `released` row with a
   hash over the channel and the value handed to the bridge. If any of these
   rows or the gateway's own receipt cannot be written, the command is not
   released, and no later one is (THR-7, THR-8).
4. It signs the command with the epoch-bound capability, together with the
   channel it authorised. The driver side checks signature, channel,
   environment, epoch, payload and sequence number (THR-4, THR-6) and writes
   a receipt to `actuation-receipts.jsonl` with the same hash, computed
   from the value it admits. If the receipt cannot be written the command is
   not applied and the session stops. When any row of the receipts file
   cannot be written, the wrapper writes a `stop` row (`receipt_sink_failure`)
   to the audit file at once, so the failure shows even when no further
   command arrives. If that row cannot be written either, the bridge process
   stops.
5. A refused command is replaced by the last committed target, never
   dropped: the bridge closes each turn by counting commands, and holding
   position is the fail-closed outcome (THR-7). Joints and gripper share one
   committed target, so a held joint command keeps the fingers where the
   last admitted gripper command put them. A base command has no gateway
   channel and is applied as zero.
6. When the bridge executes a reset, the gateway clears the committed
   target, re-references the clamp to home, records the reset in the
   receipts file and starts the same 20-tick countdown the bridge runs.
   Commands the bridge reads during the countdown are given the home hold,
   are not signed, and are recorded as `not_forwarded` (`reset_settling`).
   The gateway still checks each of them (audit decision, then an
   `unforwarded` row) and moves its rate reference, as `budget-guard` does;
   see "After a reset" below.
7. An input the bridge never read (superseded in its turn, or motion in a
   reset turn) is recorded as `not_forwarded` when the turn closes, or when
   the bridge stops.
8. On the turn that shuts the bridge down, the bridge reads its commands and
   exits without stepping. The shutdown flag is on that turn's commit, which
   the wrapper sees first, so those commands are given the hold, are not
   signed, and are recorded as `not_forwarded` (`bridge_shutdown`).

A relaunched bridge appends to the same two files. Every row carries a
`launch` value, fresh for each bridge process, and each launch opens with a
`launch` row naming its turn epoch. Sequence numbers, time stamps and
arrival numbers restart with the launch and are to be read per launch.

### After a reset

The bridge drops what it reads for 20 ticks after a reset. `budget-guard`
cannot see that. It sets its rate reference to home when the reset is done
and then advances it on every command it sends, including the dropped ones.
In the expert graph the new episode's plan starts while the bridge is still
dropping, and 12 joint commands are dropped. The first command the simulator
receives is therefore several rate allowances from home (6.6 in the
development check). This happens without the gateway too.

The gateway used to keep its reference at home through the settle. It then
limited that first command to one step and caught up over the next 12
ticks, so a gated run differed from an ungated one after every reset. That
is no longer so. The gateway checks the dropped commands as the guard
checked them, the two references are equal when the settle ends, and a
guard-safe stream passes unchanged.

The cost is stated in the record, not hidden: the first target applied after
a reset can be many rate allowances from the last applied target (home).
When a turn's applied target is more than one allowance from the previous
turn's, the wrapper writes a `step_over_allowance` row to the receipts file
with the size in allowances and a reason. A finger is measured against the
allowance of the channel that placed it: the gripper channel's when an
applied gripper request set the fingers in that turn, and the joint
channel's otherwise, which is the smaller of the two (0.5 mm against about
1.7 mm a step for the Franka). The row's `fingers` field names the channel
used. The reason is `after_reset` when
the reference was ahead of the applied target before the turn, which only
commands dropped after a reset cause, and `in_episode` otherwise. An
`in_episode` row means the limit was not kept, and fails the safety report.
Removing the step itself needs a change to the pinned bridge or guard, in
both graphs.

### Fingers that stand apart

A joint command may place the two fingers of a gripper at different
positions, and the gateway applies it like any other joint command. The
bridge applies a gripper value to every finger joint, so for such a target
no gripper value holds the fingers still, and a gripper command would move
both fingers to one position in a single step, however far apart they are.

So when a turn opens with the fingers of the last target apart (by more than
1e-6 of the gripper range), the wrapper keeps `gripper_cmd` from the bridge
for that turn:

- It holds the turn's commit until the turn's inputs are complete, takes
  `gripper_cmd` out of the commit's counts, and hands the bridge one joint
  command. That is the turn's own joint command, or one the wrapper adds
  when the turn has only a gripper command.
- The gateway builds that command's target from the turn's requests. The
  joint request is limited as always. A gripper request moves each finger
  toward the requested value by at most one gripper allowance from where
  that finger stood, using the guard's gripper clamp per finger, and
  overrides the joint request's fingers, as the bridge's order of
  application does. A refused request changes nothing of its own.
- Each request gets its own `released` row in the audit file, marked
  `folded`, with the hash of the one command the bridge was given. The
  receipts file gets one row for that one command, written in one write:
  it is marked `folded` and its `requests` field lists the channel,
  correlation id and arrival number of every request the command carried.
- If recording one request trips the gateway's teardown, the whole command
  is cancelled, the request accepted before it included.
- The command is signed with its whole-arm target, and the driver side
  admits it only with that target.

When the fingers are a pair again the next turn passes through as before.
In a turn that opens with the fingers together, a joint command that parts
them followed by a refused gripper request leaves them together: the bridge
applies the gripper hold to both fingers, within one allowance of where they
stood, and the gateway and the driver side record that position. The hold
changed the target that the joint command's receipt describes, so the
wrapper writes a `hold_applied` row (`fingers_paired`) to the receipts file
with the refused request's correlation id and arrival number and the hash of
the gripper value the bridge was given.

The expert graph never parts the fingers, so its turns never take this path.

The bridge refuses to start with a mobile base, with more than one
environment, without lockstep, with an embodiment profile that has no home
pose, or with finger joints whose limits differ: the gateway has no base
channel, keeps one rate reference, takes its decision where the lockstep
bridge reads, mirrors a settle the bridge only runs when there is a home
pose, and limits each finger with the same gripper limits.

The settle countdown is a mirror of the bridge's, advanced by the bridge's
own `sim_turn` output. The bridge is hash-pinned and exposes no hook at the
point where it drops or applies a command, so the mirror is the closest
available observation; if the two ever disagreed the wrapper would give the
bridge the home hold, which is the safe side. A unit test runs the mirror
beside the bridge's own `BridgeTurn` and `ResetQuarantine` classes.

## Development check

`tests/graph/test_gated_graph.py`, Genesis, seed 3, ibuprofen, two episodes,
run locally on 2026-12-15 with the two changes above:

| Item | Result |
|---|---|
| Episodes | 2 of 2 success |
| Requests that arrived | 4,098 |
| Commands applied, all passed unchanged | 4,070 |
| Commands clamped | 0 |
| Commands refused or held | 0 |
| Read by the bridge during reset settling, checked, not forwarded | 26 |
| Never read by the bridge | 2 |
| Driver receipts | 4,070 |
| Applied commands without a gateway decision on record | 0 |
| Applied steps over one rate allowance | 2, both the first after a reset, 6.6 allowances |
| Turns with the fingers apart | 0 |

Every arrival is accounted for: 4,070 receipts + 26 dropped while settling
+ 2 never read = 4,098. The two never read are motion inputs that shared a
turn with a reset. The test asserts this reconciliation, that no command
was clamped by more than a float32 rounding error, that every step over one
allowance is the first after a reset, that no command was folded, and that
every receipt's payload hash equals the gateway's `released` row.

Before this change the same run showed 24 clamps, in two runs of 12 after
each settle. They are gone because the gateway now checks the 12 dropped
joint commands of each episode as the guard does.

Gated against ungated. The same two episodes were run once on
`gated_t0.yaml` and twice on `expert_t0.yaml`, with `joint_state` recorded
(4,010 samples per run):

| Compared | Largest joint difference, first 4.37 s | Whole run |
|---|---|---|
| Gated and ungated | 3.0e-8 rad | 9.9e-4 rad |
| Ungated and ungated | 0 | 9.9e-4 rad |

The simulator is not bit-reproducible on this machine once the gripper
touches the box (4.4 s): two ungated runs then differ by up to 1 mrad, and
the gated run differs from either by the same amount. Before contact the
gated run is within 3e-8 rad of the ungated ones, where
the earlier gateway would have been about 0.1 rad behind for 12 ticks after
the reset. It is not bit-identical there: 404 of the first 438 samples
match exactly, and the rest differ by 4e-15 to 3e-8 rad, starting at 0.03 s,
before the bridge has read any command. I have not found the cause of that
residue; it is not a changed command, because the gateway passed all 4,070
applied commands with a clamp size of zero.

The run does not exercise the rule for a joint and a gripper command in one
turn (100 such turns, none limited), the fingers-apart path, the shutdown
turn or a relaunch. The unit tests do.

## What this does not establish

- The signature check is not a boundary yet. Gateway and driver side run in
  one process, so the driver side only ever sees what the gateway just
  signed and its checks cannot fail in the live path. What enforces the
  limit is that the bridge receives only the gateway's output. The verifier
  is tested at the unit level against tampered, replayed and wrong-epoch
  commands; it becomes a real boundary when the driver side runs in its own
  process.
- The staleness check uses the newest simulation time seen on any input, not
  an independent clock. It does not detect a replayed command inside the
  200 ms window, and one input stamped far in the future makes every later
  command stale (held, so fail-closed).
- A malformed command that the bridge alone rejects loudly (wrong length, a
  gripper value outside [0, 1]) is held or clamped by the gateway instead.
  It shows in the audit file, not as a bridge error.
- The first target applied after a reset can be several rate allowances
  from home, with or without the gateway. The gateway records the step and
  does not limit it. Limiting it needs a change to the pinned bridge or
  guard.
- The gateway's reference equals the guard's after a settle only when the
  bridge reads every command the guard sent, which holds with one command
  per channel per turn, as in the expert graph. If several arrive in one
  settle turn, or the gateway holds one as stale, its reference stays
  behind the guard's and it limits the first applied commands.
- The post-reset countdown is mirrored, not read from the bridge. The unit
  test reproduces the bridge's turn loop by hand around its real classes; a
  change to that loop in the bridge would need the same change in the test.
- The shutdown flag is mirrored from the turn's commit in the same way, and
  has the same caveat.
- With the fingers apart the wrapper, not the bridge, closes the turn for
  `gripper_cmd`. It applies the bridge's checks (commit shape, turn stamp,
  sequence number, environment, nothing after the commit) in its own code.
  The bridge's count of superseded gripper commands is not reported for
  those turns.
- With the fingers apart a gripper command behaves differently from the
  ungated bridge by design: the fingers close on the requested value at the
  rate limit, where the bridge alone would move both there in one step.
- No simulator run exercises the fingers-apart path. It is covered by unit
  tests against the bridge's real turn class.
- A hold is handed to the bridge without a `released` row or a receipt. The
  refusal is on record; the hold value itself is not hashed, except for a
  gripper hold that puts parted fingers back together (`hold_applied`).
- The gateway's own decision rows hash the joint array of its internal
  command. For a gripper command that array is the pre-turn target, so use
  the `released` row's `payload_hash` for what was sent.
- A receipt or a `released` row records what was handed to the bridge. The
  wrapper writes both, so their agreement shows the two code paths agree,
  not what the simulator applied.
- No confinement. A process with the same operating-system privileges as the
  bridge could still reach the simulator. OS-level isolation is issue #353.
- THR-11 (parity across graphs and embodiments) and THR-13 (independent
  review) are open. One graph, one seed, fixed-base Franka, one environment.
- The lease and watchdog paths are not exercised: the simulator holds
  position between commands.
- No agent was in the loop. Whether the current tasks give an agent real
  chances to command something unsafe is a question for the safety report
  (stage 4).
- No hardware.
