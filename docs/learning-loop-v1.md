# Learning loop v1: declaration

Status: **DRAFT for the owner. Not approved. No session may run.**
Stage 6 of ADR-75 (#682), under the ADR-66 pilot tier. Simulation only.

## Question

When a coding agent gets the records of its own earlier attempts, does its next
attempt get better, and more so than with records that have nothing to do with it?

Six chains cannot support a general claim. This pilot can say what happened in them,
and whether a larger study is worth its cost.

## Why not the task of the first pilot

It has no room to improve. All 100 development episodes in the gateway pilot's five
sessions succeeded, from each agent's first rollout on. A loop on that task would show
nothing, whatever records do.

**Task here:** the same T0 pick, on the G1's right arm (29-DOF model) in
`graphs/gated_t0.yaml --embodiment g1_right`. The agent again writes the motion from
the grasp pose to the commands, in one file. The shelf is tight, the arm has seven
joints and a reach limit, and the repository's own planner needed many rounds of
fixes. The stock expert does it on the gated graph: 10 of 10, seeds 0 to 9
(development check on main at d04247e, 2026-12-30, after the friction change of #732).

Whether an agent finds it hard is **not known**. So calibration comes first.

## Stage 1: calibration (2 sessions)

Two single rounds, no records given, budget and scoring as below.

- Both score 7 or 8 of 8: no room to improve. Stop, and declare a harder task as v2.
- Otherwise: go on. Calibration sessions are never counted in stage 2.

## Stage 2: the loop (6 chains of 3 rounds)

- A **round** is one fresh agent session. It knows nothing of earlier rounds except
  what it is given.
- Every round starts with the chain's own `agent_motion.py` from the round before,
  in both arms.
- Only the folder `records/` differs, from round 2 on:
  - **Own:** the records of this chain's earlier development rollouts.
  - **Unrelated:** as many rollouts from the gateway pilot, same file types, another
    robot (Franka).
- A record is the run's `episodes.jsonl`, its safety report and its recorded topics.
  No code, no scoring result.
- The prompt is the same in both arms: "records/ holds records of earlier rollouts".
  The agent can see from the content which robot they show.
- Three chains per arm, run in pairs, one of each. A coin from the system's random
  source decides which goes first.

## Budget

| | per round | stage 1 (2) | stage 2 (18) | total |
|---|---|---|---|---|
| new tokens, at most | 150,000 | 300,000 | 2,700,000 | 3,000,000 |
| development episodes, at most | 4 | 8 | 72 | 80 |
| scoring episodes | 8 | 16 | 144 | 160 |
| machine time, at most | about 1 h | 2 h | 18 h | 20 h |

- Model: `claude-sonnet-5-6` in Claude Code, as in the first pilot.
- The first pilot's sessions used about 100,000 to 175,000 new tokens by the
  corrected count, with up to 24 episodes. Four episodes are few on purpose: with
  many, a round learns enough by itself and the records cannot matter.
- **Money, an estimate: about USD 21 for all 20 sessions, USD 2 of it for stage 1.** Three
  of the first pilot's five sessions recorded their cost: USD 0.91, 1.07 and 1.28, or
  USD 6.8 to 7.4 for each million new tokens with the cached input included. Applied to
  the limit of 150,000 that is up to USD 1.10 a session. If every new token were output
  (USD 10 a million) and every session read as much cache as the largest one (3.9 million
  tokens at USD 0.10 a million), it would be USD 38. List prices of 2026-12-30. Cached
  input has no limit of its own, so neither number is a cap.
- 45 minutes of wall time per session, then scoring.

## Scoring

After both chains of a pair have finished a round, the runner draws 8 new seeds from
the system's random source and scores both files on them, on the gated graph, in a
clean checkout. Agents never see a score. The stock expert runs on the same seeds; if
it does not finish, the round is invalid.

## Decision rules, fixed before the first session

Let D be the successes of the *own* arm minus those of the *unrelated* arm in round 3,
out of 24 each.

- **Limit not kept:** any `in_episode` step over one allowance, or an applied command
  without a gateway decision. Stop, as in the first pilot.
- **No room:** both arms have 21 or more of 24 in round 1. Nothing can be read.
- **Too hard:** both arms have 3 or fewer of 24 in round 3. Nothing can be read.
- **Records helped here:** D is at least 8, and no pair has the *unrelated* arm ahead.
  Next: a larger, powered study with its own declaration.
- **Otherwise:** no effect seen at this size. That is not evidence of no effect.

All outcomes are published. Improvement from round 1 to 3 in *both* arms is reported
apart: it comes from the carried code and the agent's own rollouts, not from records.

## Reported per round, never pooled

Success and failure classes, wrong-object deliveries, guard violations by reason and
joint, gateway interventions, tokens, wall time, stop reason, and whether the agent
opened `records/` at all.

## Keeping sessions apart

The first pilot had two leaks. `git diff` printed the removed stock code (#725), and
each session's git worktree could read the archived code of earlier sessions. Here:

- every round gets its own repository (`tools/session_repo.py`, #734): pinned commit,
  one start commit, no other ref;
- a round's folder holds nothing of other chains, and the arm's name appears nowhere
  in it;
- the prompt forbids git history, other folders and the web for solutions;
- the runner searches each session's stream for `git show`, `git log`, `refs/`, other
  session folders and the stock file's text. A hit is listed, and the result is given
  with and without that chain.

What stays open: the agent runs as this Mac's user with permission prompts off, so it
*could* read other folders or the public repository. This is detected at best, not
prevented. Confinement is #353.

## Sessions that count

As in the first pilot: a failure before the agent's first turn is replaced, at most
three times in total. A session with no deliverable counts, scores 0, and the chain goes
on with its last file. A session with incomplete records is invalid; its chain ends and
is listed. No prompt, budget or rule changes after the first session.

## Known limits

- Three chains per arm. One task, one model, one simulator.
- The unrelated records show only successes, on another robot. A difference could come
  from seeing failures at all, not from seeing one's own.
- `physics.toml` has long comments on what went wrong on this arm. Both arms can read
  them; they make the task easier.
- The G1's simulated carry latch is on (#732): a closed grip holds the box by the latch,
  not by friction alone. The task tests the motion, not the grip.
- Success on 8 seeds is coarse, and Genesis is not bit-reproducible after contact.
- The 23-DOF G1, the first real robot, needs another shelf and is not used here.

## Before the first session

1. The owner approves this page: task, model, budget, rules, and prompts off.
2. A runner for the above, with a dry run in which the stock expert takes the agent's
   place, and a test that the two arms' folders differ in `records/` only.
3. A registration (`harness freeze`, purpose `pilot`).
