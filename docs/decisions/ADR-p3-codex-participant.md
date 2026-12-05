# ADR-p3-codex-participant — The P3 participant runs on the admitted Codex path

Status: implementation decision, offline phase only. On 2026-12-03 the owner
chose the already-admitted Codex path for the P3 participant (Codex CLI
0.153.4 app server through the owned Responses relay, ChatGPT-login
credentials). **Nothing in this record authorizes running Codex, calling a
provider, or a measured session.** Those need the owner's go-ahead on the
specifics listed under "Owner decisions still open".

## Context

A P3 session has two halves. A participant reads the retained evidence and
writes a worker program; the controller then runs that worker, confined,
against real chains. The worker half exists and was validated on the staged
graph (ADR-p3-chain-launch). The participant has so far been a fixed script
(`tools/p3_task_mock.participant_source`).

The Codex session machinery was built for the typed-versus-monolithic pilot.
`docs/agentic-wam-p3-readiness.md` allows P3 to reuse it "only through a
separately reviewed P3 adapter with parity tests". Its sources are hash-pinned
in the freeze registry (`matched_source:*` in `cse-causal-study-pilot-v20` and
`cse-causal-study-v34`), so editing any of them forces registry successors that
the owner reviews (CON-7).

## Decisions

1. **Call the arm-agnostic layer; edit no pinned source.** The P3 adapter calls
   `provider_runner.run_provider_app_server` directly, with the relay,
   reservation, dispatch budget, confinement and declared environment it
   already takes. It does not go through `admit_pair` or
   `run_authorized_app_server`, which are bound to the `typed`/`monolithic`
   arms and to the `harness.check`/`harness.run` tools.

2. **Evidence reaches Codex through a file channel, not a typed tool.** The
   app-server tool path refuses any namespace but `harness` and any arguments
   (`frontend_app_server.parse_dynamic_call`), so the evidence operations
   cannot be dynamic tools without a pinned edit. The participant is given a
   fixed helper, `evidence.py`, which writes one request file into a channel
   directory and waits for the response. `tools/p3_evidence_channel.py` serves
   that directory from the arm-bound `EvidenceSession`, which keeps the
   authoritative journal and the call budget outside participant authority.
   Codex reaches the helper through its shell, so every evidence call is also
   a relay-reserved tool call.

   Rejected: files materialised in the workspace up front (no call budget, no
   journal of what was read); a `p3` dynamic-tool namespace (pinned edit).

3. **The arms differ only in the history grant.** Helper bytes, prompt, policy
   shape, budgets, model and thread parameters are identical. The prompt
   describes every operation and says `history` may be refused. The session
   refuses `history` in the trace arm exactly as it does for the mock.

4. **The channel directory is untrusted.** Entries are opened without
   following links, must be single-link regular files of at most 4,096 bytes,
   and are answered once. A request file is not read as a request until it
   ends in a newline. A malformed request is answered with the same refusal as
   any other and costs one call. Once the call budget is spent or the session
   is closed, every further request is refused promptly. If the participant
   takes a response's name, that answer is dropped and counted; the call stays
   spent and journaled, and the service continues. The directory has its own
   entry budget, and exceeding it stops the service with a retained reason.
   The channel does not bound bytes. The session core measures the
   participant's work directory after the session and fails a session above
   64 MiB; nothing prevents a participant from filling the disk while it runs.
   Participant and controller share a uid; confinement is by sandbox profile.

5. **Worker capture is unchanged.** After the participant's process group is
   gone and credentials are scrubbed, `capture_generated_source` takes the
   worker bytes from the participant's work directory; their hash is the
   candidate that `prepare_chain` and `launch_chain` already bind.

