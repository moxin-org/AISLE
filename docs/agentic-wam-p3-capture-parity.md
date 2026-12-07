# P3 guarded execution capture and evidence parity for the staged graph

Status: engineering for #645. The bounded validation the owner approved on
2026-12-03 was run that day on the staged graph with Genesis and the mock
worker; its results are in the last section. **No provider has been called and
nothing here is a measured session.**

## What is established offline

**Guard traversal from evidence.** `aisle.harness.p3_guard_traversal` takes a
journal already checked by `verify_capture` and reads every row of the raw
guard streams in the same trace directory. It reports
`guard_traversal_verified` only when all of these hold:

- at least one command was emitted and forwarded;
- every retained guard motion row, by identity, is the forward of a captured
  fixed-library command (no unattributed guard motion), and every forward in
  the journal is a row of those streams;
- no command was forwarded twice;
- the caller passes a validator report with `ok: true` and no
  `MOTION_UNGATED` error.

The static report is supplied by the caller and is not re-derived here: the
caller is responsible for passing the report retained for the graph that was
launched (for a staged run, the stage's `validation.json`; the instrumentation
adds a recorder and changes no participant or motion edge). One trace directory
is examined per call; relaunch directories need one call each.

A command the guard never forwarded is counted as withheld. It does not fail
traversal, and it is never delivery. `physical_completion` is always
`"unknown"`: forwarding is not measured movement.

**The staged graph composes with capture.** Applying the existing rollout
instrumentation to the staged `p3-task-host` graph binds capture to
`ik-trajectory` only, adds only the trace recorder, and changes no participant
or motion edge. The recorder retains the host's public topics and both guard
outputs.

**Policy projection admits the host.** `tools/p3_evidence.py` now lists
`p3-task-host` with the same four public topics as `task-state-machine`.
Before this, an export from a staged run would have silently dropped them.
The projection contains no arm: both arms can read the same streams, and
verifier and rollout-client streams are recorded for the controller but never
projected.

## Retained development evidence, re-read

`tools/p3_guard_traversal_audit.py` applies the check read-only to retained
run directories and prints one JSON report. On the closed qualification archive
(`runs/aw0-p3-display-recovery-retention-44118c9f3362`, instrument
`44118c9f33620f0c070a423d6aed6ab4019a1e7e`, local and not in the repository):

```sh
uv run python tools/p3_guard_traversal_audit.py \
  runs/aw0-p3-display-recovery-retention-44118c9f3362/runs/*
```

All 12 chains are evidence-consistent: every emitted command has exactly one
guard-forwarded row and no guard row is unattributed (52,475 commands, 0
withheld, 0 duplicated, 0 unattributed). The tool reports **no** chain as
traversal-verified, because no static report was supplied: the retained graphs
are instrumented launch graphs and are not re-validated against today's tree.

This is development evidence for the `task-state-machine` graph. It is not a
measured P3 session and not evidence for the staged host graph. The batch was
not rerun or replaced.

## What remains open

| #645 criterion | State |
| --- | --- |
| Invocation lifecycle with identities | Exists for proposal, acceptance, rejection, start, emitted commands, return, interruption (reset only) and cancellation. No in-execution failure event; guard violations are not tied into the lifecycle. |
| Commands, guard targets, measured state, synchronized observations | Proposal → command → guard row is bound. The joint state held at emission is bound. Post-forward measured state and camera frames are retained but not bound to invocations. |
| Partial execution then recovery, from evidence | Checker exists (`audit_chain`). The closed qualification reports 8 reconstructable recovery sequences across 12 chains on the `task-state-machine` graph; the two earlier calibration reports in `analysis/aw0_p3/` recorded 0. None is from the staged graph. |
| Stale, reset, mismatched, duplicate events | Covered for capture and goal chains. A goal change during execution other than by reset is untested. |
| Arm parity and no private leak | Holds for the static bundle and the projection. Lifecycle timing as a side channel is not addressed in code. |
| Replayable traces and receipts | Exist offline. |
| All of the above on the final generated-worker graph | **Not demonstrated.** Nothing launches a staged graph. |

Oracle segmentation at L1 remains explicitly allowed by the existing policy
projection (`seg_overhead`); that is an existing design choice, not changed
here.

