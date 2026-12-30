# SPEC 560 — Halt contract for hardware drivers

Status: PROPOSED (issue #562, ADR-77). It adds three topics, `halt`,
`halt_done` and `operator_reset`, all JSON utf8, one message per event, to a node that
provides `hw_bridge`. The physical
gate on them is HWP-21 to HWP-23 (SPEC 520). Simulation bridges do not have them.

It stands apart from SPEC 010 and 060 while it is a draft, because every requirement
there needs a test already (CON-13, the M0 trace gate).

- HLT-1: `halt` is a request to stop motion on hardware (ADR-77, issue #562):
  JSON `{halt_id, reason, goal_id, stamp_ns}`. Only evaluator-owned nodes may
  produce it: the actuation gateway (SPEC 460), the `budget-guard`, the semantic
  gateway (SEM-6) and an operator stop node. An agent-authored node MUST NOT
  produce it. The hardware driver carries it out alone: it MUST NOT depend on the
  motion node, the guard or the gateway acting on it, because those can be the
  part that failed. On receipt, or on a `halt` it cannot parse, the driver MUST
  bring the arm to rest within its limits, then hold the position reached, keep
  the gripper where it is, and ignore every `joint_cmd` and `gripper_cmd` until an
  operator reset (HLT-4). A hold keeps the arm's drive on. Handing the arm to another controller
  or switching the drive off is a release and MUST NOT be reported as a hold. A
  second `halt` while halted MUST NOT start the motion again or restart the
  bound. A halt ends the episode; there is no release topic (ADR-64).
- HLT-2: The driver MUST answer every `halt` on `halt_done`: JSON `{halt_id,
  outcome, t_received_ns, t_at_rest_ns, final_joint_state}`, with `outcome` one of
  `held`, `released`, `not_stopped`. `t_at_rest_ns` MUST come from measured joint
  velocity and be null when rest was not observed; a commanded velocity of zero is
  not evidence of rest. If the driver cannot hold (lease expired, robot state
  stale, wrong station), it MUST report `released` with the reason. The producer
  MUST treat a missing or late `halt_done` as a failed stop.
  A run's exposure ledger (SPEC 470) MUST carry every `halt_id` with its outcome.
- HLT-3: HALT_UNWIRED: in a graph with a node that provides `hw_bridge`, that
  node MUST declare a `halt` input and a `halt_done` output, every producer of
  the `halt` input MUST be evaluator-owned (HLT-1), at least one of them MUST
  be the actuation gateway, and `halt_done` MUST reach each producer. Several
  producers need a merge node or one input per producer, because a dora input
  has one source. A producer whose manifest says `origin: agent-authored` MUST
  be reported as HALT_PRODUCER_FORBIDDEN in every graph. Graphs with a
  simulation bridge are otherwise exempt: the turn barrier bounds them
  (ADR-30).
- HLT-4: Only the operator ends a halt. `operator_reset` is JSON `{halt_id, reason,
  operator, stamp_ns}`, with the `halt_id` of a halt the driver has answered. Only an
  operator stop node may produce it, and only on a person's input; an evaluator-owned
  node that acts by itself MUST NOT produce it either. While halted, the driver MUST
  refuse a plain `reset` (TC-6) on `reset_refused` with the reason, and keep the hold.
  It MUST also ignore an `operator_reset` it cannot parse or that names no halt of the
  current hold. An `operator_reset` when not halted MUST change nothing. The validator
  MUST report any other producer of `operator_reset`, in every graph, as
  HALT_RESET_FORBIDDEN. A driver without the input wired is allowed: its halt then ends
  only when a person stops the driver, which lets the arm go.
