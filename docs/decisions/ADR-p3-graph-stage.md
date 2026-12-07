# ADR-p3-graph-stage — Source-bound offline staging of the P3 participant graph

Status: implementation decision; runtime and measured P3 admission remain pending.

The P3 participant graph is derived, not authored: `p3_graph_stage` accepts
only the qualified `graphs/expert_t4_inc2.yaml` by SHA-256 and substitutes the
trusted `p3-task-host` for `task-state-machine`. Deriving from a pinned
baseline keeps the frozen graph unedited (CON-7), keeps the guard and oracle
routes identical to the qualified topology, and makes the result reproducible
(CON-5). The ordinary validator still decides whether the composed graph is
admissible (VAL-1/2/5/6); the stage adds no validation rule of its own.

`p3-task-host` is registered as a decision-class, `origin: agent-authored`,
`trust_tier: sandbox` manifest with `eval: null`, the CAP-7 sandbox exception
(ADR-40, resolved for the completeness gate in #638/#641). It admits the id
for validation only. It is not a library skill and carries no competence
claim. Because the registry bytes moved, `bnd-task-band-calibration-v19`
supersedes v18 as a pending successor (inherited seed commitment, unchanged
gates, no collection authorization), following the SO-101 precedent; that
freeze-registry addition needs owner review (CON-7).

Excluding private verdicts from the host relies on that manifest declaring no
`episode_result` input, since the baseline task node legitimately consumes it
and the validator has no verdict-specific rule. The manifest is therefore in
the hashed source inventory, and a test pins the refusal.

The stage retains a private receipt and a separate verification step, rather
than launching. The controller keeps the report digest outside participant
authority and re-verifies immediately before any later launch. The source
inventory hashes every `src/aisle` Python file instead of a computed import
closure: a conservative over-approximation cannot miss a helper import. It is
a controller-side drift check, never a worker grant.

Not decided here: runtime/environment admission, private chain shutdown
(#644), actual guard-traversal capture (#645) and session protocol (#646).
