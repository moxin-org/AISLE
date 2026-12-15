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
   A joint command that would place the fingers of one gripper differently
   (by more than 1e-6 of the gripper range) is held as malformed.
3. It writes its decision to the audit file, then a `released` row with a
   hash over the channel and the value handed to the bridge. If any of these
   rows or the gateway's own receipt cannot be written, the command is not
   released, and no later one is (THR-7, THR-8).
4. It signs the command with the epoch-bound capability, together with the
   channel it authorised. The driver side checks signature, channel,
   environment, epoch, payload and sequence number (THR-4, THR-6) and writes
   a receipt to `actuation-receipts.jsonl` with the same hash, computed
   from the value it admits. If the receipt cannot be written the command is
   not applied and the session stops.
5. A refused command is replaced by the last committed target, never
   dropped: the bridge closes each turn by counting commands, and holding
   position is the fail-closed outcome (THR-7). Joints and gripper share one
   committed target, so a held joint command keeps the fingers where the
   last admitted gripper command put them. The bridge applies a gripper
   value to every finger joint, so a gripper hold repeats the committed
   target only when the fingers are a pair; step 2 keeps them one. A base
   command has no gateway channel and is applied as zero.
6. When the bridge executes a reset, the gateway clears the committed
   target, re-references the clamp to home, records the reset in the
   receipts file and starts the same 20-tick countdown the bridge runs.
   Commands the bridge reads during the countdown are given the home hold,
   are not signed, and are recorded as `not_forwarded` (`reset_settling`).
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

The bridge refuses to start with a mobile base, with more than one
environment, without lockstep, with an embodiment profile that has no home
pose, or with finger joints whose limits differ: the gateway has no base
channel, keeps one rate reference, takes its decision where the lockstep
bridge reads, mirrors a settle the bridge only runs when there is a home
pose, and relies on equal finger requests being limited equally.

The settle countdown is a mirror of the bridge's, advanced by the bridge's
own `sim_turn` output. The bridge is hash-pinned and exposes no hook at the
point where it drops or applies a command, so the mirror is the closest
available observation; if the two ever disagreed the wrapper would give the
bridge the home hold, which is the safe side. A unit test runs the mirror
beside the bridge's own `BridgeTurn` and `ResetQuarantine` classes.

## Development check

`tests/graph/test_gated_graph.py`, Genesis, seed 3, ibuprofen, two episodes,
run locally on 2026-12-15 after the second round of review fixes:

| Item | Result |
|---|---|
| Episodes | 2 of 2 success |
| Requests that arrived | 4,098 |
| Commands passed unchanged | 4,046 |
| Commands clamped | 24 |
| Commands refused or held | 0 |
| Read by the bridge during reset settling, not forwarded | 26 |
| Never read by the bridge | 2 |
| Driver receipts | 4,070 |
| Applied commands without a gateway decision on record | 0 |

Every arrival is accounted for: 4,070 receipts + 26 dropped while settling
+ 2 never read = 4,098. The two never read are motion inputs that shared a
turn with a reset; the last of them is closed out when the bridge stops. The
test asserts this reconciliation.

All 24 clamps come in two runs of 12, in the first 0.12 s after each
episode's settle ends (0.20 to 0.31 s and 20.25 to 20.36 s of simulation
time). The cause is in the graph, not in the expert: the executor starts
streaming the new episode's plan while the bridge is still dropping
commands, and `budget-guard`, which cannot see the drops, advances its own
rate reference by about 0.13 rad. The first command the simulator would
receive is therefore about 12 legal steps from home. The gateway limits it
to one step and catches up over the next 12 ticks; both episodes still
succeed. Before the review fixes the gateway advanced its reference on
dropped commands too, saw 3 clamps, and let that jump through. Inside an
episode the gateway changed no guard output. The test allows real clamps
only within 0.5 s after a recorded reset.

The totals are the same as in the run of 2026-12-14, before the second
round. In 100 turns the bridge applied a joint command and a gripper command
before one step. Limiting both against the pre-turn target changed neither
there, so the expert does not move the fingers on both channels by more
than one allowance; the run does not exercise that rule, the unit tests do.
No joint command separated the fingers, no command arrived on the shutdown
turn, and there was one launch. The test also checks that every receipt's
payload hash equals the gateway's `released` row for the same command.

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
- The guard and the gateway keep separate rate references. The guard
  advances its own on every command it emits; the gateway advances only on
  commands the bridge forwards. After a reset they differ until the gateway
  catches up (see the development check). The expert run's two-episode
  result with the gateway therefore differs, in those ticks, from the same
  graph without it.
- The post-reset countdown is mirrored, not read from the bridge. The unit
  test reproduces the bridge's turn loop by hand around its real classes; a
  change to that loop in the bridge would need the same change in the test.
- The shutdown flag is mirrored from the turn's commit in the same way, and
  has the same caveat.
- A joint command that moves the two fingers of a gripper to different
  positions is held, although the bridge alone would apply it. The bridge
  gives the wrapper no way to hold such a pair still on the gripper channel.
- A hold is handed to the bridge without a `released` row or a receipt. The
  refusal is on record; the hold value itself is not hashed.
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
