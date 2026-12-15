# Native Pure-Rust Dora Skill Factory

Zero-Python atomic skill synthesis and replay runtime for Adora Nano aligned with
`ADR-75`, `dora-runtime.json` (Dora 1.0.1), and `jit-runtime.json` (`makepad/relax`).

## Architecture

- **4-node Dora 1.0.1 dataflow (`nano_dora_node`)**: `arena` (onboard HTTP bridge),
  `perception` (RGB/depth onboard perception), `motion` (5-point Cartesian vertical
  descent, balanced pinch, smooth wrist curl, A* waypoint navigation, push sweep),
  and `skill-bridge` (executes agent-authored Rust skills strictly over Dora IPC).
- **Static anti-cheat auditor (`src/audit.rs`)**: blocks `/debug/*`, raw sockets,
  filesystem/process access, `unsafe`, and compile-time file inclusion before any
  agent-authored `skill_node.rs` can execute.
- **Sub-second Relax JIT + frozen native binaries (`rust_skill_runner/`)**:
  zero-dependency pure-Rust skill SDK executed via `AISLE_JIT_RUNNER` (`makepad/relax`,
  ~90 ms warm edit-to-run) during outer-loop synthesis, then frozen via
  `cargo build --release` into standalone native binaries for deterministic offline replay.
- **6 verified scenarios (`scenarios/`, `skills/`)**:
  1. `01_slalom_inspect` — obstacle slalom and yellow beacon inspection
  2. `02_push_clear_crate` — non-prehensile crate push into target zone
  3. `03_sort_two_zones` — multi-object pick-and-place sorting
  4. `04_blind_rotated_table` — rotated table perception and placement
  5. `05_narrow_gate_cyan_beacon` — narrow-gate navigation and cyan beacon inspection
  6. `06_dual_color_select_to_table` — distractor-safe color-selective pickup to table

## Quick check

```sh
cargo test --manifest-path native/skill-factory/Cargo.toml
cargo check --manifest-path native/skill-factory/rust_skill_runner/Cargo.toml
```
