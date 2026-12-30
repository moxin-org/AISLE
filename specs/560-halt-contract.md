# SPEC 560 — Halt contract for hardware drivers

Status: PROPOSED (issue #562, ADR-77). It adds five topics, `halt`,
`halt_done`, `operator_reset`, `operator_present` and `operator_arm`, all JSON utf8, to a
node that provides `hw_bridge`. `operator_present` is periodic, the others are one message
per event. The physical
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
- HLT-5: The arm moves only while the operator's stop is there. An operator stop node
  MUST send `operator_present`, JSON `{operator, stamp_ns}`, at least every 0.2 s, from
  the same loop that reads the operator's input, and only while it can read that input
  and send a `halt`. The driver MUST NOT take the arm, and MUST ignore every
  `joint_cmd` and `gripper_cmd`, unless it received a valid `operator_present` within
  the last 1 s of its own clock. When that time runs out while it has the arm, it MUST
  act as on a `halt` (HLT-1) with a `halt_id` that it makes itself, and answer it on
  `halt_done` (HLT-2). The operator's return MUST NOT end that hold (HLT-4). When the
  operator appears, the driver MUST publish `bridge_info` again, so that a stop node
  that joins late knows the state.
- HLT-6: Only the operator arms the driver. A driver is disarmed when it starts and
  whenever it lets the arm go, except on a plain `reset` that it got while armed.
  `bridge_info` MUST carry `armed` and, while disarmed, a `disarm_id` that is new each
  time the driver disarms. While disarmed, the driver MUST NOT take the arm and MUST
  ignore every `joint_cmd` and `gripper_cmd`. Only `operator_arm`, JSON `{disarm_id,
  reason, operator, stamp_ns}`, ends that, and only if it names the current
  `disarm_id`, the operator is present (HLT-5), and the driver is not halted and sees
  no fault. Arming MUST NOT move the arm by itself: only a command received after it
  may. An `operator_arm` that does not count MUST change nothing. While disarmed, the
  driver MUST answer a plain `reset` (TC-6) on `reset_refused` with that reason and stay
  disarmed; while armed, a plain `reset` between episodes does what it does today. Only an
  operator stop node may produce `operator_arm`, and only on a person's input.
- HLT-7: OPERATOR_UNWIRED: in a graph with a node that provides `hw_bridge`, that node
  MUST get a `halt`, `operator_reset`, `operator_present` and `operator_arm` from the
  same operator stop node, next to the other halt producers of HLT-3, and `halt_done` and
  `bridge_info` MUST reach that node.
  This replaces the last sentence of HLT-4. Any other producer of `operator_present` or
  `operator_arm` MUST be reported, in every graph, as OPERATOR_INPUT_FORBIDDEN. A
  loopback driver is not exempt. HLT-5 and HLT-6 bind the driver, whatever the graph
  says: one with no such input wired never takes the arm.
