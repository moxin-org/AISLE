# Dora 1.2.0 validation

The CLI, the Python API and the three Rust crates moved together from 1.0.1 to
1.2.0. The pinned source is the v1.2.0 release commit
`d0fd5696a40366cd2ae015b46a4400ac4836b2ea`, built and verified with
`tools/dora_runtime.py`. All runs below are local, on macOS arm64, 16 December
2026. They are runtime acceptance, not benchmark evidence.

## Results

| Check | Result |
|---|---|
| Upstream `slow_consumer_keeps_backpressure_commit` at v1.2.0, against the pinned CLI | passed |
| `dora validate` on every `graphs/*.yaml` (30) | passed |
| `tests/accept/test_contract.py`, two runs | 5/5 both times (270 s, 109 s) |
| `pytest -m graph tests/graph` | 33 of 33 run tests passed, one of them only on rerun (below); 2 skipped |
| Nano, Octos and skill-factory crates: fmt, clippy with warnings denied, tests | passed |
| Octos live dataflow round trip and cancellation | passed |
| Skill factory, two bundled skills and one injected sensor loss, against a stand-in arena | both skills passed; the sensor loss failed the run as required |

The upstream test is the regression for
[dora#3429](https://github.com/dora-rs/dora/pull/3429), the lost lockstep commit
that the previous source pin was chosen for.

## Graph runs that were not clean

The Genesis renderer needs an awake display on macOS. With the display asleep it
finds no screen and the bridge fails at startup with an `IndexError`.

1. The first run had 18 failures. The display was asleep, and the pin was still
   marked `candidate`, which at least one test refuses.
2. The second run had 21 failures, also with the display asleep.
3. The third run held the display awake for two hours and took 2 h 11 min. It had
   32 passes and one failure, `test_typed_worker_rollout.py`, which ran after the
   display slept. That test then passed twice with the display awake.

No failure was reproduced with the display awake, so no comparison run on 1.0.1
was needed. No threshold or test was relaxed.

## Not covered

- The two skipped graph tests (`test_matched_session_simulation.py`) are opt-in
  because they charge the development run ledger.
- The Relax JIT mode was not run. `native/compat` carries its patches on Zenoh
  1.10.2, the version Dora 1.2.0 uses; they compile, and the fixture tests pass.
- The skill factory has not run against the real `nano_sim_server`. The records in
  `native/skill-factory/skills/*/skill.json` describe earlier Dora versions.
- No physical robot was used.

## Behaviour to know about

When a `queue_policy: backpressure` input is full, Dora 1.2.0 holds the producer
at its next send instead of dropping the message. A consumer that stops reading can
therefore stall the node that feeds it. If no room appears for 60 seconds, the held
message is dropped and counted.
