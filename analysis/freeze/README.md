# Campaign freeze registry

Content-addressed pre-registrations for the simulation campaigns behind
issues #346 to #352 (SPEC 450, 470, 480, 490, 500, 510). Each directory holds
one `declaration.json` (hypotheses, endpoints, decision rules, exclusions,
instrument set, seed commitment, budgets, integrity gates, artifacts, analysis
scripts, exact commands) and the `freeze-manifest.json` that
`harness freeze build` derived from it: a SHA-256 for every named artifact,
analysis script, and passed-gate record, plus the salted seed commitment.

## Status semantics

`frozen` is reachable only when every integrity gate is `passed` at a retained
record and the manifest carries an explicit timestamp. Every manifest here is
`registered_pending_review`: the gates each spec hands to a human (CON-14
approval, STA-12 independent statistical review, BND-1 candidate amendment)
and the machine gates whose instruments are not built yet are listed under
`pending_gates`. Nothing in this directory authorizes scored collection.

A `pilot` registration (ADR-66) is a distinct campaign identity. Its sessions
run through the unchanged engineering path (`matched_campaign.py run
--purpose engineering`, retained and unscored; the executor still refuses any
scored purpose without CSE-10 gate records) into an output root named by the
pilot campaign id. Pilot records may calibrate the CSE-8 power inputs and
never enter a confirmatory estimate (STA-3); a confirmatory declaration cannot
inherit a pilot's seed commitment.

## Seeds are withheld

Held-out seed values live outside every worktree under
`~/aisle-private/freeze/<campaign>/` (BND-13, CSE-9). Only
`sha256(salt || canonical seeds)` is committed. A host without the private
files checks the manifests with `--allow-withheld-seeds`, which reports the
commitment as `unverified` while still checking every other hash.

## Regenerate and check

```bash
for c in analysis/freeze/*/; do
  uv run harness freeze check --manifest "$c/freeze-manifest.json" --allow-withheld-seeds
done
```

Rebuilding a manifest (`harness freeze build --declaration ... --output ...`)
is only legitimate as a new registration version; drift against an existing
manifest is a refusal, not an update. When a trusted artifact legitimately
moves (a graph fix under CON-7 review, a new registry manifest), the affected
registrations are superseded by a new version whose declaration names the old
campaign id in `superseded` and says why; the old directory is retained as a
drifted record and `tests/unit/test_freeze_registry.py` tolerates drift only
for registrations named that way. v3 of the BND, FLT and SFE registrations
supersede v2 after #475 (turn watchdog) and #492 (monolith-broker manifest);
flt-bank-calibration-v4 supersedes v3 after injector v2 (FLT-8 parity pad and probe);
bnd v4, sfe v4 and flt v5 supersede their predecessors after the SPEC 480 live-graph
manifests (semantic-gateway, goal-adversary) entered the registry;
flt-bank-calibration-v6 supersedes v5 with the artifacts of the v2 round that actually ran;
bnd v6 supersedes v5 after the semantic-gateway manifest gained its sensor-arm inputs.

BND v5 supersedes v4 after the Dora 1.0.1 lockfile upgrade. Its unchanged
salted seed commitment is inherited from the byte-bound v4 manifest because
the original private sources are unavailable on the build host. The added
`seed commitment verification` gate stays pending; this is not a verified
seed commitment or authorization to collect scores. Strict checks still
require those sources. See
[the inheritance decision](../../docs/decisions/ADR-seed-commitment-inheritance.md).

bnd-task-band-calibration-v11 supersedes v10 after the BND-5 perception audit
was regenerated with the hardened auditor on a 32-seed corpus
(`analysis/perception-audit/records/bnd-perception-corpus-03/`); the gate is
recorded as `failed` at that report (22 of 22 strata below the floor), the
disposition stays "not perception-eligible", and the seed commitment is
inherited unverified as before.

