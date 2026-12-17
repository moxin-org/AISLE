//! Pure-Rust Dora 0.4.1 Skill: Pure-RGB Blind Rotated-Table Pick-and-Place (Scenario 4).

use crate::sdk::{clamp, CubeDetection, NanoSkill, TableEdge};

fn find_red_blind(skill: &NanoSkill) -> Result<CubeDetection, String> {
    for step_i in 0..10 {
        let det = skill.perceive(&["red"], 0.04, &[], false, false)?;
        if let Some(c) = det.cube("red").cloned() {
            return Ok(c);
        }
        println!("[skill] Blind scan step {step_i}: turning +36 deg");
        skill.turn_by(36.0, 0.35)?;
    }
    Err("Red Cube not found during 360 deg blind RGB scan".to_owned())
}

fn pick_red_blind(skill: &NanoSkill) -> Result<(), String> {
    for attempt in 1..=3 {
        println!("[skill] Attempt {attempt}: pure-RGB blind search for Red Cube");
        skill.observe_posture()?;
        skill.head_look(0.0, 0.60)?;
        let mut c = find_red_blind(skill)?;
        let (mut cx, mut cy) = (c.base_xy[0], c.base_xy[1]);
        println!("[skill] Red Cube spotted at base=({cx:.3}, {cy:.3})");

        for _ in 0..8 {
            if (0.290..=0.330).contains(&cx) && (0.150..=0.190).contains(&cy) {
                break;
            }
            let bearing_deg = (cy - 0.170).atan2(cx.max(0.10)).to_degrees();
            if cx > 0.55 && bearing_deg.abs() > 14.0 {
                skill.turn_by(clamp(bearing_deg * 0.8, -40.0, 40.0), 0.35)?;
            } else {
                let dy = cy - 0.170;
                let dx = cx - 0.310;
                if dy.abs() > 0.012 {
                    skill.strafe_distance(clamp(dy, -0.25, 0.25), 0.09)?;
                }
                if dx.abs() > 0.012 {
                    skill.drive_distance(clamp(dx, -0.20, 0.25), 0.11)?;
                }
            }
            c = find_red_blind(skill)?;
            cx = c.base_xy[0];
            cy = c.base_xy[1];
        }

        println!("[skill] Red Cube visually aligned at base=({cx:.3}, {cy:.3}) -> grasping");
        let err = skill.grasp_floor_object([cx, cy], 0.04, 0.04)?;
        let chk = skill.perceive(&["red"], 0.04, &[], false, false)?;
        let held = chk.held_in_left_wrist("red");
        println!("[skill] grasp err={:.1}mm held={held}", err * 1000.0);
        if held {
            return Ok(());
        }
        skill.drive_distance(-0.10, 0.08)?;
    }
    Err("Failed to confirm Red Cube carry after 3 attempts".to_owned())
}

fn scan_table_edge(skill: &NanoSkill, cur_tilt: f64) -> Result<Option<TableEdge>, String> {
    for t in [cur_tilt, 0.06, 0.24] {
        skill.head_look(0.0, t)?;
        let d = skill.perceive(&["red"], 0.04, &[], true, false)?;
        if d.table_edge.is_some() {
            return Ok(d.table_edge);
        }
    }
    Ok(None)
}

fn blind_search_and_place(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Blind 360 deg RGB search for rotated wooden table rim");
    let mut edge_opt = None;
    for scan_i in 0..15 {
        if let Some(cand) = scan_table_edge(skill, 0.14)? {
            let yerr = cand.normal[1].atan2(cand.normal[0]).to_degrees();
            println!(
                "[skill] Detected table rim on scan {scan_i}: dist={:.3}m h={:.3}m yaw_err={yerr:+.1}deg",
                cand.distance_m, cand.height_m
            );
            edge_opt = Some(cand);
            break;
        }
        skill.turn_by(26.0, 0.35)?;
    }
    let mut edge = edge_opt.ok_or_else(|| "Could not detect rotated table rim".to_owned())?;

    for dock_i in 0..12 {
        let yaw_err_deg = edge.normal[1].atan2(edge.normal[0]).to_degrees();
        let dist = edge.distance_m;
        let my = edge.midpoint_xy[1];
        println!(
            "[skill] Rotated-table dock iter {dock_i}: dist={dist:.3}m h={:.3}m yaw_err={yaw_err_deg:+.1}deg mid_y={my:+.3}m",
            edge.height_m
        );
        if yaw_err_deg.abs() > 5.5 {
            skill.turn_by(clamp(yaw_err_deg * 0.90, -40.0, 40.0), 0.35)?;
        } else if !(-0.14..=0.22).contains(&my) {
            skill.strafe_distance(clamp(my - 0.05, -0.22, 0.22), 0.09)?;
        } else if dist > 0.56 {
            skill.drive_distance(clamp(dist - 0.46, 0.05, 0.24), 0.11)?;
        } else {
            let final_adv = clamp(dist - 0.360, -0.08, 0.22);
            if final_adv.abs() > 0.015 {
                skill.drive_distance(final_adv, 0.09)?;
            }
            break;
        }
        let d = skill.perceive(&["red"], 0.04, &[], true, false)?;
        if let Some(e) = d.table_edge {
            edge = e;
        } else if dist <= 0.48 && yaw_err_deg.abs() <= 10.0 {
            break;
        } else if let Some(e) = scan_table_edge(skill, 0.06)? {
            edge = e;
        }
    }

    let surf_h = clamp(edge.height_m, 0.38, 0.50);
    println!("[skill] Placing Red Cube onto rotated Wood Table (h={surf_h:.3}m)");
    skill.cradle_place_on_surface(surf_h, 0.445, 0.16, 0.04)
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    pick_red_blind(skill)?;
    blind_search_and_place(skill)?;
    println!("[skill] Blind rotated-table pick-and-place complete!");
    Ok(())
}
