# ADR-p3-chain-runner — Prepare and close a P3 chain; the launch step is separate

Status: implementation decision. No staged graph, simulator or provider has
been launched. The launch step is not implemented.

`aisle.harness.p3_chain_runner` gives the controller two of the three steps a
chain needs:

- **`prepare_chain`** creates a private 0700 work tree, a fresh host token, the
  0600 host config, a verified stage (`stage_graph` then `verify_stage`), and a
  launch graph with execution capture bound to `ik-trajectory` only. It returns
  the paths a launcher needs, the worker-hidden roots, and cleanup patterns
  derived from the graph's own node programs, to be used with the run
  directory as the process working directory that scopes them. It launches nothing and reports
  `launched: false`, `runtime_admitted: false`.
- **`close_chain`** builds the private outcome from what is on disk: the three
  receipts (`load_chain`), the rollout client's private verdict rows, the phase
  timing, and a guard-traversal summary from the chain's own capture and stage
  validation. It writes `outcome.json` (0600) in the work tree.
- **`PhaseTimer`** measures `startup_s`, `active_s`, `acceptance_s` and
  `cleanup_s` separately and in order (ADR-p3-chain-shutdown D6).

Interpretations chosen (CON-15):

- The token is generated per chain and exists only in the private config and
  its stage copy. It is not in the returned plan.
- The launch graph is written to the run directory, never into the stage, so
  the stage inventory stays verifiable.
- `instrumented_graph` reads the capture flag and the frame-capture period from
  the process environment. Preparation pins them (capture on, frames off) under
  a lock for that one call and restores the previous values, so the launch
  graph does not depend on the controller's shell.
- The stage validation is for the staged graph, and the launched graph is the
  instrumented one. Preparation therefore refuses unless instrumentation added
  the recorder and nothing else (same nodes, same input edges, nothing consumes
  the recorder), and closing binds the launch graph to the hash taken then.
- Only the work tree root is owner-only by construction. Files the rollout
  instrumentation writes below it use the default umask; they are reachable
  only through that 0700 root, which is a worker-hidden root.
- The socket directory must be owned by the caller and not group- or
  world-writable.
- Cleanup patterns come from the launch graph. The default reaper list does not
  cover `p3_dora_host.py`, `human_sim.py`, `segmented_pose.py`,
  `return_planner.py` or `turn_barrier.py`.
- A chain with no receipts and no verdicts closes as a retained
  `infrastructure_exclusion`. Malformed verdict rows are refused.
- Without capture evidence the guard-traversal summary is
  `guard_traversal_verified: false` with the reason; closing does not fail.

## Open problem for the owner: deadlines do not fit a real chain

The host timeout and the controller link timeout are each capped at 300
seconds, and each clock starts when its process starts. The Genesis build
budget alone is 420 seconds. As written, a chain with real physics would
exhaust both deadlines before the first task turn.

This is not changed here. Raising a cap, or starting the clocks after the
simulator is ready, changes the session envelope, which is unset (#646) and is
the owner's to approve (#644: "reconcile component deadlines with the final
approved session envelope rather than silently extending budgets").

## Not done

- Starting the graph and worker (`dora run`, `TaskLink.accept`,
  `launch_client`), waiting, and reaping. It needs the deadline decision above
  and is the step that would touch a simulator.
- A rollout-style `manifest.json` for the run directory, which `export_policy`
  requires before a policy bundle can be exported from a chain.
