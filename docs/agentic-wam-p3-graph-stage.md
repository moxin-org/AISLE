# P3 source-bound graph staging

`aisle.harness.p3_graph_stage` prepares the participant graph for one P3
session offline. It starts no worker, graph, simulator or provider, and its
report always carries `runtime_admitted: false`, `guard_traversal_verified:
false` and zero measured sessions and provider calls. Runtime admission needs
private chain completion (#644) and actual guarded-execution capture (#645).
See the [decision record](decisions/ADR-p3-graph-stage.md).

## What is staged

The stage transforms exactly one pinned baseline, `graphs/expert_t4_inc2.yaml`
(SHA-256 `d2e002cd…d4a7`); any other bytes are refused. `task-state-machine`
becomes `p3-task-host`, the trusted public host from the
[private host](agentic-wam-p3-private-host.md):

- inputs: `human_msg`, `plan_done`, `violation` and the `turn` clock, plus a
  new `reset_done` edge from `reset`. The baseline's `tick` and
  `episode_result` inputs are removed.
- outputs: `robot_msg`, `target_request`, `return_request`,
  `episode_feedback`, `turn_done`.
- environment: replaced, not merged. The baseline node's `AISLE_MAX_RETRIES`
  does not apply to the host; request limits are the task boundary's.

Two mechanical rewrites touch the other nodes: every node `path` becomes an
absolute path under the repository, and `turn-barrier` reads the staged turn
plan. No other node, edge or `budget-guard` motion route changes.

The staged graph carries no arm. A `history` and a `trace` session stage the
same graph, turn plan and source inventory; only the stage directory and the
host configuration digest differ. The arms differ in the worker's evidence
interface, which is outside this graph.

## Stage and verify

```sh
uv run python -m aisle.harness.p3_graph_stage \
  --config /private/controller/host.json --config-sha256 <sha256> \
  --out /private/controller/stage
uv run python -m aisle.harness.p3_graph_stage \
  --verify /private/controller/stage --report-sha256 <report_sha256>
```

Both print one JSON object and exit 0 only when `ok` is true (CON-8); invalid
arguments are reported the same way. The host configuration must be a `0600`
file owned by the caller, and its socket and receipt paths must lie outside the
stage. Staging creates a new `0700` directory with `0600` files under an
existing parent, and refuses an existing directory or a non-canonical path. A
graph that fails validation, or a write that fails part-way, leaves no stage
directory:

| File | Content |
| --- | --- |
| `baseline.yaml` | the pinned baseline bytes |
| `host-config.json` | the exact host configuration (contains the private token) |
| `graph.yaml` | the composed graph |
| `turn-plan.json` | the compiled turn plan |
| `validation.json` | the ordinary validator's report on `graph.yaml` |
| `source-hashes.json` | hashes of the trusted repository inventory |
| `report.json` | artifact digests, candidate binding and limitations |

The controller keeps `report_sha256` from the stage output. Verification
recomputes everything from current source and refuses a changed, missing,
extra, aliased or non-private artifact, a changed baseline, host adapter,
manifest, schema, `env/` limit, lock file or any `src/aisle` Python file, and
a graph that no longer validates.

`validation.json` records whether, and at which version, the validator's
pip-sourced distributions are installed, so the stage is also bound to the
Python environment: verifying after that installed state changes fails closed. Verification is a check, not a lock. Files are read again
at launch, so the launcher must verify immediately before starting and keep
the stage private in between.

## Reviewed boundary

- **Participant inputs.** The host reads only the public vocabulary above.
  `episode_goal` and `oracle_state` edges are refused by the validator's
  dedicated rules. An `episode_result` edge is refused because the
  `p3-task-host` manifest declares no such input; that manifest is part of
  the hashed inventory.
- **Motion authority.** Simulator commands still come only from
  `budget-guard`; a direct route is `MOTION_UNGATED`. Static topology is not
  proof that executed motion traversed the guard.
- **Dependencies.** A node without a manifest, an input without a producer, a
  duplicate node or a node whose path differs from its manifest fails
  validation before any launch.
- **Source inventory.** `source-hashes.json` is a controller-private receipt
  of hashes. It grants the worker nothing and contains no source text. It
  covers repository files only; installed distributions, native libraries and
  simulator assets belong to the runtime/environment admission gate.
- **Worker surface.** The stage directory holds the private token and must
  stay outside every worker-visible root. The stage does not know those roots;
  the launcher that binds them must enforce this. The worker's edit and
  action authority is defined by the
  [task-worker interface](agentic-wam-p3-task-worker.md), not here: no
  repository access, scorer source, private acceptance material or peer data.
