# ADR-p3-chain-shutdown — Controller-owned P3 chain completion, shutdown and phase timing

Status: implementation decision; live runtime and measured P3 admission remain pending.

## Problem

At the end of a T4 chain the rollout client records its final private verdict,
sends a cleanup reset and stops in the same turn. The public host sees none of
that: it could be handed the cleanup `reset_done` as a new worker epoch, or fail
with "coordinator closed during a task turn", or simply wait. Separately, a host
receipt with `ok: true` and a worker that returned normally could be read as a
successful chain although neither knows the physical outcome (TC-7, HAR-4).

## Decisions

1. **Cleanup is an end marker.** `reset_done` whose request id is the rollout
   client's `reset-cleanup` (TC-6) ends participant input. The transport
   surfaces nothing at or after it, keeps acknowledging turns so the coordinator
   can close, still validates what it discards, counts it under a fixed budget
   of 1024, and reports
   `termination: cleanup_acknowledged` once the turn input closes. The marker is
   the same for every arm and carries no verdict. If the coordinator closes
   before that turn is delivered, the end is `coordinator_closed`. STOP, ERROR
   and bare EOF remain failures, also after cleanup. The marker is trusted
   because only the `reset` service produces `reset_done` in the admitted graph
   and the worker has no reset output; graph admission, not this module,
   enforces that routing.
2. **The host never reports a physical outcome.** Every host receipt carries
   `physical_completion: "unknown"`. `ok` means only that the host protocol
   ended by input exhaustion.
3. **The controller owns shutdown.** A third private-socket operation,
   `close` with one bounded reason, lets the controller stop a live host after a
   worker crash, timeout or cancellation. The host acknowledges and writes a
   receipt with `ok: false` and `termination: controller_closed`. Because the
   session deadline is usually spent by then, the request has its own bound of
   at most five seconds. A dead host yields no acknowledgement and no
   exception; the existing supervisor still kills and reaps owned processes.
4. **Completion is composed privately.** `p3_chain_outcome` classifies each
   chain from retained records only: `success` needs normal participant
   completion, a structurally complete private chain (`t4_chain_completion`,
   ADR-p3-chain-completion) and success verdicts. A complete chain with a failed
   verdict is a `physical_failure` even when the participant also failed: a
   worker controls its own exit and must not be able to turn a measured failure
   into an exclusion. Otherwise a participant failure or phase overrun is an
   `infrastructure_exclusion` with its reason, and a chain without all its
   verdicts is `chain_incomplete`. A clean participant return never upgrades a
   failed or missing verdict, and the verdicts are retained in every case.
   Amended 2026-12-04 (owner decision): a chain that runs out its active
   limit while the controller owes the worker no answer is a
   `participant_failure`, not an exclusion. The rule reads controller-owned
   records only, never error text. The session summary records the call left
   open at the end and how long it had waited (`open_call`). No open call, or
   one open for less than 60 s, means the worker stopped asking or kept asking
   without finishing. A call open longer means the simulator side went quiet,
   which stays an `infrastructure_exclusion`. A healthy simulator answers a
   waiting `next` with a tick every simulated second. A chain that ends before
   its active limit (a crash, an early exit) or lacks a receipt stays an
   exclusion. Known limit: a simulator that goes quiet only in the last 60 s
   of the active limit cannot be told apart and counts against the worker.
5. **One candidate per session.** Host receipt, session summary and worker
   record of every chain must carry the session's candidate SHA-256; a mismatch
   is refused, not excluded.
6. **Four phases, four limits.** Timing is `startup_s`, `active_s`,
   `acceptance_s` and `cleanup_s`. Each is charged to its own limit; slack in one
   phase cannot pay for another, and whole-process time is not accepted in their
   place. An overrun is a retained exclusion, never an extension.
7. **Nothing verdict-dependent leaves the controller.** `public_view` exposes
   the candidate identity and the number of closed chains only.

## Not decided here

- The limit values. The host's 300-second cap is unchanged. The retained
  392.543-second qualification rollout is whole-process time and does not show
  that active IPC needs more than 300 seconds. The session envelope is frozen
  with the protocol (#646) from separated measurements.
- Who measures the phases in a live session. This change defines and enforces
  the record; the launcher that produces it is part of runtime integration.
- Any new physical validation. The native test uses synthetic reset, dialogue
  and executor completion; the completed qualification batch stays closed.
