# SO-101 hardware phase: exact execution procedure (HWP-20, SPEC 520)

Blocker: no SO-101 station is available. Every step below is `pending`
until measured on the pinned station; `harness hardware dry-run` prints the
checklist with live statuses and refuses to mark a later step passed while
an earlier one is not.

| step | what | passes when | artifact |
|---|---|---|---|
| 1 | acquire and inventory the station | `station-manifest.json` validates with no `hardware_pending` field (HWP-1) | `docs/hardware/so101/station-manifest.template.json` filled |
| 2 | inspect and anchor the workspace; verify the physical estop | anchoring and estop rows signed in the safety case (HWP-9) | `safety-case.template.json` filled and signed |
| 3 | pin firmware, software, power, USB topology | hashes present in the station manifest | station manifest |
| 4 | measure motor, workspace, camera, and time calibration; verify independently | motor artifact (HWP-2) and workspace artifact (HWP-3) validate; raw records regenerate them (HWP-4) | `calibration-procedure.md` outputs |
| 5 | sign the safety case and preflight checklist | every preflight item `passed`; three roles named (HWP-9) | safety case |
| 6 | no-load and representative-load limit checks | drill records retained with traces and final state (HWP-10) | drill records |
| 7 | halt drill from the limit velocity without and with a load (HWP-22; needs `stop_bounds` in the station manifest), watchdog, lease, held-command, estop, power-loss, evidence-sink drills | each drill retained with operator action and stop latency (HWP-10) | drill records |
| 8 | freeze the physical scorer and measure fidelity | scorer contract (HWP-13) plus independent audit estimate | `scorer-contract.json` |
| 9 | freeze reset and intervention protocols | `reset-intervention-protocol.json` frozen (HWP-11) | protocol |
| 10 | freeze the physical protocol | `physical-protocol.template.json` filled; registered with `harness freeze` (HWP-14) | registration |
| 11 | run the paired physical task instances in randomized blocks | analyzer report over retained trials (HWP-15, HWP-18) | report |
| 12 | blinded live-fault cell if the claim is kept | #348/#349 sealing followed (HWP-17) | sealed record |
| 13 | regenerate the analyzer report and sim-to-hardware deltas | `harness hardware report` from raw records (HWP-18) | report |
| 14 | update the claim matrix and public status | rows move off `hardware_pending` only with retained evidence (HWP-16, HWP-19) | `docs/claim-evidence.yaml` |

A `halt` (SPEC 560) holds the arm with its motors on until the operator's reset. **To let
go of this arm is to switch its motors off, and it then drops.** Support the arm and the
load before `reset`, before the graph is stopped, and before the driver is started, because
the driver switches the motors off first. It also lets go when the motors do not answer for
0.3 s, or when one of them has switched itself off; motors that cannot be reached then keep holding by themselves, and the driver says
that they may. The operator's keyboard is `src/aisle/nodes/operator_stop.py`, used as in
`docs/hardware/g1/execution-procedure.md`: nothing moves before `arm` and Enter, and every
other key halts. It is no replacement for the physical stop.

After `arm` the arm goes to where the commands point, at up to 5 rad/s: keep clear of it.

A hardware graph uses `gated-so101`, the driver with the actuation gateway inside; the
validator refuses the plain one. It switches the motors on only while every arm joint is
within 0.05 rad of home (all joints at zero, the arm stretched out). So before `arm`, bring
the arm there by hand and keep it there until it holds itself.

To check on the station before the first motion: that the gripper reads 0.0 when open and
1.0 when closed, that each joint reads zero at the middle of its range, and how far the arm
drops when it is let go. Also what a motor does when it is overloaded: the driver sees one that
switched itself off, not one that only pushes less.

Roles on equipment day: physical safety operator (estop authority),
trial conductor (start/stop authority), software controller (torque
enable and evidence sink). One person may not hold all three.
