# Writing a node as an agent

Stage 3 of ADR-75 (issue #682). An agent that needs a capability the registry
does not have writes the node itself. This page is the short path from "I
need a node" to "the node is registered".

## 1. Scaffold

State the node's id and typed ports:

```bash
uv run python tools/new_skill.py --id shelf-gap-finder \
    --provides stock_detection \
    --input poses:posearray7d_f32:30 \
    --output stock_report:json_utf8:best_effort \
    --safety-class perception \
    --eval-graph graphs/eval_shelf_gap_finder.yaml --tier T1 --seeds 0..7
```

This writes three files under `skills/shelf-gap-finder/` and nothing else:

| File | What it is |
|---|---|
| `skill.yaml` | the capability manifest: agent-authored, `eval: null` |
| `shelf_gap_finder.py` | the node: typed `decode` / `encode` helpers and one pure `step` function to fill in |
| `eval.yaml` | the eval suite the skill ships with |

Inputs are `name:schema:rate_hz`; outputs are `name:schema:latency_class`
(`hard_rt`, `soft_rt` or `best_effort`). Schema names come from the closed
vocabulary in `registry/schema/schemas.toml`.

The scaffold refuses, before writing anything:

- a schema name outside the vocabulary (CAP-2);
- a manifest that fails the capability schema, such as a malformed id (CAP-3);
- a curated-core id or an id already registered (CAP-5);
- an actuation output (`joint_cmd`, `gripper_cmd`, `base_cmd` or their
  `_safe` forms) on a node not declared `safety_class: motion` (ADR-5);
- an id whose file name would shadow a module the node imports (`json`,
  `numpy`, ...);
- repeated port names, a non-finite rate, or seeds that name no episode;
- an existing `skills/<id>/` directory.

Not covered by the scaffold: clock and turn-driven nodes (`is_clock`,
`turn_edge`) and `params`. Add those to `skill.yaml` by hand.

## 2. Write the logic

Fill in `step(port, value, state)`. It receives one decoded input and returns
`{output_port: value}`. Keep it pure so it can be tested without dora or the
simulator. As generated it returns nothing, so an unedited scaffold cannot
move or report anything.

## 3. Write the eval graph

`eval.yaml` names a graph. That graph must contain a node whose id is the
skill's id; an unrelated green graph cannot certify the skill.
`graphs/eval_ik_transfer_v2.yaml` is an example.

## 4. Register

```bash
uv run harness skill register skills/shelf-gap-finder
```

Registration is the existing path and is unchanged: it stages the manifest,
lints the registry, runs the shipped eval and records the measured pass rate.
A skill that measures below its own bar is rolled back; a declared bar below
the registry floor of 0.5 is refused before anything is staged.

While the node is still being built, `--sandbox` admits the id so graphs that
use it validate, with no eval and no quality claim. A sandbox entry cannot be
`safety_class: motion`.

## What the runtime still decides

Writing a node freely does not loosen the boundary:

- `harness validate` checks every graph that uses the node: typed ports,
  sources, and that every motion command reaches the bridge through
  `budget-guard` (VAL-5).
- A motion node needs an evalcard before it can be used for motion (CAP-6).
- On the gated bridge (`docs/actuation-gateway-live.md`) every command is
  validated and clamped again in the bridge process, whatever node sent it.

## Known gap: mislabelled hub manifests

Many manifests in `registry/manifests/` say `origin: hub` for nodes whose
source is in this repository. They are not corrected here: the registry
directory is hash-bound by the task-band registration, so each change needs a
successor registration and owner review.
