# ADR-76 — boundaries of the experimental Nano skill factory

Status: PROPOSED 2026-12-16 (agent-drafted under CON-15 while reviewing #689).

## Context

`native/skill-factory` lets an outer agent write a Rust skill, runs it over a
four-node Dora dataflow against DoRobot's external Nano arena, and keeps it if the
arena's judge passes it. ADR-75 centres AISLE on the part such an agent must not
be able to write or bypass. The specs do not say how a native, unregistered
profile like this one relates to the topic, guard and evidence rules.

## Decision

1. **Outside the benchmark.** The factory is a separate profile, like the one in
   ADR-73. It touches no frozen path, graph, registry entry or claim, and its
   `skill.json` files are author records, not evidence for any AISLE claim (TC-8).
2. **JSON on its topics (CON-4).** Its `*_req` and `*_res` topics carry JSON text
   in Arrow strings. CON-4 forbids JSON on *hot* topics. These are request/reply
   pairs with one request in flight and no sensor or joint stream, so they are read
   as not hot. A streaming topic added here must use typed Arrow arrays.
3. **No actuation guard.** The `motion` node commands the arena directly. The
   factory has neither the BG-1 budget guard nor the SPEC 460 actuation gateway,
   and relies on the arena's wheel guard and joint limits. It must not drive
   hardware, and its results say nothing about safe execution, until its commands
   pass through a guard the skill cannot edit.
4. **The static audit is not confinement.** It refuses sources that name anything
   beyond the SDK and pure `std` modules. The skill still runs as the user's own
   process.

## Consequences

- The bundled records need to be recorded again on a known Dora version with the
  current SDK before anyone cites them.
- Connecting the factory to the actuation gateway is the step that would bring it
  under ADR-75. It is not scheduled here.
