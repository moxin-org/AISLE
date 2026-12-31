# ADR-77 — the driver stops the arm, alone, and a hold is not a release

Status: ACCEPTED 2026-12-29 (owner; PR #735). Issue #562. Adds SPEC 560 and HWP-21 to
HWP-23 in SPEC 520. The code follows in the amendment below.

## Why now

The issue was put off on 2026-09-10 until SPEC 460 was accepted or hardware was near.
SPEC 460 was accepted on 2026-12-09, and its gateway now runs in front of the G1
driver, so a halt has a producer.

Four specs ask for a stop (THR-7, SEM-6, HWP-10, SPEC 470) and none says what it is.
The G1 driver has only one: on an expired lease, a stale robot state, a wrong station
or a command that runs away it ramps the arm's weight to zero. That hands the arm back
to Unitree's controller. What the arm then does, with a box in the hand, is not ours
to decide and has not been measured. It is the right end for a dead process. It is
not a controlled halt.

## Decision

1. **The driver carries out the halt alone.** The issue proposed that every motion
   node declares a bound and consumes `halt`. Agents write those nodes (ADR-75), so
   a stop must not need them. That removes the manifest field, the per-node bounds and
   the graph-wide maximum: there is one bound, the driver's.
2. **One kind of halt: come to rest, then hold.** `retract` is dropped, because it
   moves a loaded gripper through a scene that has just gone wrong. `decelerate` is
   how the arm comes to rest, not a separate choice.
3. **Hold and release are different outcomes** and are reported as such. A release
   never counts as a hold.
4. **Rest is measured.** `halt_done` carries the time the joints were seen to stop.
5. **A halt ends the episode** (ADR-64). Nothing resumes it.

This answers the issue's open questions: 1, no `retract`; 2, ADR-64; 3, one bound per
driver, so a failed drill points at the driver.

## What the owner should check

- **Holding needs power.** If the arm presses on something when it halts, it keeps
  pressing, up to the driver's 9 Nm lead limit. The alternative is to release, which
  drops or swings the load. The draft chooses to hold; the physical emergency stop
  stays the way to cut torque, and stays outside AISLE.
- A `halt` that cannot be parsed also stops the arm.
- The pinned bound has no value yet. It can only come from the station.

## SPEC 470 is not edited

ADR-64 wants the halt id in the SFE-2 list. That file's bytes are pinned by the
registered held-command study (`sfe-held-command-ablation-v9`), and a text change alone
is not worth a successor. HLT-2 states the duty; the SFE-2 list follows when the ledger
code changes.

## Not decided

The operator's stop node and its input device; whether the guard should halt after
repeated violations; the bound itself.

## After acceptance

Driver halt with loopback fixtures (HWP-23), the gateway as producer, the validator
rule with bad-corpus graphs, the G1 station manifest field. The PR that does this
removes the six waivers in `tools/trace_waivers.toml`.

## Amendment 2026-12-29 — the G1 driver halts and holds

`src/aisle/hardware/halt.py` keeps what was asked and answered, `g1_driver.py` stops and
holds, `gated_g1.py` adds the gateway as a producer, `validate.py` has HLT-3, and the station manifest has `stop_bounds` (HWP-21). Five of the six waivers
are gone; HWP-22 is a drill on the robot.

**Where the text left a choice** (CON-15)

1. **A halt needs no lease.** The lease is about the command stream, and a halt is for
   when that has failed. An arm held by a halt stays held without commands. An arm
   whose lease had already ended when the halt came is `released`. Stale robot state
   or a wrong station end a hold at any time.
2. **An arm the driver never had is not taken.** It is reported as `released`.
3. **During the takeover or a reset** the driver goes to its full weight and holds. A
   part of the weight would leave the arm to two controllers.
4. **The hold yields.** The reference stays where the halt found it and follows only an
   arm that is pushed further than the 0.15 rad lead, so nothing springs back. If a
   reset was already letting the arm go, it is held where it is at the halt.
5. **The gripper** keeps its command if it stands still, because writing back the
   measured position would let go of a box. If it is moving, it stops where it is. A
   command that had not been sent yet is dropped, and an opening sent in the last 0.1 s
   that the fingers do not show yet is taken back.
6. **Rest** is no joint moving faster than 0.02 rad/s over 0.1 s, from fresh states. The
   time reported is the end of that window, so it is late by up to 0.1 s, never early.
   A halt that comes while the arm is already held needs rest seen after it came.
7. **`not_stopped`** comes after `AISLE_G1_HALT_TIMEOUT_S` (2 s). That is how long the
   driver looks, not the station's bound, which still has no value.
8. **A hold that is lost is answered a second time**: as `released` when a fault ends it,
   as `not_stopped` when the arm is moved more than 0.05 rad from where it was held. The
   last answer to an id counts. A reset or shutdown after `held` takes nothing back.
9. **`gated-g1` satisfies HLT-3 without an edge**, because its gateway runs in the same
   process and halts the driver by a call. The exemption goes by node id. Its graph
   still has to publish `halt_done`.
10. **The gateway halts when it can no longer record.** Before, the arm was let go once
    the lease ended. A refused or silent command stream still ends in a release.
11. **Producers go by name**, not by origin: the four of HLT-1. Several get one input
    each (`halt_1`, `halt_2`); a merge node is refused, because it could pass on what an
    agent asked for. The semantic gateway's manifest says `agent-authored`, so it has to
    change before that node may ask for a halt.

**For the owner.** A reset ends a halt, and the validator does not say who may send a
reset. An agent's graph could halt, reset and go on. SPEC 560 says "until a reset" and
names no sender.

**Not done.** The SO-101 driver has no halt, so the validator now refuses every graph
that uses it. No operator stop node exists, the budget-guard and the semantic gateway do
not ask for a halt, and the plain `g1-driver` has no gateway to halt it, so it is
refused as well. The exposure ledger (SPEC 470) has no hardware rows yet; until then the
halts are in the gateway's receipt file. HWP-23's rule on credit is a function
(`stop_credited`) that nothing calls yet.

**Checked.** Loopback arms, the simulated arm of the calibration rehearsal, and a live
dataflow whose halt producer exits at once. `hardware_dry_run` only: none of its times
may be entered as a stop bound.

## Amendment 2026-12-29 — only the operator ends a halt

**Decision** (owner, 2026-12-29). After a halt, only the operator may reset (HLT-4).
Until now any node could send the `reset` that ends one, so an agent's graph could halt,
reset and go on.

**Why a topic of its own.** A driver sees a message on an input, not who sent it, and
the plain `reset` is also what re-arms the driver after a lease ended (TC-6) and what a
rollout sends between episodes. With `operator_reset` the graph shows who may end a
halt, the validator can check it, and those uses of `reset` stay as they are.

**Why it names the halt.** A reset that was sent before the halt, or for an earlier one,
must not end a hold the operator has not seen.

**What it does not cover.** Whoever stops the driver's process still ends the hold, and
the arm is let go. The physical stop is unchanged. The message's `operator` field is a
record, not a proof of identity.

**Not done.** Text only. The driver still ends a halt on a plain `reset`, and no operator
stop node exists. HLT-4 is waived until the code lands; it has to land before an arm is
powered.

## Amendment 2026-12-30 — the operator reset and the operator's keyboard

HLT-4 is in `halt.py`, `g1_driver.py`, `gated_g1.py` and `validate.py`, and
`operator_stop.py` is the operator stop node. Its waiver is gone.

**Where the text left a choice** (CON-15)

1. **The node joins a running graph** (`path: dynamic`), because a node that dora starts
   is a background process of its terminal and cannot read the keys. The validator
   accepts `dynamic` for this one manifest id and no other.
2. **Every key halts**, Ctrl-C and Ctrl-Z too. The exceptions are the letters of `reset`,
   Enter and backspace, and only from when the driver says that it is halted until the
   reset is sent. What is typed is forgotten when another halt is answered.
3. **Leaving halts**, however it happens: a closed window, a signal, a fault. The program
   sends first and prints afterwards, because printing to a closed window fails. It then
   waits for the answer.
4. **The reset names the newest halt**, and that has to be answered. The text asks for any
   answered halt of the hold; with an older one the operator would end a stop that they
   have not seen.
5. **A null `halt_id` names a halt that could not be parsed**, because that is what its
   answer carried. Without this no reset could end such a hold.
6. **After the operator's reset the arm is let go and stays let go** until a plain `reset`
   re-arms the driver, as after a lease that ended. Otherwise the next command, 10 ms
   later, would take the arm back while the operator supports it, and whatever the halt
   was for may still be sending. A halt during the release takes the arm back into a hold.
7. **An `operator_reset` needs a name in `operator`** and is ignored without one. It goes
   into the gateway's receipt file, and so do the resets that were refused or ignored.
8. **`bridge_info` carries `halted`**, and that is how the console confirms a reset.
9. **After a lost record** the operator's reset still lets the arm go, and nothing moves
   again (THR-7).

**What it does not do**

- It proves a terminal, not a person. A process of the same user can open a terminal, or
  join the graph under the node's id while the operator's console is not there.
- Nothing requires that the console runs before the arm moves. The graph works without
  it. The procedure asks for it; a start condition would need a requirement of its own.
- Any node may send the plain `reset` that re-arms the driver after the operator has let
  the arm go. HLT-4 limits who ends a halt, not who starts the next motion.
- It is no safety stop. It needs the computer, dora and the driver; the physical stop
  needs none of them.

**Checked.** Loopback arm, with the console in a real pseudo-terminal in a live dataflow.

## Amendment 2026-12-30 — no operator, no motion

**Status: DRAFT for the owner.** Text only (HLT-5 to HLT-7). It closes two gaps that the
amendment above left open: the arm could move with no operator's console running, and any
node could re-arm the driver after the operator had let the arm go.

**Decision asked for**

1. **The console has to be there before the driver takes the arm** (HLT-5). It says so
   five times a second, and the driver believes it for one second.
2. **A console that vanishes halts the arm.** This goes one step beyond the request.
   Closing the window sends a halt today; a killed or frozen console, or a lost link,
   sends nothing, and the arm would go on with nobody able to stop it. A hold, not a
   release, for the reasons above.
3. **Only the operator arms** (HLT-6): at the start, and after every release, whether by
   the operator, an ended lease, a stale state or a fault.
4. **A plain `reset` still works between episodes** while the driver is armed. Once the
   driver has disarmed, it changes nothing. (The G1 answers every plain `reset` with a
   refusal, because it cannot teleport, and re-arms all the same. That ends.) If the
   operator had to arm for each episode, it would become a habit and no longer a
   decision.

**Why the arm message names the release.** One that was typed before a fault must not
clear a fault that the operator has not seen. HLT-4 names the halt for the same reason.

**What it costs.** A run stops at every ended lease until the operator arms again; today
the next `reset` goes on. Each loopback graph and the calibration graph need an operator
stop node, and their tests one that plays it.

**What it does not do.** `operator_present` says that the program runs and can read keys,
not that a person looks at the arm. It is not a dead-man switch, and it is no safety
stop. The two times, 0.2 s and 1 s, are chosen, not measured; on a loaded computer a
false halt is possible, and it is the safe side. Another process of the same user can
still pretend to be the console.

**Not done.** No code. The three waivers go with it, and it has to land before an arm is
powered.

## Amendment 2026-12-30 — the operator arms the driver

The code for HLT-5 to HLT-7. `arming.py` keeps who is there and which release the driver
is in, `g1_driver.py` and `gated_g1.py` ask it, `operator_stop.py` says that it is there
and has the word `arm`, `validate.py` has OPERATOR_UNWIRED and OPERATOR_INPUT_FORBIDDEN.
The three waivers are gone.

**Where the text left a choice** (CON-15)

1. **A driver that is armed but does not have the arm is disarmed when the operator
   leaves.** There is nothing to hold, and whoever comes back arms again.
2. **A gap is noticed before it is closed.** A console that comes back after more than a
   second does not hide that it was away, even if no tick had seen it.
3. **Another fault during a release is another release**, with a new `disarm_id`.
4. **A halt while the operator's own reset is letting the arm go still takes it back into
   a hold.** The arm has not been let go yet, and the operator who presses a key then sees
   it drop. After any other release a halt does not take it, as before, and not either
   when the operator has armed meanwhile but no command has come.
5. **Arming looks at the robot's state at that moment**, and the gated driver refuses when
   it can no longer record (THR-7).
6. **The console sends every 0.15 s**, because CON-4 keeps JSON topics below 10 Hz.
7. **`arm` and Enter** is typed like `reset`, only while the driver says that it is
   disarmed. The letters of the word do not halt then; every other key does.
8. **The calibration refuses an arm that is away from home before it is armed**, so that
   nobody has to arm to see the refusal.

9. **One console serves one driver**, under the id `operator-stop`, with `path: dynamic`
   and inputs named `halt_done` and `bridge_info`, because the program knows no others.

**Checked.** Loopback arm in live dataflows: a real console in a pseudo-terminal, one that
is killed with SIGKILL, and graphs with no operator, in which nothing moves.
`hardware_dry_run` only.

## Amendment 2026-12-30 — the SO-101 driver halts and holds

`so101_driver.py` has HLT-1, HLT-2 and HLT-4 to HLT-6. What does not depend on the arm
moved out of `g1_driver.py` into `operated.py`, and both drivers use it.

**Where the text left a choice** (CON-15)

1. **To let go is to switch the motors off.** The SO-101 has no other controller that
   could take the arm, so it drops. The operator supports it, as the console says before a
   reset. It happens at once; there is no weight to ramp.
2. **The hold is the last goal**, which is at most 0.05 rad ahead of the arm, and it is
   written again as it was. It does not yield to a push as the G1's does. A goal that
   follows the measured arm would let a loaded arm sink a little further each tick.
3. **The motors are off until the first command after `arm`.** lerobot's own `connect()`
   ends with them on, so the driver does not use it. Each motor confirms the measured
   position as its goal before they go on.
4. **No answer from the motors for 0.3 s is a stale robot state** and ends a hold as
   `released`. The driver switches off every motor it can still reach. One that it cannot
   reach keeps its last goal by itself; the answer and `bridge_info` then say that the
   motors may still hold, the driver tries on, and it cannot be armed. The time is longer
   than the G1's, because one lost packet costs lerobot 0.05 s and to let go drops the arm.
   A motor that switched itself off ends a hold in the same way; it is looked for on every
   tick of a halt, because a position read does not show it.
5. **An arm without a matching calibration is refused.** lerobot would ask on a keyboard
   that a node does not have.
6. **There is no lease.** When the commands stop, the arm goes to the last one and stays
   there, as before. The operator can halt it, and a console that is gone halts it.
7. **A plain `reset` changes nothing**, as before; it is only refused with another reason
   while halted or disarmed.

**Not done.** The validator still refuses every graph with this driver, for one reason:
the actuation gateway cannot halt it (HLT-3). It needs a gated SO-101 driver, as
`gated-g1` is for the G1.

**Known limits.** The driver limits each step from the measured arm, so an arm that hangs
more than 0.05 rad below its goal under a load would sink while it follows commands. That
was so before, and only the station can show whether it happens. Rest is judged at 0.002 rad
over 0.1 s, and one encoder step is 0.0015 rad: a real arm that jitters by two steps would
be reported as `not_stopped`. A motor that is overloaded and only pushes less is not seen;
lerobot's reads drop the fault that a motor reports. A stop signal between the making of an
answer and its sending loses that answer, for the G1 too.

**For the owner, before a real arm.** After `arm` the arm goes to where the commands point,
at up to 5 rad/s: the driver's step allows that, and the guard's limit for this arm is the
10 rad/s of the vendor's model (the G1's is 2). A slower limit belongs in `env/limits.toml`,
which needs human review (CON-7).

