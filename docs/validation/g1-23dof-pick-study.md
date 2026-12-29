# Can the 23-DOF G1 do the pharmacy pick? (simulation study, 2026-12-28)

Work order 5 of [ADR-71](../decisions/ADR-71.md). Kinematics and Genesis only. **Not
hardware evidence**, no gate, no change to the frozen scene.

**Answer.** Not with today's shelf: straight down, the arm reaches none of the slots
unless the waist turns by 85 to 135 degrees. It can with another shelf: boxes on an
arc, each turned to face the arm, grasped from the front at 15 degrees below the
horizontal, with the waist still.

## Assumptions

- Model: the arm of `g1_23dof_rev_1_0` has the same joints as the vendored 29-DOF
  arm up to the wrist roll, so the study uses the vendored file without wrist pitch
  and wrist yaw. The unit's real model is not known yet.
- Gripper: a Dex1 at the wrist, grasp point 0.139 m from the wrist roll. This is a guess.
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

Shelf surface at 0.87 m, tray at (0.05, -0.46). The left forearm has to hang down: at its
default pose it points into the last slot.

**Contact picks**, no carry latch, five boxes present, every box in every slot, boxes
displaced by up to 10 mm and turned by up to 8 degrees. The layout was fixed before these
runs; each cell has new random errors.

| arm gains | on the tray | a neighbour moved more than 5 mm |
|---|---|---|
| simulator profile | 98 of 100 | 0 |
| real driver (kp 60, kd 1.5, exact gravity torque) | 100 of 100 | 1 |

**Margin**, 25 picks per cell:

| box friction | 0.8 | 0.6 | 0.5 | 0.4 | 0.3 |
|---|---|---|---|---|---|
| simulator gains | see above | 25 | 20 | 6 | not run |
| driver gains | 25 | 24 | 19 | 7 | 2 |

Below 0.6 the boxes are still lifted but slip in the jaw while they are carried. The 0.8
is a setting, not a measurement (#721), so pad and carton friction decide whether this
works on the robot. With box errors of 20 mm: 24 of 25.

## Camera error and body sway

A camera that is mounted slightly wrong, and a body that sways, both put the hand beside
the box. 25 picks per row, driver gains, boxes exactly on their slots:

| the hand misses by | on the tray | a neighbour moved more than 5 mm |
|---|---|---|
| nothing | 25 | 0 |
| 10 mm, any horizontal direction | 25 | 0 |
| 15 mm | 25 | 0 |
| 20 mm | 23 | 0 |
| 30 mm | 9 | 5 |
| 10 or 20 mm too low | 25, 25 | 0, 0 |
| 10, 20 or 30 mm too high | 25, 24, 22 | 1, 2, 5 |
| box turned by up to 10 or 20 deg | 25, 25 | 0, 0 |
| sway of 5, 10 or 20 mm at 0.5 Hz | 25, 25, 24 | 0, 0, 1 |
| sway of 10 mm at 1 Hz | 24 | 1 |
| 10 mm sideways, 5 mm high, 3 deg, 5 mm sway, all at once | 25 | 0 |

**What this asks of the robot:** camera calibration, perception, arm tracking and sway
together must stay within about 15 mm at the box. At a camera distance of 0.7 m, one
degree of tilt error alone is 12 mm. So the camera's direction has to be known to well
under one degree, or be corrected near the box.

The miss is the same for the whole pick and affects the tray position too. Sway is a
sine in one horizontal direction that moves the hand; a real body also tilts and reacts
to the arm. How much a standing G1 sways has not been measured.

## Limits

- The boxes tilt by up to 33 degrees while carried: they swing about the pads. They
  stand upright on the tray at the end.
- With the simulator's stiff gains two shoulder joints touch their 25 Nm limit. With
  the driver's gains the highest peak was 18 Nm.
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
  --seed 3000 --offset 0.01 --turn 8
# camera error and sway: --rotate 0 to 4, --seed 7000 + rotate
uv run --extra sim python tools/g1_arc_pick.py contact --gains driver --rotate 0 \
  --seed 7000 --miss 0.015 --miss-z 0.0 --sway 0.0
```
