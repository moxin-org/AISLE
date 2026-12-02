# P3 guarded execution capture and evidence parity for the staged graph

Status: offline engineering for #645. **No staged graph, simulator or provider
has been launched.** Capture and parity for the final generated-worker graph
are not yet demonstrated end to end; the last section proposes the bounded run
that would do it. It is a proposal, not an authorization.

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

## Proposed bounded validation scope (needs owner approval)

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

Preparation and closing of a chain exist (`aisle.harness.p3_chain_runner`,
[ADR-p3-chain-runner](decisions/ADR-p3-chain-runner.md)). The launch step does
not: it needs an owner decision on deadlines, because the 300-second host and
link caps cannot cover the 420-second Genesis build budget.