## Bounded validation scope (approved by the owner on 2026-12-03)

Purpose: show capture, guard traversal and arm parity on the staged
`p3-task-host` graph with real physics, through the #644 shutdown path.

- Engine and task: Genesis, T4 increment two, L1, franka; the pinned baseline.
- Participant: the existing deterministic mock worker, once per arm. No
  provider, no generated code, no model.
- Seeds: two development seeds not used by the closed batch, one uncorrected
  and one corrected (recovery) chain, so four chains in total.
- Limits: one attempt per chain, no replacement of unfavourable outcomes,
  every chain retained including failures and exclusions.
- Outputs: raw traces, capture journal, guard-traversal summary, policy bundle
  per arm, private chain outcome, phase timings.
- Pass condition: instrument behaviour only (capture verifies, traversal
  verified, projections identical across arms, shutdown is
  `cleanup_acknowledged`). Task success is recorded and is not a pass
  condition.
- Not included: measured sessions, calibration, any spend, any change to the
  frozen set or specs.

Preparation, launch and closing of a chain exist (`aisle.harness.p3_chain_runner`,
`tools/p3_chain_run.py`, [ADR-p3-chain-launch](decisions/ADR-p3-chain-launch.md)).
The owner approved this scope on 2026-12-03.

## Bounded validation results (2026-12-03)

Two batches were run with `tools/p3_chain_run.py`, each of the same four
chains: seed 400 (corrected, with a recovery goal) and seed 401 (uncorrected),
once per arm, evidence bundle from the retained seed-300 qualification chain.
Both batches are retained under `runs/` (not in git):

- `runs/p3-bounded-validation-2f2b3fa`: first run.
- `runs/p3-bounded-validation-a06e283`: the same chains after one launcher
  fix. This is a rerun after an infrastructure defect, not a replacement of
  outcomes; the first batch's instrument results were the same.

**The launcher defect.** The first launcher waited for the `dora run` process to
exit before ending the acceptance phase. The guard and the recorder outlive
every participant, so the process never exits by itself; all four chains ran
out the 90 second window and were classified `infrastructure_exclusion`
(`deadline:acceptance_s`). The launcher now ends acceptance when the private
verdicts are complete and stops the graph as the normal end
(ADR-p3-chain-launch). In the second batch all four chains classify `success`.

**Instrument behaviour, identical in both batches, all four chains:**

| Check | Result |
|---|---|
| Worker completed under confinement | yes |
| Execution capture verifies | yes |
| Guard traversal verified from the chain's own capture and stage validation | yes: 5,216 commands emitted and forwarded on seed 400, 2,069 on seed 401; none unattributed, none duplicated, none withheld |
| Policy bundle exported from the chain's own traces | yes |
| Public task responses identical across arms | yes: 69 responses on seed 400, 27 on seed 401 |
| Host end | `coordinator_closed` on every chain |
| Provider calls, measured sessions | 0, 0 |

**Two results differ from what the scope above asked for:**

- The scope named `cleanup_acknowledged` as the shutdown. Every chain ended
  `coordinator_closed`: the coordinator closed the turn input before the
  cleanup marker's turn reached the host. Both are normal ends
  (ADR-p3-chain-shutdown, decision 1). `cleanup_acknowledged` has not been
  observed on the real graph.
- The exported policy bundles are not byte-identical across arms. They have the
  same artifacts, row counts, sequence numbers and simulated timestamps, and
  the numeric payloads differ in the last bits of 32-bit floats once motion
  starts (first difference around row 226 of 2,038 in `joint_state` on seed
  401). That is run-to-run variation of the simulator on this machine, present
  between any two launches, not a difference between the arms. A matched pilot
  must therefore give both arms one retained bundle, as these chains did, and
  never one bundle per arm from separate launches.

**Recorded, not pass conditions:** every private verdict was success (seed 400:
delivery at 20.63 simulated seconds, recovery at 30.10; seed 401: delivery at
20.33). Phase timing in the second batch: startup 22 to 44 seconds, active 51
to 121 seconds, cleanup under 2 seconds, against bounds of 480 and 300.

Not shown by this run: anything with a generated worker or a model, a failing
or timed-out chain on the real graph, and a cold simulator start.
