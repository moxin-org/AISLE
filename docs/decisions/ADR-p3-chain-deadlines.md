# ADR-p3-chain-deadlines — Startup has its own bound; the active clock starts at the first task event

Status: implementation decision, approved by the owner on 2026-12-03 (#644,
"start both clocks once the simulator is ready, with a separate startup bound").
No staged graph, simulator or provider has been launched with it.

## Problem

The host timeout and the controller link timeout were each one clock, capped at
300 seconds, started when the link was created and when the host connected. A
Genesis build alone has a 420 second budget (`rollout.GENESIS_BUILD_BUDGET_S`),
so a chain with real physics would spend both deadlines before its first task
turn. The worker supervisor had the same single 300 second wall clock.

## Decisions

1. **Two bounds, never one larger number.** `timeout_s` stays the active bound,
   still capped at 300 seconds. `startup_timeout_s` is a separate, required
   bound of at most 600 seconds. Neither has a default in the host, the link
   or `serve`.
2. **"Ready" is the first task event.** The host cannot see the simulator. In
   an admitted graph the first event the transport surfaces is the first
   `reset_done`, which exists only after the simulator is built and reset. Any
   other first event is refused by the task boundary ("task input precedes
   reset") and ends the session, so neither side checks the topic. The switch:
   - `TaskLink` runs on the startup deadline from construction (graph launch,
     host attachment, first event). When the first event reply arrives it sets
     `ready` and its deadline becomes that instant plus `timeout_s`. This
     happens once.
   - The host does the same when its transport returns the first event, before
     it replies.
   A chain that ends before any event never starts the active clock, and a
   startup deadline that has already lapsed is not renewed by a late event.
3. **The host waits five seconds longer than the controller.** The controller
   owns both deadlines. Each host deadline is the configured bound plus
   `CLOSE_GRACE_S` (5 seconds, the same limit `TaskLink.shutdown` already has),
   so a controller that timed out can still deliver its close and have it
   retained as `controller_closed` with its reason. Before this change the host
   happened to start later than the link, which gave the same margin by accident.
4. **The worker's wall bound follows the same switch.** The worker is blocked in
   its first `next` call while the simulator starts. `supervise_client` and
   `launch_client` take an optional `startup_timeout_s` (default 0, at most
   600). Until the worker has received its first task event its wall deadline
   is startup plus `timeout_s`; from that event on it is at most `timeout_s`
   away, so a worker that goes silent after startup does not keep the unused
   allowance. Its CPU limit stays at `timeout_s` alone.
5. **The host config is version 2.** It gains the required
   `startup_timeout_s` field; a version 1 config is refused.
6. **A host timeout is named.** A bare socket timeout used to be retained as
   "timed out"; the receipt now says "P3 host channel deadline exhausted". This
   covers every timeout the host process raises, including its socket connect.

## Consequences

- `prepare_chain` requires `startup_timeout_s` and records both bounds in the
  host config and the plan. A caller using Genesis would pass at least the build
  budget plus the time to the first reset.
- `PhaseTimer`'s `startup` phase can end where `TaskLink.ready` flips.
- The 600 second startup cap is an engineering limit, not a measured one. The
  measured session envelope remains unset (#646).

## Not changed

The 300 second active cap, the phase definitions, and what counts as a physical
outcome. The runner's launch step is still not implemented.
