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

- **Local checking.** The participant may run Python on its own files with
  the helper's interpreter, so it can drive `worker.py` with a stand-in
  controller it writes. Both arms get the same grant; there is still no
  simulator or robot before it stops.
- **Prompt.** The draft in `tools/p3_participant_prompt.txt` is accepted in
  outline, with the framing code verbatim. It is not yet frozen, hashed into a
  registration or used for a measured session.

Confirmed by the owner on 2026-12-04: a tool-call ceiling of 200 and an
evidence budget of 32 calls.

## What the launch does

1. Refuses malformed arguments before creating anything: a non-canonical or
   existing directory, overlapping directories, an arm name in any path or
   identity, a provider address other than `http://127.0.0.1:<port>/v1`, or a
   prompt that does not name the helper and the interpreter exactly once each.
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
command for `{evidence}` and the interpreter for `{python}`, and nothing else.

## Run the local provider

How this option compares with a hosted provider is in
[model providers](model-providers.md).

The provider is a llama.cpp server on loopback. It is not part of `uv sync`:
install it once and fetch the model file yourself.

```sh
brew install llama.cpp
mkdir -p ~/models/inkling-2-mini && cd ~/models/inkling-2-mini
curl -L -C - --retry 5 -O \
  https://huggingface.co/ggml-org/Inkling-2-Mini-GGUF/resolve/0bdc580634ceac4c4d921f452777bf44228de9af/Inkling-2-Mini-NVFP4.gguf
shasum -a 256 Inkling-2-Mini-NVFP4.gguf   # d4fcaf47...edfbd37, see Rehearsals
llama-server -m Inkling-2-Mini-NVFP4.gguf --offline --host 127.0.0.1 \
  --port 18080 -c 262144 --reasoning-budget 4096 -n 8192
```

The file is 17.6 GB and the model's card asks for 32 GB of memory or more.
The two limits at the end are required (see run 2 below), and so is the
large context: with 65,536 tokens a long session filled it (run 5). The
server holds about 25 GB with this setting. The server prints
its address when ready; `launch_participant` takes it as
`upstream="http://127.0.0.1:18080/v1"`. The server also offers a chat page at
its root address and an OpenAI-style API, which is a quick way to confirm it
answers before a launch.

With the server running, launch one participant:

```sh
CODEX=~/aisle-private/codex-0.153.4/node_modules/@openai/codex-darwin-arm64/vendor/aarch64-apple-darwin/bin/codex
uv run python tools/p3_participant_launch.py \
  --out /private/tmp/p3-participant-check \
  --bundle /path/to/policy-evidence \
  --arm history --session-id check-1 \
  --codex "$CODEX" --codex-sha256 "$(shasum -a 256 "$CODEX" | cut -d' ' -f1)" \
  --upstream http://127.0.0.1:18080/v1 --model inkling-2-mini
```

`--out` must be new and its path must not contain an arm name. It receives
`work/` (with the captured `worker.py`), `private/` (the participant record),
`launch/` (profile, attestation, `launch.json`) and `scratch/`. The command
prints one JSON object and exits 0 only when the participant reported `ok`.
The defaults are the proposed budgets: 4,500 seconds, 400,000 tokens, 200
tool calls, 32 evidence calls, and the draft prompt. Hashing the binary in
place, as above, is for a check; a registered session passes the pinned hash.

That runs one participant. A whole session, the participant followed by its
worker on the held-out chains, is one more command:

```sh
uv run --extra sim python tools/p3_session.py \
  --out /private/tmp/p3-session-check --workspace-dir /private/tmp/p3-session-ws \
  --socket-dir /private/tmp/p3s --bundle /path/to/policy-evidence \
  --arm history --session-id check-1 --seeds 1001,1002,1003,1004 \
  --codex "$CODEX" --codex-sha256 "$(shasum -a 256 "$CODEX" | cut -d' ' -f1)" \
  --upstream http://127.0.0.1:18080/v1 --model inkling-2-mini
```

