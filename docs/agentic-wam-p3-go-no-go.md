# P3 matched pilot: no-provider admission check and go/no-go checklist

Status on 2026-12-02: **no-go for measured collection.** Zero P3 sessions have
been assigned, launched or scored. This page is the checklist asked for by
#646. It freezes nothing and authorizes nothing. The pilot design in
`analysis/aw0_p3/pilot_design_draft.json` is still a draft with
`collection_authorized: false`.

## No-provider admission check

Every command below runs without a provider, a model, a GPU or a paid account.
None starts a measured session. Steps 1 to 5 launch no simulator.

| # | Check | Command | Passes when |
| --- | --- | --- | --- |
| 1 | Repository gates | `uv run ruff format --check . && uv run ruff check . && uv run pytest -m unit` | exit 0 |
| 2 | Requirement tracing | `uv run python tools/trace_check.py` | no uncovered IDs |
| 3 | Staged graph is source-bound | `uv run python -m aisle.harness.p3_graph_stage --config <cfg> --config-sha256 <sha> --out <new dir>`, then `--verify <dir> --report-sha256 <sha>` | `ok: true`; report always says `runtime_admitted: false` |
| 4 | Retained evidence is guard-consistent | `uv run python tools/p3_guard_traversal_audit.py <run dirs>` | `ok: true`, no unattributed guard rows |
| 5 | Draft acceptance arithmetic on retained chains | `uv run python tools/p3_acceptance_feasibility.py --archive <archive> --catalog-sha256 <sha> --protocol-sha256 <sha>` | `ok: true` |
| 6 | Sandboxed worker, controller and host exchange | `UV_PROJECT_ENVIRONMENT=.venv-sim uv run pytest tests/accept/test_p3_dora_host_acceptance.py tests/accept/test_p3_dora_transport_acceptance.py` (needs `uv sync --extra sim` in that environment) | all pass, none skipped |
| 7 | Two-arm isolation with mock participants | `uv run --no-sync python tools/p3_isolated_mock.py --bundle <policy bundle> --out <new dir> --blocks 1` | exit 0, `provider_calls: 0` |
| 8 | Launch prerequisites for a named proposal | `uv run --no-sync python tools/p3_preflight.py --proposal proposal.json` | exit 0; always reports `collection_authorized: false` |

Passing all eight shows the instrument's plumbing is intact. It does not show
that the staged graph runs a real chain, that either arm can succeed, or that
any budget is sufficient.

## Go/no-go checklist

A measured session may be assigned only when every row is "go". Evidence means
a retained artifact or a merged change, not a statement.

| Gate | Needed evidence | State today |
| --- | --- | --- |
| Source-bound graph staging (#643) | merged staging and a verified stage report | **no-go**: PR #657 open; it carries a freeze-registry successor and waits for owner review |
| Private chain shutdown and deadlines (#644) | merged shutdown path; phase timings from a real chain | **no-go**: PR #658 open; timings are from mock exchanges only |
| Guarded execution and arm parity on the final graph (#645) | capture, traversal and identical projections from a run of the staged graph | **no-go**: offline checks in PR #659; no staged graph has been launched; the bounded run proposed in `agentic-wam-p3-capture-parity.md` is not approved |
| Development qualification of the task | retained chains with both outcomes and reconstructable recovery | go for the `task-state-machine` graph only: 12 chains, 8 successes, 4 failures, 8 recovery sequences on instrument `44118c9f`. Not yet shown for the staged host graph |
| One treatment difference | parity tests that the arms differ only in derived history access | partial: policy projection and mock isolation are arm-symmetric; provider, model, settings and prompt are unset |
| Provider, model, settings, prompt | named and hashed in the protocol | **no-go**: `provider`, `model`, `model_settings`, `prompt_sha256` are null |
| Cost ceiling fit | rate assumptions showing 12 sessions fit USD 200 | **no-go**: `provider_cost_cap` and `budgets.dollar_cost` are null |
| Engine and program slot (ADR-71, #604) | one qualified engine pinned; no pooled baselines | **no-go**: `engine` and `engine_qualification` are null |
| Seeds and assignment | disjoint calibration, development and private-acceptance seeds; committed before assignment; private values kept out of issues and participant files | **no-go**: `seed_commitments` is null |
| Frozen protocol and analyzer | candidate selection, acceptance rule, stopping and exclusion rules, analyzer, all frozen and reviewed before assignment | **no-go**: draft only |
| Accounting of every attempt | failed and excluded sessions retained under the same accounting | mechanism exists (chain outcomes, receipts); not exercised on a measured session |
| API deferral lifted | explicit owner statement | **no-go**: deferral in force |
| Measured-collection authorization | separate explicit owner statement | **no-go**: `owner_launch_authorization` is null |

## Decisions only the owner can make

1. Review PR #657 (freeze-registry successor) so #658 and #659 can follow.
2. Approve, change or decline the bounded simulated validation run of the
   staged graph (four chains, mock worker, no provider).
3. Name the provider, model and settings, and the rate assumptions for the
   USD 200 ceiling.
4. Resolve the engine and program slot under ADR-71.
5. Lift the API deferral and, separately, authorize measured collection.

Until then the pilot's question (whether structured history access helps) is
unanswered, and nothing here should be read as a result.
