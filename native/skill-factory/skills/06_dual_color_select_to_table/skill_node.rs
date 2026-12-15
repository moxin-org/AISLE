//! Pure-Rust Dora 0.4.1 Skill: Selective Color Pick-and-Place (Scenario 6).

use crate::sdk::{clamp, obj_world_xy, CubeDetection, NanoSkill, Perception, TableEdge};

fn find_green(skill: &NanoSkill, scan_yaws: &[f64]) -> Result<(Perception, CubeDetection), String> {
    let first = skill.perceive(&["green"], 0.04, &[], false, false)?;
    if let Some(c) = first.cube("green").cloned() {
        return Ok((first, c));
    }
    for &yaw in scan_yaws {
        skill.turn_to_yaw(yaw, 0.35)?;
        let det = skill.perceive(&["green"], 0.04, &[], false, false)?;
        if let Some(c) = det.cube("green").cloned() {
            return Ok((det, c));
        }
    }
    Err("Green Cube not found in onboard RGB".to_owned())
}

fn pick_green_cube(skill: &NanoSkill) -> Result<(), String> {
    for attempt in 1..=3 {
        println!("[skill] Attempt {attempt}: locating Green Cube (ignoring Red & Blue distractors)");
        skill.observe_posture()?;
        skill.head_look(0.0, 0.60)?;
        if attempt == 1 {
            skill.turn_to_yaw(0.0, 0.35)?;
        }
        let (det, c0) = find_green(skill, &[15.0, -15.0, 35.0, -35.0])?;
        let (mut cx, mut cy) = (c0.base_xy[0], c0.base_xy[1]);
        println!("[skill] Green Cube spotted at base=({cx:.3}, {cy:.3})");

        if (cx - 0.310).abs() > 0.05 || (cy - 0.170).abs() > 0.05 {
            let w = obj_world_xy(det.odometry, c0.base_xy);
            skill.drive_to_xy([w[0] - 0.310, w[1] - 0.170], 0.14, 0.025)?;
            skill.turn_to_yaw(0.0, 0.35)?;
            let (_, c1) = find_green(skill, &[12.0, -12.0])?;
            cx = c1.base_xy[0];
            cy = c1.base_xy[1];
        }

        for _ in 0..6 {
            if (0.292..=0.328).contains(&cx) && (0.152..=0.188).contains(&cy) {
                break;
            }
            let dy = cy - 0.170;
            let dx = cx - 0.310;
            if dy.abs() > 0.012 {
                skill.strafe_distance(clamp(dy, -0.22, 0.22), 0.09)?;
            }
            if dx.abs() > 0.012 {
                skill.drive_distance(clamp(dx, -0.20, 0.22), 0.11)?;
            }
            if skill.sense()?.odometry.yaw_deg.abs() > 4.0 {
                skill.turn_to_yaw(0.0, 0.35)?;
            }
            let (_, c2) = find_green(skill, &[12.0, -12.0])?;
            cx = c2.base_xy[0];
            cy = c2.base_xy[1];
        }

        println!("[skill] Green Cube aligned at base=({cx:.3}, {cy:.3}) -> grasp & cradle lift");
        let err = skill.grasp_floor_object([cx, cy], 0.04, 0.04)?;
        let chk = skill.perceive(&["green"], 0.04, &[], false, false)?;
        let held = chk.held_in_left_wrist("green");
        println!("[skill] grasp err={:.1}mm held_in_left_wrist={held}", err * 1000.0);
        if held {
            return Ok(());
        }
        skill.drive_distance(-0.08, 0.08)?;
    }
    Err("Failed to confirm Green Cube carry after 3 attempts".to_owned())
}

fn scan_table_edge(skill: &NanoSkill, cur_tilt: f64) -> Result<Option<TableEdge>, String> {
    for t in [cur_tilt, 0.06, 0.24] {
        skill.head_look(0.0, t)?;
        let d = skill.perceive(&["green"], 0.04, &[], true, false)?;
        if d.table_edge.is_some() {
            return Ok(d.table_edge);
        }
    }
    Ok(None)
}

fn dock_and_place_on_table(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Turning toward Wood Table with cradled Green Cube");
    skill.turn_to_yaw(90.0, 0.35)?;
    skill.head_look(0.0, 0.14)?;

    let mut edge_opt = None;
    for yaw_cand in [90.0, 75.0, 105.0, 60.0, 120.0] {
        skill.turn_to_yaw(yaw_cand, 0.35)?;
        edge_opt = scan_table_edge(skill, 0.14)?;
        if edge_opt.is_some() {
            break;
        }
    }
    let mut edge = edge_opt.ok_or_else(|| "Wood Table edge not detected".to_owned())?;

    for step_i in 0..10 {
        let yaw_err_deg = edge.normal[1].atan2(edge.normal[0]).to_degrees();
        let dist = edge.distance_m;
        let my = edge.midpoint_xy[1];
        println!(
            "[skill] Table dock iter {step_i}: dist={dist:.3}m h={:.3}m yaw_err={yaw_err_deg:+.1}deg mid_y={my:+.3}m",
            edge.height_m
        );
        if yaw_err_deg.abs() > 5.5 {
            skill.turn_by(clamp(yaw_err_deg * 0.90, -35.0, 35.0), 0.35)?;
        } else if !(-0.18..=0.24).contains(&my) {
            skill.strafe_distance(clamp(my - 0.06, -0.22, 0.22), 0.09)?;
        } else if dist > 0.56 {
            skill.drive_distance(clamp(dist - 0.48, 0.05, 0.25), 0.11)?;
        } else {
            let final_adv = clamp(dist - 0.365, -0.08, 0.22);
            if final_adv.abs() > 0.015 {
                skill.drive_distance(final_adv, 0.09)?;
            }
            break;
        }
        let d = skill.perceive(&["green"], 0.04, &[], true, false)?;
        if let Some(e) = d.table_edge {
            edge = e;
        } else if dist <= 0.48 && yaw_err_deg.abs() <= 10.0 {
            break;
        } else if let Some(e) = scan_table_edge(skill, 0.06)? {
            edge = e;
        }
    }

    let surf_h = clamp(edge.height_m, 0.38, 0.50);
    println!("[skill] Placing Green Cube onto Wood Table (h={surf_h:.3}m)");
    skill.cradle_place_on_surface(surf_h, 0.455, 0.16, 0.04)
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    pick_green_cube(skill)?;
    dock_and_place_on_table(skill)?;
    println!("[skill] Selective Green Cube pick-and-place complete!");
    Ok(())
}
