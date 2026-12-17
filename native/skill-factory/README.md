# Native Rust Dora skill factory (experimental)

Authors and replays Adora Nano skills in Rust over a Dora 1.2.0 dataflow, with
no Python process. It is separate from the AISLE benchmark: nothing here is
registered, measured or accepted evidence. [ADR-76](../../docs/decisions/ADR-76.md)
records its boundaries.

**The simulator is not in this repository.** A run needs DoRobot's
`nano_sim_server` arena listening on `--arena` (default
`http://127.0.0.1:8766`). CI builds and tests this crate without an arena.

## Architecture

- **Four-node dataflow (`nano_dora_node`)**: `arena` (HTTP bridge to the arena's
  onboard routes), `perception` (onboard RGB detection and odometry), `motion`
  (vertical descent, pinch and wrist curl, waypoint driving, push sweep) and
  `skill-bridge` (runs the skill and relays its requests).
- **Static audit (`src/audit.rs`)**: an allowlist over Rust tokens. A skill may use
  `crate::sdk` and pure `std` modules; anything that reaches the network, files,
  processes, the environment, `unsafe` or another source file is refused before it
  is compiled. This checks the source. It is not an OS sandbox.
- **Skill SDK (`rust_skill_runner/`)**: dependency-free. Skills run through the
  `makepad/relax` JIT (`AISLE_JIT_RUNNER`) or as a `cargo build --release` binary.
  Both build in `runs/_runner`, so a run never edits the SDK sources.
- **Failures end a run**: a failed motion, missing odometry or a missing wheel
  guard is an error in the skill, and a failed drive or push stops the base.

## Use

```sh
cargo build --release --locked --manifest-path native/skill-factory/Cargo.toml
F=native/skill-factory/target/release/dora_skill_factory
$F --run-frozen 01_slalom_inspect                      # replay a bundled skill, no LLM
$F --scenario 01_slalom_inspect --skill-file my.rs     # run and freeze a given skill
$F --scenario 01_slalom_inspect                        # author one with Codex
```

Stdout carries one JSON object; progress goes to stderr. `ok` is true only if the
arena's judge passed **and** the dataflow exited cleanly in time. A replay always
runs the audited source and leaves `skills/` unchanged. Run evidence, including
`dora.log`, is kept in `runs/` until the same run is repeated.

## Bundled skills

| Skill | Task |
|---|---|
| `01_slalom_inspect` | obstacle slalom and yellow beacon inspection |
| `02_push_clear_crate` | crate push into a target zone |
| `03_sort_two_zones` | pick-and-place plus push sorting |
| `04_blind_rotated_table` | placement on a table at an unknown angle |
| `05_narrow_gate_cyan_beacon` | narrow-gate route and cyan beacon inspection |
| `06_dual_color_select_to_table` | colour-selective pickup to a table |

Each `skills/*/skill.json` is the author's record of one passing run and has not
been reproduced in this repository. The records disagree about the runtime:
`runtime` names Dora 0.4.1 and a separate `dora_version` field says 1.0.1, so treat
the version as unconfirmed. They predate both the move to Dora 1.2.0 and the
stricter checks above, and need to be recorded again. New records take the version from the Dora CLI.

## Check

```sh
cargo test --locked --manifest-path native/skill-factory/Cargo.toml
cargo test --manifest-path native/skill-factory/rust_skill_runner/Cargo.toml
```
