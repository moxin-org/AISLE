# P3 private Dora host

`aisle.harness.p3_dora_host` lets the existing isolated worker launcher retain
child-process ownership while Dora handles task transport in another process.
The controller wraps `TaskSession` around `TaskLink`; the trusted host wraps
`DoraTaskTransport` around its lockstep `Node`. Authored code continues to see
only the original framed task/evidence RPC.

The caller creates a fresh, short Unix socket path and supplies a private token,
session ID, candidate SHA-256, an active timeout of at most 300 seconds and a
separate startup bound of at most 600 seconds. Controller socket operations run
on the startup deadline until the first task event and on the active deadline,
counted from that event, afterwards (ADR-p3-chain-deadlines). Partial, oversized, ambiguous,
wrong-session or malformed messages fail closed. On timeout, the existing worker
supervisor kills and reaps its owned child even if the host remains blocked in
`Node`. The caller also owns graph startup, timeout, cleanup and retained evidence.
Socket removal checks the original filesystem identity before unlinking it.

If macOS refuses a worker process-group signal, the supervisor retains an
explicit cleanup failure and does not claim success. It still tries to terminate
and reap the owned child directly, with a five-second cleanup bound. Unresolved
group ownership remains visible in the terminal record.

The trusted host entry point accepts `--config` and `--config-sha256`. Its exact
JSON configuration binds the socket, private token, session and candidate,
producer epoch, both timeouts, output receipt and fixed adapter source hashes. Config
and source checks precede Dora attachment and repeat at normal completion.
Outputs remain the fixed public task requests and controller-owned feedback.
The receipt reports zero measured
sessions and leaves guard traversal unverified.

The existing launcher's service factory is called after the actual OS audit.
A graph owner can start the trusted host there, accept its authenticated channel
and provide the task service before the confined worker is spawned. Private
configuration, sockets, graph files and receipts must remain outside every
worker-visible root; the native acceptance fixture tests direct socket denial.
Use a fresh unpredictable token for each real launch. Fixed tokens in tests
are synthetic fixtures, not production credentials.

`tests/accept/test_p3_dora_host_acceptance.py` exercises actual confined history
and trace workers through native Dora using synthetic reset, dialogue and
executor completion. A third case leaves the host waiting indefinitely for a
new turn; the controller times out and reaps the worker. The fixture separately
cleans the graph and checks for remaining processes scoped to its directory.
It does not start physics or call a provider. The [decision record](decisions/ADR-p3-private-dora-host.md)
explains why ownership stays in the controller.

## Chain end and shutdown

The rollout client's post-verdict cleanup reset ends participant input: the
worker sees input end, not a new reset epoch. Host receipts name how the
session ended (`termination`: `coordinator_closed`, `cleanup_acknowledged` or
`controller_closed`) and always carry `physical_completion: "unknown"`. The
controller can stop a live host with `TaskLink.shutdown(reason)`; that receipt
has `ok: false`. `aisle.harness.p3_chain_outcome` composes host, session and
worker records with the private verdict records, binds one candidate across
all chains, and charges startup, active, acceptance and cleanup time to
separate limits. See the [shutdown decision](decisions/ADR-p3-chain-shutdown.md).

This component does not admit a production graph or a measured P3 session.
Fixed-skill guard capture, the launcher that measures the four phases, the
frozen session envelope, protocol resources and independent scoring remain to
be integrated. Transport exhaustion alone is not a successful
physical outcome or an infrastructure-versus-agent classification.

## Controller stop and chain records from retained files

A controller call that times out no longer closes the link. The link refuses
further task traffic but stays reachable, and leaving its `with` block sends
the host a `close` with a named reason (`controller-exit`,
`controller-failure`, `controller-timeout`) under a two-second bound. The host
then records `termination: controller_closed`. A timeout that lands mid-frame
can still lose the acknowledgement; the controller reports that as not
acknowledged, never as acknowledged.

`p3_chain_outcome.load_chain` assembles one chain record from the files the
controller retained: the host's result, the session `summary.json` and the
confined worker's `result.json`. The supervisor's `client.returncode` is the
worker exit the outcome judges. A receipt that was never written (a killed
host or worker) is a retained `infrastructure_exclusion` with
`receipt missing`; it cannot hide a private physical failure. A corrupt
receipt, or one for another candidate, is refused rather than counted.
A chain that reaches its active limit with no call open, or with one open
for less than 60 s (`open_call` in the session summary), is a
`participant_failure`; one behind a call that went unanswered for longer
stays an exclusion
(ADR-p3-chain-shutdown, amended 2026-12-04).

All three receipts are written whole or not at all (`write_once`): the bytes
go to `<name>.partial`, are synced, and are then linked to the final name,
which also refuses to replace a receipt that already exists. A process killed
while writing therefore leaves only the partial file, and the chain closes as
`receipt missing`. The filesystem must support hard links; where it does not,
every receipt write fails and every chain closes as `receipt missing`.

## Reset and goal change during active motion

Both are covered through the shipped path (`run_host`, the transport, the
socket, `TaskLink`, `TaskSession`), in `tests/unit/test_p3_host_faults.py`
with a scripted node and in `tests/accept/test_p3_dora_host_faults.py` over an
actual Dora graph with no simulator:

- A reset while a motion is outstanding starts a new epoch with no active
  motion. The old motion's `plan_done`, arriving afterwards, is not surfaced.
- A new goal while a motion is outstanding is accepted and can be confirmed,
  but its motion request is refused until the previous motion returns. The
  graph receives feedback phase `waiting_previous` in between; the worker sees
  only the refusal and the still-active previous motion in its state.

Neither case says anything about what the robot physically did.

