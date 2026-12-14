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

1. The gateway validates shape, finiteness and the simulation time stamp, and
   clamps with the same functions `budget-guard` uses (THR-5).
2. It writes its decision to `actuation-audit.jsonl` beside the run's results.
   If the record cannot be written, no command is released (THR-8).
3. It signs the command with the epoch-bound capability. The driver side
   checks signature, environment, epoch, payload and sequence number (THR-4,
   THR-6) and writes a receipt to `actuation-receipts.jsonl`. If the receipt
   cannot be written the command is not applied and the session stops.
4. A refused command is replaced by the last admitted one, never dropped: the
   bridge closes each turn by counting commands, and holding position is the
   fail-closed outcome (THR-7). A base command has no gateway channel and is
   applied as zero.
5. A reset clears the held command, re-references the clamp to home and is
   recorded in the receipts file.

The bridge refuses to start with a mobile base or with more than one
environment: the gateway has no base channel and keeps one rate reference.

## Development check

`tests/graph/test_gated_graph.py`, Genesis, seed 3, ibuprofen, two episodes,
run locally on 2026-12-14:

| Item | Result |
|---|---|
| Episodes | 2 of 2 success |
| Commands passed unchanged | 4,095 |
| Commands clamped | 3 |
| Commands refused or held | 0 |
| Applied commands without a gateway decision on record | 0 |

All three clamps fall within 0.07 s of simulation time after a recorded
reset: a command computed before the reset arrives after it and is limited to
one legal step from home. Inside an episode the gateway changed no guard
output. The test allows real clamps only within 0.5 s after a recorded reset.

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
- The guard re-references its clamp on `reset_done`; the gateway does so on
  the bridge's `reset` input, which comes earlier. Commands between the two
  are limited against different origins. In a graph that drops messages the
  two references could also drift inside an episode; the lockstep T0 graph
  does not drop.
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
