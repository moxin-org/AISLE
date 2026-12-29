# Can the SO-101 pick the boxes without the carry latch? (simulation study, 2026-12-28)

Issue #718. **Simulation only, not hardware evidence.** Nothing in the frozen scene changes.

**Answer: only the narrow ones.** The arm can reach all five boxes from another layout.
The grip is the limit: wide boxes slip out, most likely because the jaws are not
parallel at these widths. With today's box friction it delivers the 30 mm box and none of the others.

## Reach: solved by another layout

Today the hand stops 12 cm above the box and the latch does the rest. The arm can go to
the box itself. Two things have to change:

- **From above, not from the front.** From the front the closing jaws push the box away.
  From a steep angle the board stands behind it.
- **The arm stands higher**, 10 cm above the board the boxes stand on. At the level of
  today's board the taller boxes are out of range for a steep grasp.

With the boxes on an arc of 0.22 m around the arm's first joint, all five have full
paths at 75 degrees: in, close, lift over the neighbours, turn to the tray, set down.

## Grip: the limit

75 picks. Every box in every slot, turned to the jaws, box errors up to 5 mm and 5 degrees, 75 degrees,
45 mm deep, official motor model (2.94 Nm). Delivered, and in brackets lifted by more
than 60 mm:

| box width | friction 0.5 | 0.8 (today's scene) | 1.2 |
|---|---|---|---|
| 30 mm (cetirizine) | 0 (5) of 5 | 5 (5) of 5 | 5 (5) of 5 |
| 35 mm (ibuprofen, metformin) | 0 (10) of 10 | 0 (10) of 10 | 10 (10) of 10 |
| 40 mm (amoxicillin) | 0 (0) of 5 | 0 (5) of 5 | 0 (5) of 5 |
| 45 mm (omeprazole) | 0 (0) of 5 | 0 (0) of 5 | 0 (4) of 5 |

"Delivered" means upright within 50 mm of a point on the same board; there is no tray.
Boxes that are lifted and not delivered slip out on the way to the tray. In 20 of the 75
picks a neighbour moved more than 5 mm.

**Likely cause, not measured by the tool.** A separate calculation on the official meshes
puts the jaws about 10 degrees apart on a 30 mm box and about 25 degrees on 40 to 45 mm.
The fixed finger then touches at its tip and the moving one at the top edge of the box, so
the two forces do not meet and the box twists. The boxes also differ in height, depth and
mass, so width is not the only difference between the rows.

**How this setup was found.** Before these runs I tried a level grasp, 60, 75 and 90
degrees, and four depths. None held the 40 and 45 mm boxes to the tray. The table uses
new box errors. I stopped there and did not adjust speeds or forces to improve it.

**Time step.** The scene's single 10 ms step is too coarse for these motors and changes
the result. 10 and 25 substeps give the same picture; the runs use 10.

## What follows

- No scene change is proposed. Turning the latch off would turn the simulated 10 of 10
  into roughly one box in five. That would be honest, but the task would no longer be the
  same, and existing results depend on it.
- The latched SO-101 result shows perception, planning and carrying, **not grasping**.
- For a real SO-101: rubber pads (1.2 stands for them here, not measured), boxes up to
  about 35 mm wide, or a gripper with parallel jaws.

## Limits

- Friction, box mass and motor force are settings, not measurements. A real carton gives
  way a little and has more contact area than a rigid box.
- The jaw is closed with full motor force for the whole pick; a real motor would heat up.
- Camera, detector, guard and episode logic were not run on this layout.

## Decision for the owner

None now: the G1 comes first (ADR-71). When the SO-101 gets its turn: pads, narrower
boxes or another gripper, then a layout like this one as an `env-change`.

## Reproduce

```
uv run python tools/so101_pick.py plan
# --rotate 0 to 4, --seed 9100 + rotate, --grip-friction 0.5, 0.8, 1.2
uv run --extra sim python tools/so101_pick.py contact --rotate 0 --seed 9100 \
  --offset 0.005 --turn 5 --grip-friction 0.8
```