cse-causal-study-v17 and cse-causal-study-pilot-v2 supersede v16 and pilot-v1
after the matched executor gained the development protocol v2 bound to
`docs/monolithic/candidates.json` (hashed controller sources changed; seed
commitments inherited, pending gates preserved, pilot design unchanged).

cse-causal-study-v18 to v22 and cse-causal-study-pilot-v3 to pilot-v7 are the
same kind of pending successors, one pair per hashed-source change of the
ADR-66 pilot series (#582 to #586: candidate-routed launches, the T1-L2
monolithic pair, the controller-run held-out evaluation, the assignment ledger
and records producer, the relay's ChatGPT account header). Each inherits its
predecessor's commitment unverified and preserves every pending gate; the
registration a pilot actually runs under is a fresh-seed successor with its own
instrument set.

cse-causal-study-pilot-v8 supersedes pilot-v7 as the registration the ADR-66
pilot runs under: a FRESH private seed commitment (never inherited, BND-13),
the instrument set fixed to candidate `t1-l2-realistic` on the qualified Codex
0.153.4, session success as the controller-run held-out rule (28 of 32 oracle
successes), a sealed balanced assignment plan, and the BND-12 gate recorded as
`failed` at the v11 perception audit (a named limitation, not a blocker).

To make such a pending successor, set `seed_commitment.inherited_from` and
`artifacts.seed_commitment_predecessor` to the same predecessor manifest path,
name its campaign in `superseded`, preserve its seed rules and source paths,
and include a pending `seed commitment verification` machine gate. The normal
`harness freeze build` command validates and hashes that lineage. It rejects
changed seed rules, a missing verification gate, or restored sources whose
digest disagrees. The predecessor itself is retained unchanged.

## Confirmatory protocols

`cse-causal-study-v1` and `fel-fault-evidence-study-v1` also carry a SPEC 400
`protocol.json`, its `power.json`, and the deliberate
`protocol-freeze-refusal.json`. The power inputs are pre-registration
assumptions (control success 0.40, no pilot has run); the frozen sample size
must be re-derived from pilot-only control success under a new protocol id
before any scored session (CSE-8). At the assumed rates the planned 0.25
risk difference needs 49 randomized sessions per arm per stratum.

## What is NOT here

No campaign outcome, treatment effect, physical result, external review, or
DOI. Building a manifest is a hashing step, not evidence.

BND v7 supersedes v6 after the perception-auditor integrity fix (#346). It
preserves the inherited seed commitment and thresholds, retains the old report
as historical evidence, and resets the BND-5 audit gate to pending. A fresh
audit with the hardened implementation is required; v7 is not a protocol freeze.

BND v8 supersedes v7 after finite-xyz and complete-oracle-geometry checks were
added to the scorer. Thresholds, seed lineage, and pending gates are preserved;
the previous declarations and audit records remain historical.
The v8 artifact set also binds the perception CLI and model lock; its report
requires the digest of the verified identity-model lock entry.

CSE v2 supersedes v1 after declared deliverable edits were separated from
treatment drift. It binds preflight and postflight code, retains the original
protocol and seed commitment, and keeps all review, parity, task-band, and
confinement gates pending. Seed verification is also pending; this is not
a study freeze or authorization to collect results.

CSE v5 supersedes v4 for the matched engineering controller, worker preparation,
and retained evidence paths (#519). Its artifact set binds the controller
sources, runtime selection, dependency lock, treatment table, and documentation.
The v4 manifest remains unchanged. V5 inherits its seed commitment and keeps
all review, parity, confinement, and seed-verification gates pending; it does
not authorize study collection or claim the matched controller is complete.

BND v9 supersedes v8 because the shared CLI gained explicit monolithic worker
configuration options for #519. Calibration rules, thresholds, seed commitment,
and pending review/audit gates are unchanged. V8 remains historical evidence.

CSE v6 supersedes v5 after the matched-run providers were corrected to bind the
direct Python framework interpreter under the existing worker executable policy.
V5 remains unchanged. V6 preserves its seed commitment, collection rules and
pending gates; it records implementation drift without authorizing collection.

CSE v7 supersedes v6 for simulator render-call accounting and explicitly binds
the trusted bridge source. V6 remains unchanged. V7 preserves its seed
commitment, collection rules and pending gates; recorded camera work does not
establish total simulator coverage or authorize study collection.

CSE v8 supersedes v7 for internal physics-advance accounting, including the
compilation advance within scene build. V7 remains unchanged. V8 preserves the
seed commitment, collection rules and pending gates; operation-journal coverage
does not establish complete simulator resources or authorize collection.

CSE v9 supersedes v8 for the paired simulation session documentation. V8 remains
unchanged. V9 preserves the seed commitment, collection rules and pending gates;
the engineering tests do not establish complete session admission or authorize
study collection.

CSE v10 supersedes v9 for bounded run-evidence collection and binds the collector
source. V9 remains unchanged. V10 preserves the seed commitment, collection rules
and pending gates; timeout handling does not establish complete resource coverage
or authorize study collection.

CSE v11 supersedes v10 for the v4 Unix-socket capability matrix in the
controller audit and actual Python-only worker profiles (#350). It preserves
the inherited seed commitment, collection rules and all seven pending gates.
The additional socket controls are synthetic engineering evidence; the
registration does not authorize scored collection or attest complete IPC or
independent confinement.

CSE v12 supersedes v11 for authenticated Codex App Server harness requests,
controller-owned responses, and their retained source-to-attempt evidence
(#536; MON-8/MON-12/MON-13). It binds the new adapter and audit sources while
preserving the inherited seed commitment, collection rules and all seven pending
gates. V11 remains unchanged. Engineering fixtures do not establish complete
frontend coverage, independent confinement, or authorization for study collection.

CSE v13 supersedes v12 for durable App Server harness-call reservations and
source-to-attempt reservation auditing (#536; MON-8/MON-12/MON-13). It adds the
dispatch authority and auditor to the controller fingerprint. V12 remains
unchanged; the seed commitment, collection rules and all seven pending gates
are preserved. Covered-call reservations do not establish full frontend coverage
or authorize study collection.

CSE v14 supersedes v13 for the owned Code Mode host and nested dispatch audit
(#536). BND v10 supersedes v9 because the shared lock now includes the RPC runtime.
Both retain the previous seed commitments through byte-bound predecessor
manifests and preserve all pending gates. These remain registrations pending
review, not study freezes or authorization to collect results.

CSE v15 supersedes v14 for the owned Responses provider relay, per-item native
reservations, and provider-to-frontend/controller source auditing (#536). It
binds the complete controller source set and provider documentation while
preserving the inherited seed commitment, collection rules and all seven pending
gates. BND v10 remained current at that point (its declared inputs did not
change); v11 later superseded it after the regenerated audit.
Engineering route tests do not establish complete frontend conformance,
independent confinement, or permission to collect study results.

CSE v23, pilot v9 and BND v14 supersede v22, pilot v8 and BND v13 after
#578 adds public goal/reset/calibration projection to the existing T1-L2
candidate and a pinned public model-cache preparer. These are pending byte
bindings: study design, seed source rules and gate outcomes are preserved,
including the failed BND audit. Pilot v8 remains the historical fresh-seed
registration; pilot v9 inherits its commitment unverified and does not
authorize collection. A pilot run needs a fresh-seed run registration and
execution-context admission for the revised graphs and cache.

CSE v24 and pilot v10 supersede v23 and pilot v9 after #589 adds
session-bound capability audits and refuses the unsupported loopback endpoint
grant. They inherit #578's public-observation and cache source coverage,
commitments and pending gates. Historical registrations remain unchanged.
The inherited seed commitments remain unverified without private sources;
these registrations do not authorize collection or relay-backed confinement.

CSE v25 and pilot v11 supersede v24 and pilot v10 after #590 adds probe-widened
attestation for interpreter-only session policies and validates existing
attestations when a batch resumes. The Unix socket probe uses the audited
netcat executable on macOS. The inherited seed commitments and all pending
gates remain unchanged; these registrations do not authorize collection.

CSE v26 and pilot v12 supersede v25 and pilot v11 after #591 adds a retained
macOS sandbox denial log with start and end controls. A log with missing
reports or unprobed executable names remains incomplete. The inherited seed
commitments and all pending gates remain unchanged; these registrations do not
authorize collection.

BND v15, FLT v7, CSE v27 and pilot v13 supersede v14, v6, v26 and v12 after the
ADR-67/ADR-68 engine seam moved three matched sources: the shared harness CLI,
the rollout runner and the simulator bridge now select the physics engine
behind `AISLE_SIM_ENGINE`. Calibration rules, seed lineages, decision rules and
every pending gate are preserved, and Genesis remains the default and the only
engine behind these campaigns.

BND v16, CSE v28 and pilot v14 supersede v15, v27 and pilot v13 after ADR-70
moved the Nexus and rapier wheels into the lock: `pyproject.toml` and `uv.lock`
gained `dimforge-nexus3d` 0.2.1 and `rapier3d` 0.36.1 in the `sim` extra, and
the CSE pair also binds the revised rollout runner and the regenerated
treatment table. FLT v7 does not bind the lock and stays current. Calibration
rules, seed lineages, decision rules and every pending gate are preserved, and
Genesis remains the default and the only engine behind these campaigns.

CSE v29 and pilot v15 supersede v28 and pilot v14 after ADR-69's exclusive
relay transport changed seven matched sources and added two
(`relay_reservation.py`, `loopback_capability.py`): a TCP-only `loopback`
grant on one pinned port, the relay served from a controller reservation of
that port on every host address with a per-session token, and address-drift
stop checks. Seed commitments are inherited unverified and every pending gate
is preserved, the TRT gate included; these registrations do not authorize
collection.

CSE v30, pilot v16, BND v17, FLT v8 and SFE v5 supersede their predecessors
after ADR-72's palm clearance: `src/aisle/scenes/physics.toml` gained the
franka palm geometry (a frozen-set change, so the CON-7 gate record moved for
BND, FLT and SFE), and the CSE pair also binds the regenerated treatment table
for the `grasp_topdown.py` and `ik_trajectory.py` changes. Seed commitments are
inherited, every pending gate is preserved, and no registration authorizes
collection.

BND v18 supersedes v17 after three SO-101 SPEC vendor-node manifests entered
the registry (`spec-so101`, and the sandbox entries `spec-so101-planner` and
`spec-verb-script`). Only the registry hash and the seed-lineage pointer moved;
the seed commitment is inherited, every pending gate is preserved, and the
registration does not authorize collection.

BND v19 supersedes v18 after the sandbox `p3-task-host` manifest entered the
registry for P3 graph staging (CAP-7, ADR-40). Only the registry hash and the
seed-lineage pointer moved; the seed commitment is inherited, every pending
gate is preserved, and the registration does not authorize collection.

CSE v31 and pilot v17 supersede v30 and pilot v16 after P3's opt-in executor
capture hook changed the shared rollout source and the indexed recovery-input
repair changed generated current-source treatment/expert records. The optional
capture helper is now explicitly bound. Study rules, instrument sets, budgets,
seed commitments, analysis and all pending gates are preserved. These pending
successors do not authorize CSE or P3 collection, establish physical outcomes,
or replace the separate P3 calibration and matched-pilot protocols.

CSE v32 and pilot v18 preserve v31 and pilot v17 after the separate P3
recovery-sequencing repair updates generated current-source treatment/expert
identities. Only source bindings and predecessor lineage move; study rules,
instruments, budgets, seed commitments, analysis and every pending gate remain
unchanged. The completed T4 calibration at `3738fe0` remains historical,
ineligible development evidence. These registrations authorize no new study.

CSE v33 and pilot v19 preserve v32 and pilot v18 after the shared rollout
runner's T4 chain-completion repair. Only the rollout source binding, its
derived treatment-table identity, and predecessor lineage move. Study rules,
instruments, budgets, seed commitments, analysis and every pending gate remain
unchanged. The stopped development
calibration at `389d83c` remains incomplete historical evidence; these records
authorize neither a replacement batch nor study collection.

CSE v34 and pilot v20 preserve v33 and pilot v19 after PR #627's indexed
motion-input guard fix is integrated with the P3 stack. Only the validator
source binding, derived treatment-table identity, the regenerated T1-L2
treatment record (stale against the rollout runner in v33/pilot v19), and
predecessor lineage move. The earlier P3 v31–v33 and pilot v17–v19 records remain unchanged; #627's
parallel proposed v31/pilot v17 identities are replaced by these successors.
Study rules, instruments, budgets, seed commitments, analysis, and every pending
gate remain unchanged. These records authorize no collection or API invocation.

BND v20, CSE v35 and pilot v21, FLT v9, SEM v3 and SFE v6 supersede BND v19,
CSE v34 and pilot v20, FLT v8, SEM v2 and SFE v5 after Unitree G1 right-arm
support (#676) changed the CON-7 frozen set and shared sources: `assets/g1`,
`env/limits.toml`, the `g1_right` scene profile, the kinematics chain, the
budget-guard branch, the embodiment gate in the CLI and the registry manifests
opened to `g1_right`. Only identity, predecessor lineage and the bound bytes
move, including the regenerated treatment tables. Study rules, instruments,
budgets, seed commitments, analysis, commands and every pending gate remain
unchanged. These records authorize no collection or API invocation.

SFE v7 supersedes v6 and SEM v4 supersedes v3 after the owner accepted SPEC 470
and SPEC 480 on 2026-12-08 (CON-14). Acceptance changes each spec's status
line, so only identity, predecessor lineage and the bound spec bytes move. The
CON-14 gate stays pending in both: a registration cannot attest its own
approval, and clearing the last gate of SFE v7 would be a freeze, which is a
separate owner decision. These records authorize no collection.

FLT v10 supersedes v9 after the owner accepted SPEC 450 on 2026-12-09 (CON-14).
Besides identity, lineage and the spec bytes it corrects three gate entries that
still described bank v1: the coverage gate names `commitment-v2.json`, and the
FLT-8 text records that the leakage probe exists and covers file metadata only.
The FLT-4 gate text records that the bank is an unsealed calibration draft held
outside the worktree. The instrument note still says the bytes are sealed:
seed-commitment inheritance forbids changing `instrument_set`, so that wording
is inherited and is not a statement of current state.
No gate changes status and the registration stays unfrozen.

CSE v36 and pilot v22 supersede v35 and pilot v21 after the owner accepted
SPEC 460 on 2026-12-09 (CON-14). The MON-1 treatment tables carry that spec's
hash in the confinement row, so both table records were regenerated. Only
identity, predecessor lineage and the bound treatment tables move. Every
pending gate is unchanged and the records authorize no collection.

CSE v37 and pilot v23 supersede v36 and pilot v22 after issue #519 removed the
unused `validate_common_evidence` helper from the hash-pinned
`src/aisle/harness/monolithic.py`. Only identity, predecessor lineage and that
source binding move. Every pending gate is unchanged, including the
MON-8/MON-12 matched-session acceptance gate, and the records authorize no
collection.

BND v22, CSE v38 and pilot v24 supersede v21, v37 and pilot v23 after the Dora
CLI and Python API moved together from 1.0.1 to 1.2.0. `uv.lock` changed for all
three; the CSE pair also binds `pyproject.toml` and `dora-runtime.json`. Only
identity, predecessor lineage and those bytes move. Every pending gate is
unchanged and the records authorize no collection.

CSE v39 and pilot v25 supersede v38 and pilot v24 after a process-cleanup fix in
`src/aisle/harness/frontend_app_server.py` and `code_mode_runner.py`: on macOS a
refused group signal no longer replaces the recorded session failure. Only
identity, predecessor lineage and those two source bindings move. Every pending
gate is unchanged and the records authorize no collection.

BND v23, CSE v40 and pilot v26 supersede v22, v39 and pilot v25 after the
optional Nexus engine wheel moved from `dimforge-nexus3d` 0.2.1 to 0.3.0 in the
`sim` extra (`pyproject.toml` and `uv.lock`; BND binds the lock only). Genesis
remains the default and the only engine behind these campaigns. Only identity,
predecessor lineage and those bytes move. Every pending gate is unchanged and
the records authorize no collection.

CSE v41 and pilot v27 supersede v40 and pilot v26 after the run-identity fix
that followed the 2026-12-21 repository audit: the rollout client stores a
verdict only for its outstanding goal, and the runner reconciles the stored
records with its plan (`src/aisle/harness/rollout_client.py`,
`src/aisle/harness/rollout.py`). Only identity, predecessor lineage, those
two source hashes and the MON-1 treatment tables (regenerated, since they pin
the runner's hash) move. Every pending gate is unchanged and the records
authorize no collection.

BND v24, CSE v42 and pilot v28 supersede v23, v41 and pilot v27 after the
budget-lifecycle fix that followed the 2026-12-21 repository audit: the runner
reserves the campaign budget only after every refusal that needs no launch
(`src/aisle/harness/rollout.py`), and the CLI reports an unreadable seed range
as JSON (`src/aisle/harness/cli.py`; BND binds the CLI only). Only identity,
predecessor lineage and those source hashes move. Every pending gate is
unchanged and the records authorize no collection.

CSE v43 and pilot v29 supersede v42 and pilot v28 after the recorder delivery
fix for issue #646: the trace recorder's inputs use Dora's `backpressure`
queue policy (`src/aisle/harness/rollout.py`), so a full recorder holds its
producer instead of a row being discarded without a record. Only identity,
predecessor lineage and that source hash move. Every pending gate is unchanged
and the records authorize no collection.

CSE v44 and pilot v30 supersede v43 and pilot v29 after the depth-hole fix for
issue #716: the pose estimate that both arms share no longer uses pixels whose
depth is 0, which SPEC 010 defines as invalid
(`src/aisle/nodes/segmented_pose.py`). Rendered depth has no such pixels. Only
identity, predecessor lineage and the regenerated T1 treatment table move. Every
pending gate is unchanged and the records authorize no collection.

gateway-safety-pilot-v1 is the ADR-75 stage 5 pilot (#682, SPEC 460, purpose
`pilot`), approved by the owner on `docs/gateway-safety-pilot-v1.md`: five sessions,
descriptive only. Its scoring seeds are drawn after each session, so its seed
commitment covers the public development seeds and nothing else. It binds the page,
the runner, the report and the two graphs. Guard, gateway and limits are identified by
the commit each session records.

BND v25 supersedes v24 after three agent-authored manifests entered the registry
(owner approval 2026-12-24): `gated-g1`, `g1-sysid` and `camera-replay`. Only
identity, predecessor lineage and the registry hash move. Every pending gate is
unchanged and the record authorizes no collection.

CSE v45 and pilot v31 supersede v44 and pilot v30 after the token-count fix for issue
#723: `tools/campaign.py` counted a Claude message once per stream row. The declared
budgets are unchanged, but a session now reaches its token ceiling later. Only
identity, predecessor lineage and that source hash move. Every pending gate is
unchanged and the records authorize no collection.

BND v26, CSE v46, pilot v32, FLT v11, SEM v5 and SFE v8 supersede their
predecessors after the guard's start check (BG-6, issue #712): on hardware the
budget-guard passes no arm or gripper command until the arm is measured near home.
The guard, its registry entry, SPEC 080 and the env hash moved. Simulated graphs do
not set the switch. Only identity, predecessor lineage and those bindings move.
Every pending gate is unchanged and the records authorize no collection.

BND v27, CSE v47, pilot v33, FLT v12, SEM v6 and SFE v9 supersede their
predecessors after the finger motion allowance (BG-7, issue #726): the guard and the
actuation gateway limit the fingers over time, whichever command moves them. The
guard, SPEC 080 and the env hash moved. Only identity, predecessor lineage and those
bindings move. Every pending gate is unchanged and the records authorize no
collection.

CSE v48 and pilot v34 supersede v47 and pilot v33 after the takeover hold (issue
#722): `src/aisle/nodes/ik_trajectory.py` can hold the measured pose at the start of
a motion. Only hardware graphs switch it on. The treatment tables carry that file's
hash. Only identity, predecessor lineage and those bindings move. Every pending gate
is unchanged and the records authorize no collection.

CSE v49 and pilot v35 supersede v48 and pilot v34 after the picture age limit (issue
#716): `src/aisle/nodes/l2_pose.py` can skip pictures that are too old. Only hardware
graphs switch it on. The registrations bind the file directly and through the L2
treatment table. Only identity, predecessor lineage and those bindings move. Every
pending gate is unchanged and the records authorize no collection.

BND v28, CSE v50, pilot v36, FLT v13 and SFE v10 supersede their predecessors after
the robot got a friction of its own, below every surface it touches (issue #721). The
scene files and the env hash moved. Only identity, predecessor lineage and those
bindings move. Every pending gate is unchanged and the records authorize no
collection. Runs recorded before this change used a grip friction of 1.0.

BND v29, CSE v51 and pilot v37 supersede BND v28, CSE v50 and pilot v36 after the
driver halt (issue #562, SPEC 560): the validator refuses hardware graphs in which a
halt cannot reach the driver, and the two G1 driver manifests declare the halt ports.
The treatment tables pin the validator's hash and move with it. Only identity,
predecessor lineage and those bindings move. Every pending gate is unchanged and the
records authorize no collection.

BND v30, CSE v52 and pilot v38 supersede BND v29, CSE v51 and pilot v37 after the
operator reset (issue #562, HLT-4): the validator refuses any other producer of
`operator_reset`, `operator-stop` is registered, and the two G1 driver manifests declare
the input. The treatment tables pin the validator's hash and move with it. Only identity,
predecessor lineage and those bindings move. Every pending gate is unchanged and the
records authorize no collection.

BND v31, CSE v53 and pilot v39 supersede BND v30, CSE v52 and pilot v38 after the arming
by the operator (issue #562, HLT-5 to HLT-7): the validator refuses a hardware graph
without the operator's console and any other producer of its messages, and the manifests
of `operator-stop` and the two G1 drivers declare them. The treatment tables pin the
validator's hash and move with it. Only identity, predecessor lineage and those bindings
move. Every pending gate is unchanged and the records authorize no collection.

BND v32 supersedes BND v31 after the halt of the SO-101 driver (issue #562, SPEC 560): the
manifests of `so101-driver` and `operator-stop` declare it. Only identity, predecessor
lineage and the registry binding move. Every pending gate is unchanged and the record
authorizes no collection. The CSE registrations do not bind the registry and stay current.

BND v33, CSE v54 and pilot v40 supersede BND v32, CSE v53 and pilot v39 after the gated
SO-101 driver (issue #562, SPEC 460, SPEC 560 HLT-3): `gated-so101` is registered as an
agent-authored node, and the validator accepts it as a driver that runs the gateway in its
own process. The treatment tables pin the validator's hash and move with it. Only identity,
predecessor lineage and those bindings move. Every pending gate is unchanged and the
records authorize no collection.
