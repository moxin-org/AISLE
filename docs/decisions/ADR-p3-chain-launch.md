# ADR-p3-chain-launch — The launch step of a P3 chain

Status: implementation decision. The owner approved a bounded simulated run of
the staged graph on 2026-12-03 (#645). This launcher never calls a provider and
never produces a measured session.

`tools/p3_chain_run.py` is the step between `prepare_chain` and `close_chain`
(ADR-p3-chain-runner). It lives in `tools/` because the confined worker launcher
(`p3_isolated_mock.launch_client`) does.

## What one chain does

1. `prepare_chain` with the worker source's hash as the candidate.
2. `launch_client` admits and confines the worker. Only after admission does its
   service hook open the `TaskLink`, start `dora run` on the launch graph and
   accept the host. A worker that is not admitted starts no graph. While
   waiting for the host, a graph process that has already exited is noticed
   within a second (`TaskLink.accept(alive=...)`) instead of at the startup
   deadline.
3. The worker talks to a `TaskSession` whose transport is the link.
4. When the session ends, for any reason, the link is closed first (a live host
   is told why). The launcher then waits, within the acceptance window, until
   the rollout client has written every private verdict the chain owes
   (`t4_chain_completion`). Then the graph is terminated and reaped by the
   plan's own patterns in its own run directory. The graph never ends by
   itself: the guard and the recorder outlive every participant, so stopping
   it is the normal end. (The first bounded run waited for the process to
   exit instead, so every chain ran out its acceptance window and was
   classified as an exclusion; see docs/agentic-wam-p3-capture-parity.md.)
5. `close_chain` writes the private outcome. A policy bundle is exported from
   the chain's own traces; a failed export is recorded and does not fail the
   chain. One `chain.json` per chain, one `report.json` per batch.

## Interpretations chosen (CON-15)

- **Environment.** Built the way `rollout()` builds it for T4: seed, tier T4,
  franka, 60 s episode timeout, teleport reset, the chain's results path. The
  simulator backend and engine come from `resolve_sim_identity("sim",
  "genesis")` and are applied after the ambient scrub, with the turn epoch.
- **Phases.** `startup_s` starts when the link is created (the same clock the
  link's startup deadline uses; worker admission before it is not counted) and
  ends at the first task event, `active_s` when the
  session ends, `acceptance_s` when the private verdicts are complete, the graph is gone, or
  the window runs out,
  `cleanup_s` after termination and reaping. A phase that never started has
  zero length, so every chain has four ordered phases.
- **Limits.** Startup and active come from the caller (defaults 480 s and
  300 s, ADR-p3-chain-deadlines). The acceptance window is 90 s and the cleanup
  limit 60 s. These are engineering limits of this launcher, not the measured
  session envelope (#646).
- **Session budget.** `max_calls` is 1000: the transport surfaces one public
  tick per simulated second, and the default of 64 would run out mid-chain.
  Medicines are the scene's `MED_NAMES`.
- **One attempt per chain.** The batch command runs every seed once per arm and
  goes on after a chain that failed during its task. Nothing is retried or
  replaced. A chain that never received a task event (graph, host or admission
  failure) halts the batch: the next chain would fail the same way, so the
  remaining chains are not attempted and the report names where it halted.
- **What is retained.** A chain that was launched has `outcome.json` and
  `chain.json`. A chain that could not be prepared or closed has only its line
  in the batch report. An error while stopping the graph is recorded in the
  chain record and does not replace the failure that led to it.
- **`prepare_chain` no longer creates the controller directory.** The worker
  launcher creates it and refuses an existing one.
- **A failed worker launch is bound to its candidate.** `launch_client` now
  records `source_sha256` from the start. Before this, a worker that failed
  left a result without it, and closing that chain was refused ("worker
  candidate identity differs") instead of being retained as an exclusion.

## Report

`report.json` has `ok: true` only when the batch was not halted and, for every chain, the worker completed,
guard traversal is verified from that chain's capture, and the policy bundle
exported. Task success is in each chain's private outcome and is not part of
`ok`.

## Not decided here

Runtime and environment admission for measured use, the measured session
envelope, provider invocation, and arm-parity comparison across chains (done by
the caller from the retained records).
