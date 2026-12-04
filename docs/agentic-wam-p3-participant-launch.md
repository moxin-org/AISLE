# P3 participant launch with a locally hosted provider

`tools/p3_participant_launch.py` is the launch step of the P3 participant
([decision record](decisions/ADR-p3-codex-participant.md)): it confines the
pinned Codex app server, holds the relay port, and hands the wrapped command
to `tools/p3_participant.py`. It fits `run_session`'s participant argument
once its fixed arguments are bound. It provisions no credential and edits no
matched source. It reports no measured session.

## What the owner decided (2026-12-03)

- **Provider.** A locally hosted open-weight model, served by llama.cpp on
  loopback, replaces the ChatGPT-login upstream for the exploratory pilot. The
  owned relay stays in the path. No login is seeded and no usage is billed.
- **Session shape.** One-shot: the participant writes `worker.py`, which then
  runs unchanged on four held-out chains. No development chains.
- **Budgets.** 400,000 tokens per session on the existing meter (input minus
  cached input plus output), 12 sessions, no replacements. The 2.5 hours split
  evenly: 75 minutes for the participant, 75 minutes for the chains.
- **Evidence interface.** The shell helper `evidence.py` is accepted.
- **Front-end coverage.** Observed-only coverage is accepted as a named limit.
- **Relay confinement.** [ADR-69](decisions/ADR-69.md) is accepted for
  exploratory pilot sessions only.

Proposed by the implementer and still open for the owner: a tool-call ceiling
of 200, an evidence budget of 32 calls, and the prompt in
`tools/p3_participant_prompt.txt`. The prompt is a draft: it is not frozen,
hashed into a registration or used for a measured session.

## What the launch does

1. Refuses malformed arguments before creating anything: a non-canonical or
   existing directory, overlapping directories, an arm name in any path or
   identity, a provider address other than `http://127.0.0.1:<port>/v1`, or a
   prompt that does not name the helper exactly once.
2. Checks the binary against its pinned SHA-256, before admission and again
   before launch, and requires `codex-cli 0.153.4` from the wrapped binary.
3. Compiles a default-deny profile. The front end may read the system
   libraries, its own binary and the helper's Python runtime; write its work
   directory and a fresh private home; start itself, the helper's interpreter,
   three shells and plain file tools (`cat`, `ls`, `cp`, `mv`, `rm`, `mkdir`,
   `sed`, `grep`, `head`, `tail`, `wc`, `diff`); and open TCP to the relay
   port only. The
   launch records and the evidence bundle are declared hidden.
4. Runs the capability audit under that exact profile and wraps the command
   only with its passing attestation.
5. Holds the relay port on every host address for the whole participant
   (ADR-69) and pins the provider binding to it.
6. Writes one `launch.json` for every outcome after step 1. `launched` says
   the participant was started; `participant_ok` is what it reported.

The prompt reaches both arms byte for byte: the launch substitutes the helper
command for the `{evidence}` token and nothing else.

## Limits

- **Launches must not overlap.** The port is chosen, released for the audit
  and taken again. A port lost in between refuses the launch; nothing retries.
- **The private record directory is not audited.** It cannot be declared
  hidden because it does not exist yet. The launch refuses when it lies inside
  a readable root, and default deny keeps it unreadable.
- **A descendant that leaves the process group** survives the participant's
  reap, as `p3_participant.py` already records.
- **Upstream identity is not bound here.** The launch does not start, hash or
  attest the model server. A registration has to bind the model file hash, the
  server build and its settings.
- **One protocol message is limited to 64 KiB** by the matched app-server
  reader. The provider must bound reasoning and response length (see run 2).
- **Generation is not seeded.** Two sessions with the same prompt differ.

## Rehearsals (unmeasured, 2026-12-03)

All on this host with llama.cpp 1.1.0 and the NVFP4 build of Inkling 2 Mini
(SHA-256 `d4fcaf47c7f3efbbe057bcf2e516076b7a517017308284b2032c92851edfbd37`),
offline, with fixture evidence. None is a P3 session.

| Run | Arm | Server limits | Stop | Evidence calls | Tool calls | Worker |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | history | none | wall deadline, 30 min | 10 | 24 | 149 lines; fails at its first motion request |
| 2 | trace | none | failure after about 13 tool calls | 12 (1 refused: `history`) | 13 | none |
| 3 | history | reasoning 4,096 and response 8,192 tokens | agent done, 29 min | 10 (1 refused: bad endpoint) | 28 | 153 lines; correct on a scripted request |

Run 1 used an earlier, wider set of read grants and no file tools; runs 2 and
3 used the grants described above.

- **Run 1.** The worker assigns to enclosing variables from a nested function
  without declaring them, and its own blanket exception handler hides the
  error. The model was debugging the file when time ran out; `sed` and `cp`
  were refused, which is why plain file tools were added.
- **Run 2.** The model produced one reasoning passage of about 82 KB. Codex
  forwards it as one protocol message and the app-server reader refuses
  messages over 64 KiB (`MAX_MESSAGE_BYTES` in the matched source
  `frontend_app_server.py`), so the session ended without a worker.
- **Run 3.** With the server started with `--reasoning-budget 4096 -n 8192`
  no message approached the limit. The session metered 60,746 tokens, 38,042
  of them generated. Driven by hand with a scripted reset, request,
  confirmation and two motion returns, its worker confirmed, returned the old
  medicine and delivered the new one.

What these show: the confined launch, relay, helper and capture work end to
end with this model, and the two server limits are required, so a
registration must bind them. What they do not show: a worker's behaviour on
the simulator, any difference between the arms, or reliability. One of two
completed workers was broken, and the participant cannot run a worker before
it stops. The front end refused `/usr/bin/python3`, which the model tried in
order to check its file; the prompt names an interpreter only for the helper.