6. **The session core retains every session.**
   `tools/p3_participant.run_participant` fixes the thread parameters (work
   directory, model, approval policy, no dynamic tools), gives the front end
   one prompt, and writes one private record. Invalid bindings are refused
   before anything is created; after that every outcome is recorded, and only
   an interrupt is raised again, after the record is written.

   - The record says how the session stopped (`agent_done`, `token_budget`,
     `wall_deadline`, `failure`, `interrupted`), and carries the evidence,
     channel and tool-dispatch counts, the prompt and helper hashes, whether
     the helper was still in place at the end, and the captured worker's hash.
   - A session is `ok` only if the agent finished, a worker was captured and
     nothing is listed under `problems` (channel failure, storage above the
     bound, an unmeasurable work directory, an unretainable record).
   - Spending the whole evidence call budget does not make a session not
     `ok`: it is the participant's choice, like stopping early.
   - A worker left behind by a budget-stopped session is still hashed, and
     the session is still not `ok`.
   - Ceilings above the draft's (400,000 tokens, 2.5 hours) are refused.
   - The worker is read after the front end's process group is killed. A
     descendant that left the group could still write; preventing that is the
     confinement's job, not this code's.
   - The core does not confine the front end or provision credentials; the
     caller passes a wrapped command and a declared environment, and must not
     put the arm in any path or identity.

   Not tested offline: exhausting the tool-call ceiling, which needs provider
   traffic through the relay.

7. **One session is participant, then the captured worker on every held-out
   seed.** `tools/p3_session.run_session` takes the participant and the chain
   launcher as arguments, so the mock participant and a real front end run
   the same sequence. It applies no acceptance rule; the analyzer is not
   frozen.

   - Each seed is one chain, attempted at most once and never replaced, and
     every seed ends with exactly one row (an outcome, `not_closed` or
     `not_run`).
   - A chain's outcome never stops the session, whatever the worker did.
     Skipping the remaining seeds because a candidate failed would leave the
     arms with different numbers of scored chains. Only a launcher that
     raises, or returns no outcome, halts the session.
   - One wall budget of at most 2.5 hours covers the participant and all
     chains. A chain is not started unless its whole envelope (four phases
     plus 60 seconds of overhead, 990 seconds by default) still fits.
   - Before any chain, the worker is read again and must hash to what the
     participant record captured, or nothing runs.
   - A failed or budget-stopped participant runs no chain; the session is
     retained with every seed `not_run`.
   - Chain directories and identities are numbered by position. The caller
     must not put the arm in the output directory or the session identity.

   This is the one-shot shape. Development chains during the participant's
   session (the draft's 40 development verdict records) are not built.

## Consequences and limits

- Conformance profiles are keyed to the typed/monolithic arms and qualified
  only on the T1 oracle surface. A P3 session on this path runs with observed,
  not complete, front-end coverage. That is a named limitation the owner has
  to accept or reject.
- The relay residuals of ADR-69 apply unchanged, including that a login which
  expires during a session fails it. ADR-69 is accepted for exploratory pilot sessions only
  (owner, 2026-12-03).
- The existing token meter counts input minus cached input plus output and
  stops after the response that crosses the ceiling, so one response can
  overshoot.
- ChatGPT login has no per-token dollar price. The USD 200 ceiling cannot be
  metered on this path and has to be restated as a token and session cap.

## Order of work

1. Evidence file channel and helper (this change).
2. Participant session core over `run_provider_app_server`, tested against a
   scripted app server and a local fixture provider.
3. Fixed prompt and an arm-parity test.
4. Session orchestrator: participant, capture, chains, record.
5. Acceptance with the pinned Codex binary against a scripted local provider
   (executes Codex; owner go-ahead needed).
6. Protocol freeze and P3 registration (owner review, CON-7).
7. One real session (owner authorization).

## Owner decisions still open

- Model, reasoning settings and approval policy; the upstream base URL for
  ChatGPT login.
- Which token count the 400,000 ceiling applies to, and what replaces the
  dollar cap.
- The tool-call ceiling and the evidence call budget.
- Whether the participant writes the worker in one shot or may request
  development chains (the draft's 40 development verdict records imply the
  latter).
- How the 2.5 hour session splits between participant and acceptance.
- Whether shell plus helper is acceptable as the evidence interface.
- Which login is used, and whether one login serves all twelve sessions.
- Whether observed-only front-end coverage is acceptable for the pilot.

## Owner answers (2026-12-03)

The owner answered the questions above: one-shot sessions with four held-out
chains, the shell helper, observed-only coverage, 400,000 tokens per session
for 12 sessions with an even split of the 2.5 hours, ADR-69 accepted for the
exploratory pilot, and a locally hosted model in place of the ChatGPT login.
They are recorded with the launch step in
[the launch note](../agentic-wam-p3-participant-launch.md). On 2026-12-04 the
owner confirmed the tool-call ceiling of 200 and the evidence budget of 32.
The prompt is a draft until a registration binds it.
