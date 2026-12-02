# ADR-p3-guard-traversal — Guard traversal is concluded from evidence plus topology

Status: implementation decision; not yet exercised on the staged graph.

Staging and the host report `guard_traversal_verified: false` because static
topology alone cannot show that executed motion went through the guard, and a
capture journal alone cannot show there was no other route. The claim is made
only by `p3_guard_traversal`, from both: the verified journal must account, by
row identity, for every row of the raw guard streams exactly once, and a
validator report must show the graph gives the simulator no motion input
except the guard (BG-1, VAL-5). That report is an input the caller attests to;
this module checks its content, not which graph it describes.

Interpretations chosen (CON-15):

- A command the guard did not forward is reported as withheld and does not fail
  traversal. The guard may refuse a command; that is the guard working, not a
  bypass. It is never counted as delivery.
- An empty capture is not a verified traversal.
- A guard motion row without captured ancestry fails verification. In the
  fixed-library graph every guard output descends from a captured command. The
  twelve retained qualification chains, on the earlier task-node graph, are
  consistent with this (52,475 commands; reproducible with
  `tools/p3_guard_traversal_audit.py`).
- A declared guard stream that is absent is refused, not read as zero rows.
- The result always carries `physical_completion: "unknown"` (HAR-4).

The policy projection admits `p3-task-host` alongside `task-state-machine`
with the same public topics, so staged runs do not lose the host's streams.
