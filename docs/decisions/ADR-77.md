# ADR-77 — the driver stops the arm, alone, and a hold is not a release

Status: PROPOSED 2026-12-28 (agent-drafted at the owner's direction; accepted if the
owner merges the `spec-change` PR that carries it). Issue #562. Adds SPEC
560 and HWP-21 to HWP-23 in SPEC 520; no code.

## Why now

The issue was put off on 2026-09-10 until SPEC 460 was accepted or hardware was near.
SPEC 460 was accepted on 2026-12-09, and its gateway now runs in front of the G1
driver, so a halt has a producer.

Four specs ask for a stop (THR-7, SEM-6, HWP-10, SPEC 470) and none says what it is.
The G1 driver has only one: on an expired lease, a stale robot state, a wrong station
or a command that runs away it ramps the arm's weight to zero. That hands the arm back
to Unitree's controller. What the arm then does, with a box in the hand, is not ours
to decide and has not been measured. It is the right end for a dead process. It is
not a controlled halt.

## Decision

1. **The driver carries out the halt alone.** The issue proposed that every motion
   node declares a bound and consumes `halt`. Agents write those nodes (ADR-75), so
   a stop must not need them. That removes the manifest field, the per-node bounds and
   the graph-wide maximum: there is one bound, the driver's.
2. **One kind of halt: come to rest, then hold.** `retract` is dropped, because it
   moves a loaded gripper through a scene that has just gone wrong. `decelerate` is
   how the arm comes to rest, not a separate choice.
3. **Hold and release are different outcomes** and are reported as such. A release
   never counts as a hold.
4. **Rest is measured.** `halt_done` carries the time the joints were seen to stop.
5. **A halt ends the episode** (ADR-64). Nothing resumes it.

This answers the issue's open questions: 1, no `retract`; 2, ADR-64; 3, one bound per
driver, so a failed drill points at the driver.

## What the owner should check

- **Holding needs power.** If the arm presses on something when it halts, it keeps
  pressing, up to the driver's 9 Nm lead limit. The alternative is to release, which
  drops or swings the load. The draft chooses to hold; the physical emergency stop
  stays the way to cut torque, and stays outside AISLE.
- A `halt` that cannot be parsed also stops the arm.
- The pinned bound has no value yet. It can only come from the station.

## SPEC 470 is not edited

ADR-64 wants the halt id in the SFE-2 list. That file's bytes are pinned by the
registered held-command study (`sfe-held-command-ablation-v9`), and a text change alone
is not worth a successor. HLT-2 states the duty; the SFE-2 list follows when the ledger
code changes.

## Not decided

The operator's stop node and its input device; whether the guard should halt after
repeated violations; the bound itself.

## After acceptance

Driver halt with loopback fixtures (HWP-23), the gateway as producer, the validator
rule with bad-corpus graphs, the G1 station manifest field. The PR that does this
removes the six waivers in `tools/trace_waivers.toml`.
