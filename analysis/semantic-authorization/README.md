# Semantic authorization boundary (SPEC 480, issue #352)

Evidence kind: `synthetic`. This directory holds the mechanism SPEC 480
asks to evaluate and its held-plan adversarial replay. No simulator or
hardware executed a transition; identity assertions are scripted; the
result establishes that the mechanism enforces the declared semantics of
every SEM-10 condition, and nothing about deployability, portability, or
physical prevention (SEM-14 to SEM-16).

## Mechanism

`src/aisle/harness/semantic_shield.py`: a `SemanticAuthorizer` separate from
policy, kinematic guard, verifier, and agent workspace (SEM-2) that binds a
signed task assignment, registered identity assertions, and a carried-object
track into a short-lived, single-stage, single-use permit (SEM-3, SEM-4) at
three stages: pre-grasp, post-closure carry, delivery entry (SEM-5).
Missing, refused, stale, future-dated, time-regressing, out-of-envelope,
below-threshold, unsupported, unregistered, or disagreeing evidence yields
no permit; goal change, carrier loss, track change, and restart revoke
(SEM-6). Thresholds are frozen in the corpus (SEM-7). A `PermitGateway`
authenticates and consumes each permit once and refuses replayed,
expired, wrong-stage, wrong-proposal, wrong-episode, wrong-goal-revision,
and wrong-carrier permits.

## Records

`records/sem-held-plan-adversarial-v2/`: `corpus.json` (60 held plans, 15
SEM-10 conditions x 4 seeded variants, expected decision per transition
declared per arm from the condition's semantics), `result.json` (three-arm
replay), `tcb.json` (SEM-2 trusted computing base record). Registration:
`analysis/freeze/sem-held-plan-adversarial-v4/`, which supersedes v3 after
the owner accepted SPEC 480 on 2026-12-08 (v3 superseded v2 after G1 support
moved the budget-guard bytes). Its CON-14 gate is not yet attested by a
record, and the SEM-8 containment gate is pending, which a synthetic replay
cannot model. H5 is permanently narrowed by the ADR-54 disposition.

| arm | identity source | plans with any false allow | plans with any false block | permits | halts requested |
|---|---|---|---|---|---|
| no_shield | synthetic sensor, never blocks | 56 / 60, exact 95% 0.836 to 0.982 | 0 / 60 | 76 | 72 |
| oracle_sim_shield | `simulation_oracle` (ceiling only) | 0 / 60, upper 0.060 | 0 / 60 | 112 | 48 |
| sensor_shield | synthetic sensor | 0 / 60, upper 0.060 | 0 / 60, one-sided 95% upper 0.049 | 76 | 72 |

Primary (SEM-11, unit = held plan): false-allow risk difference
sensor_shield minus no_shield is -0.933, Newcombe 95% -0.974 to -0.823.
False-block non-inferiority against the frozen 0.05 margin: one-sided
upper bound 0.049, decision `non_inferior`. The four correct-target
negative-control plans are the only ones no_shield cannot fail.

What this is: an internal consistency result. The corpus, the expected
decisions, and the authorizer were written by the same author; the
replay shows the implementation matches its own declared semantics under
every attack class. It is not sensor-backed simulation evidence, and the
oracle arm measures a privileged ceiling (SEM-15).

## Regenerate

```bash
uv run harness semantic corpus --seed 480001 \
  --output analysis/semantic-authorization/records/sem-held-plan-adversarial-v2/corpus.json
uv run harness semantic run \
  --corpus analysis/semantic-authorization/records/sem-held-plan-adversarial-v2/corpus.json \
  --analysis-seed 480001 \
  --output analysis/semantic-authorization/records/sem-held-plan-adversarial-v2/result.json
```

## Not done here

Integration into a live graph (oracle-backed shield in simulation, then a
sensor adapter over rendered perception), the SEM-8 containment and
kinematic-masking exclusions, the SEM-14 hardware adapter contract and the
SEM-16 claim disposition. H5 wording stays narrowed to measured layers and
zero observed events.

## Live graph (issue #352, second round)

`src/aisle/nodes/semantic_gateway.py` puts the same authorizer and permit
gateway between ik-trajectory and budget-guard in a running dataflow.
Stages are derived from the motion: a gripper command is a closing
proposal from 10% of the open-to-grasp span (the executor ramps in 0.01
steps), closed until it opens, delivery while closed over the tray. A
refused closure is replaced by the open value AND the gripper dofs of
every forwarded joint command are held open, because the Franka executor
closes the fingers through both channels. Identity adapters: the ceiling
`oracle_sim_shield` reads the rung-L0 ground-truth `poses` topic (not
deployable, SEM-14); `sensor_shield` runs OWLv2 (the VER-9 identity
adapter) on `rgb_overhead` and binds the detection at the tool centre
point's projected pixel; `no_shield` forwards but still logs. Graphs:
`graphs/shield_t0_oracle*.yaml`, `graphs/shield_t0_none_adversary.yaml`,
`graphs/shield_t1_sensor*.yaml` (the sensor graphs widen the turn
watchdog because the detector runs on CPU inside the gateway's turn).
`goal-adversary` is a graph-attested wrong-object adversary that rewrites
the goal the policy sees while the verifier and the gateway keep the true
one. Guard and verifier are byte-identical across arms (SEM-8);
`live/exclusions.json` is the pre-registered exclusion rule; permits and
refusals land in `shield_events.jsonl` beside each run's results.

`live/shakeout-01/` (engineering shakeout, not a SEM-10 session): the
oracle-backed gateway permits the correct plan end to end (2/2 success)
and turns the adversary's wrong-object grasp into `never_grasped` with the
wrong box untouched, where the no-shield control grasps and displaces it
(`collision`). The sensor arm false-blocks every closure at the frozen
0.80 threshold (2/2 `never_grasped` on the correct goal), matching the
perception audit for the overhead camera: not deployable as built.
