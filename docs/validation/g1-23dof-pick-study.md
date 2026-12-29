# Can the 23-DOF G1 do the pharmacy pick? (simulation study, 2026-12-28)

Work order 5 of [ADR-71](../decisions/ADR-71.md). Kinematics and Genesis only. **Not
hardware evidence**, no gate, no change to the frozen scene.

**Answer.** Not with today's shelf: straight down, the arm reaches none of the slots
unless the waist turns by 85 to 135 degrees. It can with another shelf: boxes on an
arc, each turned to face the arm, grasped from the front at 15 degrees below the
horizontal, with the waist still. In simulation it lifts the boxes reliably, but with
realistic box errors about one in six lands tilted, so the grip needs work.

## Assumptions

- Model: the arm of `g1_23dof_rev_1_0` has the same joints as the vendored 29-DOF
  arm up to the wrist roll, so the study uses the vendored file without wrist pitch
  and wrist yaw. The unit's real model is not known yet.
- Gripper: a Dex1 at the wrist, centre 0.139 m from the wrist roll. This is a guess. The picks
  hold the box 12 mm beyond that point.
- Torso upright and fixed. Box positions known. No camera, no guard, no delay.

## Why today's shelf does not work

The wrist roll turns the hand about its own axis and does not move the grasp point.
Four joints are left for four numbers: three of position and the approach angle. The
heading then follows from the position. `tools/g1_reach.py slots`:

| | waist still | waist free |
|---|---|---|
| straight down (90 deg) | 0 of 25 box and slot pairs | 20 of 25, waist turned 85 to 135 deg |
| 15 to 60 deg, within 10 deg of the box's face | only the slot nearest the right hand | that slot, and one more in part |

The 29-DOF arm has two more wrist joints, which is why it can use this shelf.

## A shelf that does work

At one approach angle with the jaw level, a box stays upright from shelf to tray even
though its heading changes. `tools/g1_arc_pick.py` holds a layout found by a search over
positions whose approach does not sweep a neighbour:

| slot x, y (m) | 0.24, -0.40 | 0.30, -0.26 | 0.34, -0.02 | 0.26, 0.10 | 0.12, 0.12 |
|---|---|---|---|---|---|
| box faces (deg) | -22 | 10 | 45 | 70 | 104 |

Shelf surface at 0.87 m, tray at (0.05, -0.46). The left arm has to hang down and a little
out: at its default pose it points into the last slot.

**Contact picks**, no carry latch, five boxes present, every box in every slot, 5 substeps.
The layout was fixed before these runs, and each group of 25 has new random errors.

| boxes | arm gains | on the tray |
|---|---|---|
| exactly in place | real driver | 25 of 25 |
| off by up to 10 mm and 8 deg | real driver (kp 60, kd 1.5, exact gravity torque) | 83 of 100 |
| off by up to 10 mm and 8 deg | simulator profile | 23 of 25 |

All of these boxes were lifted and no neighbour moved. The failures come afterwards: the
box swings about the pads while it is carried and lands tilted. It depends on the box:

| ibuprofen | amoxicillin | metformin | cetirizine | omeprazole |
|---|---|---|---|---|
| 10 of 20 | 15 of 20 | 18 of 20 | 20 of 20 | 20 of 20 |

**Friction** of the boxes, driver gains, same box errors, 25 picks each:

| 1.2 | 0.8 (100 picks) | 0.6 | 0.5 | 0.4 |
|---|---|---|---|---|
| 25 | 83% | 11 | 5 | 6 |

The 0.8 is a setting, not a measurement (#721). So pads and cartons decide whether this
works on the robot.

## Camera error and body sway

A camera that is mounted slightly wrong, and a body that sways, both put the hand beside
the box. 25 picks per row, driver gains, boxes exactly in place. No neighbour moved.

| the hand misses by | on the tray |
|---|---|
| nothing | 25 |
| 10, 15 or 20 mm, any horizontal direction | 18, 18, 20 |
| 30 mm | 13 |
| 10 or 20 mm too low | 25, 25 |
| 10 or 20 mm too high | 15, 11 |
| box turned by up to 20 deg | 24 |
| sway of 5, 10 or 20 mm at 0.5 Hz | 22, 22, 21 |
| 10 mm sideways, 5 mm high, 3 deg, 5 mm sway, all at once | 16 |

**What this says.** The hand still finds and lifts the box with a miss of up to 20 mm. But a
miss of 10 mm already costs about a quarter of the picks, because the box is then held off
its middle and swings. There is no error size here that is free. Too high is much worse
than too low. At a camera distance of 0.7 m, one degree of tilt error alone is 12 mm.

The grip is what has to improve first: a pad with more friction (25 of 25 at 1.2 with box
errors), or a lower grasp point, which these rows suggest and which has not been tested
with box errors.

The miss is the same for the whole pick and affects the tray position too; where the arm
is near a joint limit (under 2 percent of the path) it is not exactly the size stated.
Sway is a sine in one horizontal direction that moves the hand; a real body also tilts and
reacts to the arm. How much a standing G1 sways has not been measured.

## Correction

An earlier version of this page, in the same pull request, said 98 to 100 of 100 picks and
a tolerance of 15 mm. Both were wrong. The left arm pressed on the thigh and twisted the
waist by up to 0.4 rad, and the scene's single 10 ms step is too coarse for contact. In the
corrected setup 5 and 10 substeps gave the same result in all 25 picks compared; 1 differs. The tool now stops if the
waist moves. The frozen scene uses that single step too, so contact grasps recorded with
it need the same check.

## Limits

- In the last slot a finger touches the torso in every pick. That slot has to move before
  this layout is used on a robot.
- The arm's own control torque peaks at 1 to 4 Nm with the driver's gains. The gravity torque comes on top, up to 6.5 Nm. Both together are far from the
  25 Nm limit.
- The layout depends on the gripper length. The same positions have paths at 0.139 and
  0.16 m, not at 0.10, 0.12 or 0.18 m. The reach itself does not: an arc exists for 0.10
  to 0.22 m, so another gripper needs a new search, not a new idea.
- Boxes stand on separate small boards here. A real shelf would be curved or stepped.
- The camera, detector, guard and episode logic have not been run on this layout.

## What the owner has to decide

1. Whether the first station gets an arc-shaped shelf like this one.
2. The model and the gripper (Unitree's answer, with #706).

After that: a frozen `g1_23` profile with its own limits and guard envelope
(`env-change`), then the normal expert graph on it.

## Reproduce

```
uv run python tools/g1_reach.py slots --waist
uv run python tools/g1_arc_pick.py plan
uv run --extra sim python tools/g1_arc_pick.py contact --gains driver --rotate 0 \
  --seed 8000 --offset 0.01 --turn 8
# camera error and sway: --rotate 0 to 4, --seed 8090 + rotate
uv run --extra sim python tools/g1_arc_pick.py contact --gains driver --rotate 0 \
  --seed 8090 --miss 0.015 --miss-z 0.0 --sway 0.0
```