**Checked.** Loopback arm, with the console in a pseudo-terminal in a live dataflow, and a
stand-in for lerobot's motor bus. `hardware_dry_run` only.

## Amendment 2026-12-31 — the gateway in front of the SO-101

`gated_so101.py` is `so101-driver` with the SPEC 460 gateway in the same process, as
`gated-g1` is for the G1. What the two share moved to `hardware/gated.py`; the G1's gated
driver behaves as before. The validator now accepts an SO-101 hardware graph with this
driver (HLT-3); the plain `so101-driver` is refused as before.

**Where the text left a choice** (CON-15)

1. **The motors go on only with the arm measured within 0.05 rad of home**, for a joint or
   a gripper command. The guard asks the same (BG-6), but not again while a producer keeps
   sending, and this arm drops when it is let go. Without the check it would be driven from
   where it fell to where it had been.
2. **Every arming starts the gateway from home again.** The G1's gateway keeps its reference,
   because that arm stays where it was left.
3. **Without a good joint command for 0.2 s the arm stops** at the last goal its motors have
   and is held there (THR-7). It is not let go, because it would drop. The next good command
   moves it on.
4. **The gateway waits for the arm.** It allows 10 rad/s and the driver 5, an arm can be
   stuck, and a lost cable stops it for a moment. The driver goes straight to the newest
   target, so a target far ahead means a way that nobody planned or checked. While the
   reference is more than 0.2 rad from the measured arm, a good command is recorded as
   `held_back` and moves nothing further. The target is then at most 0.3 rad ahead, which
   is what the G1 driver allows. A producer that goes on faster than the arm can follow
   and then stops sending leaves the arm short of its end.
5. **Motors that do not come on within 0.2 s, with no further command, are switched off**
   and the driver is disarmed.
6. **A plain reset drops no waiting command**, because it changes nothing on this driver.

**What this means at the station.** The operator has to bring the arm to home by hand, all
five joints within 0.05 rad (3 degrees), and keep it there until the first command after
`arm`. Home is the middle of every joint, with the arm stretched out. Whether the gears hold
it there without help is not known. And a motion that pauses for more than 0.2 s away from
home does not go on behind the guard: BG-6 assumes that a driver has then let go, which this
one has not. The operator then ends it with a halt and a reset, and starts again from home.
Changing either is a change of SPEC 080 and of the frozen guard.

**Not done.** No SO-101 hardware graph is committed. The speed limit of the amendment above
is still open. The exposure ledger has no hardware rows, and HWP-22's drill needs a robot.

**Checked.** Loopback arm, in unit tests and in a live dataflow with the console in a
pseudo-terminal, behind the guard with its start check on: the gateway refused nothing the
guard let through, and the driver took exactly what was released. `hardware_dry_run` only.