It takes the launch arguments above plus `--seeds`, `--workspace-dir` and
`--socket-dir`; `--out` and `--workspace-dir` must not exist yet. It accepts at
most four seeds and gives the participant 4,500 of the session's 9,000 seconds
(`--participant-wall-s`, `--wall-s`; 9,000 is the maximum). It refuses a split
that leaves less than one full chain envelope per seed. It writes `session.json` under `--out`,
prints a summary and exits 0 only when every assigned chain was attempted;
that says nothing about whether the worker succeeded. The seeds shown are
placeholders: held-out seeds come from a registration.

Both commands execute the real front end, and the session command also starts
the simulator. A measured session still needs a registered protocol and the
owner's authorization.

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
- **One evidence answer is limited to 24,000 bytes** for the same reason: the
  front end reports a command's output in one protocol message. A longer
  answer is refused with `evidence_response_too_large` and still costs a call
  (see session run B).
- **The display must be awake while chains run.** Genesis asks macOS for a
  screen at start-up and finds none when the display sleeps; the simulator
  node then exits (see session run A). Run sessions under `caffeinate -d`.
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
| 4 | trace | as run 3; prompt with local checking | agent done, 10 min | 7 (3 refused) | 13 | 4,009 bytes; correct on a scripted request |
| 5 | history | as run 3, through the command line | failure after 39 tool calls | 13 (3 refused) | 39 | written before the failure; correct on a scripted request |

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
- **Run 4.** With the prompt naming an interpreter for its own files, the
  model wrote a stand-in controller, ran `worker.py` against it, removed the
  controller and stopped. The session metered 33,401 tokens, 12,597 of them
  generated.
- **Run 5.** The first run through the command line. The conversation reached
  the server's 65,536-token context, the last response was cut off inside a
  tool call, and the relay refused the incomplete stream. Runs 1 to 5 all used
  a 65,536-token context; later runs use 262,144.

## Session rehearsals (unmeasured, 2026-12-03)

Three runs of `tools/p3_session.py` with the same model and server settings
(context 262,144), history arm, a retained development bundle and development
seeds 402 to 405. None is a P3 session and no result here is evidence about
either arm.

| Run | Participant | Chains | Session stop |
| --- | --- | --- | --- |
| A | agent done, about 28 min, 20 evidence calls (1 refused) | 4 infrastructure exclusions | complete |
| B | failure after 58 s, 3 evidence calls | 4 not run | participant failure |
| C | agent done, about 38 min, 16 evidence calls | 1 success, 2 physical failures, 1 infrastructure exclusion | complete |

