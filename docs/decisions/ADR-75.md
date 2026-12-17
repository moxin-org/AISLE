# ADR-75 — re-centre on the safety and evidence runtime under agent-written nodes

Status: ACCEPTED 2026-12-14 (owner direction given the same day; agent-drafted).
Tracking issue: #682. Amends the execution order of ADR-66 section 3 and
ADR-71 sections 3 and 4. Touches no frozen path, no spec and no hashed source, and
creates no freeze registration. Every spec or frozen-set change that later
work may need is a separate `spec-change` / `env-change` PR under CON-14 and
CON-7.

## Context

No hypothesis or ablation has been measured since 2026-08-28. The freeze
registry holds 102 registrations and the typed-versus-monolithic study (#347)
has zero sessions. ADR-66 named the problem ("rigorous in the wrong order")
and set a cadence of one measured result every two weeks; the record since
then does not meet it.

A review of the field on 2026-12-10 to 2026-12-14 changed what is worth
measuring first. The review read public sources only and ran no experiment;
its conclusions are judgments.

- Frozen coding agents now write working robot programs through thin
  interfaces. RAX reports large gains from exploration budget with free-form
  Python over MCP tools ([arXiv 2610.22496](https://arxiv.org/abs/2610.22496)).
  OpenRUA reports 99.0% on CaP-Bench with only a ROS 2 terminal and
  documentation ([arXiv 2610.02459](https://arxiv.org/abs/2610.02459)). Both
  are single-session, simulation-heavy results with cross-paper baselines.
- The same sources name what is missing. OpenRUA's authors state that task
  success does not establish safe execution. RAX records collisions and an
  overload stop during real-robot exploration. Open problems listed across
  this literature are independent success detection, unattended reset,
  provenance, sealed evaluation and stale observations.
- Structure that encodes task knowledge (skill graphs, closed vocabularies)
  loses value as models strengthen. A validated boundary between agent and
  robot, structured execution feedback and a safety backend the agent cannot
  edit are kept by every real-hardware system reviewed.
- The public dora node hub grew from 60 to 65 nodes during 2026. In this
  repository 35 of 48 capability manifests say `origin: hub`, two name a hub
  package, and neither package is installed; that gap caused 24 of the 40
  zero-shot failures in H1.

The owner's direction: AISLE stays on dora typed dataflows. A coding agent can
write a dora node for a task, so reuse of hub nodes is not what the project
rests on. The project is to be what its name says: agentic infrastructure for
safe learning and execution.

## Decision

### 1. The working centre

AISLE is the runtime that sits under an agent that writes its own nodes. Its
subject is the part the agent must not be able to write or bypass:

- the SPEC 460 `actuation-gateway` as the only holder of actuation authority;
- the verifier and privately held evaluation outcomes;
- the controller-owned audit stream and typed execution records;
- the budget guard and reset service.

The agent keeps the freedom it already has to write node bodies in Python
inside typed nodes. Typed dataflow stays as the form of the system. The claim
that a typed graph raises per-episode task success over free-form scripts is
no longer the headline; it stays `unrun` in `docs/claim-evidence.yaml` and is
not pursued first.

### 2. Work order

1. This ADR and tracking issue #682.
2. Put the `actuation-gateway` into a live dataflow. The fixture result (18 of
   18 catalogued attacks blocked in one process, fake driver) stays what it
   is; the new work is a gateway node, a gated bridge wrapper and
   `graphs/gated_*.yaml`, added beside the frozen and hash-pinned files and
   not in place of them.
3. Agent-written nodes: a node template and a manifest generator with
   validator coverage, so a new node does not need a hand-written manifest.
4. A safety report per session: unsafe commands attempted and blocked,
   wrong-object deliveries, task success and token cost, read from the
   gateway audit stream and rollout results. One rehearsal with a local
   model, labelled unmeasured.
5. Owner authorisation, then the first measured sessions under the ADR-66
   pilot tier.
6. After a measured safety result exists: a multi-round loop in which the
   agent improves from its own typed rollout records, with a
   relevant-versus-irrelevant record control.

### 3. Paused

Paused means no new work and no deletion. Each item resumes only by a dated
owner note on #682.

- New registrations for the typed-versus-monolithic study and its pilot
  (#347). The existing registrations stay as registered, unfrozen records.
- Stages P4 to P6 of the execution-history track (#642). The P3 tooling stays
  and is reused by step 6.
- The sealed fault bank and sham-control apparatus of SPEC 510. The two-arm
  idea is kept for step 6.
- The front-end authority and MCP integrity chain for confirmatory
  confinement.
- Reuse of dora hub nodes as a project claim, until one hub node runs in a
  measured graph.
- A middleware comparison against ROS 2. Considered during the review and
  declined by the owner.

The hardware order of ADR-71 is unchanged. Hardware work does not take the
place of step 5.

### 4. Stop conditions

- No measured session by 2027-01-08: the process, not the idea, is the binding
  constraint. Infrastructure PRs stop, as ADR-66 already requires, and the
  owner decides whether to continue.
- Agents almost never attempt an unsafe command in simulation: the gateway
  has nothing to show there. The safety case then needs adversarial sessions
  or hardware before any claim.
- The gateway costs a large share of task success: the design is reworked
  before step 6.

Thresholds for the second and third conditions are fixed in the pilot
declaration before the first session, not in this ADR.

## Consequences

- Steps 2 to 4 are engineering with no provider call, no measured collection
  and no GPU or hardware work.
- If step 2 cannot be done without editing a frozen or hash-pinned file, it
  stops and goes to the owner as an `env-change` or successor-registration
  decision.
- The scoped actuation statement of THR-14 is unchanged. A gateway running in
  a simulated dataflow is development evidence; confinement parity (THR-11),
  the THR-13 review record and every hardware item stay open.
- Nothing here is a measured result, and no claim in
  `docs/claim-evidence.yaml` changes status.