- **Run A.** The display had gone to sleep during the participant's half.
  Every chain's simulator node exited with `IndexError: list index out of
  range` from the window library's screen list, and each chain was recorded as
  an infrastructure exclusion in under a minute.
- **Run B.** The participant asked for 200 journal records in one call. The
  126 KB answer exceeded the 64 KiB protocol message limit and the session
  ended. The evidence channel now bounds an answer at 24,000 bytes and the
  prompt says to read in pieces.
- **Run C.** With the display kept awake and the bounded channel, the session
  ran to the end in 50 minutes. Seed 403 succeeded in 41 s of active time.
  Seeds 404 and 405 completed their episodes with a failed verdict. On seed
  402 the chain reached the 300 s active limit and was recorded as an
  infrastructure exclusion with the worker error `timed out`.

Two things in run C were diagnosed on 2026-12-04 from its retained records.

- **Seed 402 was a simulator stall, not a worker stall.** The worker confirmed,
  sent its deliver command and was waiting in `next`. The simulator published
  its first colour frame at 40 ms of simulated time, never published the first
  depth or segmentation frame, and the turn barrier did not advance again
  before the 300 s limit. The exclusion was the right record. The cause of the
  stall is not known.
- **Seed 403's traversal check failed on one missing trace row.** The trace
  recorder holds no row for sequence 450 of `dora-genesis/joint_state` and
  `gripper_state` (4.5 s of simulated time); every other stream is complete.
  The executor received that joint state and cited it, so the check could not
  resolve the reference and reported `trace source reference mismatch`. The
  recorder writes every input it receives, so the message did not reach it as
  an input. Where it was lost is not known. An overflow of the recorder's
  input queue (100, no backpressure, `rollout.py`) is ruled out as far as the
  logs go: dora 1.0.1 warns when a node queue or the daemon's channel drops a
  message, such warnings are captured for other nodes, and there is none for
  the recorder. The recorder skips events that are not inputs without logging
  them, so an error event for those two messages would leave no trace; that
  is a candidate, not a finding.

A rerun of seeds 402 and 403 with the mock worker
(`runs/p3-diagnose-20261204-163619`) reproduced neither: both chains succeeded
with verified traversal and complete traces. Both faults are intermittent. An
unverified traversal or a stalled simulator costs a chain its evidence, so a
registration has to say how such chains are counted.

Added 2026-12-21, after the upgrade to the Dora 1.2.0 release. The lost row is
not a one-off and the upgrade did not remove it.

- `tools/trace_gaps_audit.py` applies the chain runner's `trace_gaps` check to
  any retained run. Over the traces retained on the development Mac (165
  trace directories, 29.0 million rows, all recorded before the upgrade) it
  finds 19 missing rows in 8 directories, 7 distinct runs. Every one is a
  single row of a simulator-bridge output.
- Two 50-episode T0 expert rollouts on Dora 1.2.0 lost 4 and 7 rows of about
  1.98 million each. No node logged a drop.
- Every lost joint-state or gripper-state row, before and after the upgrade,
  falls on a tick on which the bridge also publishes camera frames. The bridge
  sends the frames first and joint state and gripper state directly after.
- A third rollout with passive subscribers beside the recorder lost one
  joint-state row at two of the three subscribers and none at the recorder,
  so the loss is in delivery and not in the recorder.
- Dora 1.2.0 publishes node-to-node outputs through zenoh with
  `CongestionControl::Drop` (`apis/rust/node/src/node/mod.rs` at v1.2.0). A
  message that finds its link still busy after zenoh's `wait_before_drop`
  (default 1 ms) is discarded, the send reports success and nothing is logged
  at warning level.
- A synthetic graph (one producer sending two image-sized and six small
  outputs per 5 ms tick for 20,000 ticks, three consumers, 160,000 messages
  per consumer, no simulator) confirms that this setting decides the loss.
  With the zenoh limits at their minimum the consumers received 76,785,
  68,085 and 70,359 messages. With the defaults they lost 1, 4 and 0, and
  under CPU load 366, 433 and 417, mostly isolated single messages and all
  without a drop message. With the limits raised (`wait_before_drop` 100 ms,
  16 real-time batches, through `DORA_ZENOH_CONFIG_OVERLAY`) under the same
  load every message arrived.

Not established: that the raised limits remove the loss in a real rollout (one
50-episode run with them lost nothing, which one run cannot show), and what
lost the rows before the upgrade, when delivery went through the daemon.
Nothing in the harness has been changed; the recorder still uses default
inputs.

Following the owner's decision of 2026-12-04, a chain that runs out its
active limit while the controller owes the worker no answer is now a
`participant_failure` instead of an
exclusion (ADR-p3-chain-shutdown). Seed 402 would still be an exclusion under
that rule: its `next` call had been open for most of the active phase.

What these show: the confined launch, relay, helper and capture work end to
end with this model, and the two server limits are required, so a
registration must bind them. What the participant-only runs do not show: a worker's behaviour on
the simulator, any difference between the arms, or reliability. One of three
completed workers was broken, and that one was written before the prompt
offered local checking. One later run is not evidence that checking prevents
such defects.
