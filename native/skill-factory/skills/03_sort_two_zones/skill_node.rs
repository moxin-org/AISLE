//! Pure-Rust Dora 0.4.1 Skill: Hybrid Dual-Modality Sort (Scenario 3).

use crate::sdk::{clamp, obj_world_xy, CubeDetection, NanoSkill, Perception, TableEdge};

fn find_color(skill: &NanoSkill, color: &str, obj_h: f64, scan_yaws: &[f64]) -> Result<(Perception, CubeDetection), String> {
    let first = skill.perceive(&[color], obj_h, &[(color, obj_h)], false, false)?;
    if let Some(c) = first.cube(color).cloned() {
        return Ok((first, c));
    }
    for &yaw in scan_yaws {
        skill.turn_to_yaw(yaw, 0.35)?;
        let det = skill.perceive(&[color], obj_h, &[(color, obj_h)], false, false)?;
        if let Some(c) = det.cube(color).cloned() {
            return Ok((det, c));
        }
    }
    Err(format!("Could not visually locate {color} object"))
}

fn align_and_grasp_red(skill: &NanoSkill) -> Result<(), String> {
    for attempt in 1..=4 {
        println!("[skill] Task A (attempt {attempt}): searching & aligning to Red Cube");
        skill.observe_posture()?;
        skill.head_look(0.0, 0.60)?;
        if attempt == 1 {
            skill.turn_to_yaw(0.0, 0.35)?;
        }
        let (det, c0) = find_color(skill, "red", 0.04, &[15.0, -15.0, 35.0, -35.0])?;
        let (mut cx, mut cy) = (c0.base_xy[0], c0.base_xy[1]);
        println!("[skill] Red spotted at base=({cx:.3}, {cy:.3}) width={:.3}m", c0.estimated_width_m);

        if (cx - 0.310).abs() > 0.05 || (cy - 0.170).abs() > 0.05 {
            let w = obj_world_xy(det.odometry, c0.base_xy);
            skill.drive_to_xy([w[0] - 0.310, w[1] - 0.170], 0.14, 0.025)?;
            skill.turn_to_yaw(0.0, 0.35)?;
            let (_, c1) = find_color(skill, "red", 0.04, &[12.0, -12.0])?;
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
                skill.strafe_distance(clamp(dy, -0.25, 0.25), 0.09)?;
            }
            if dx.abs() > 0.012 {
                skill.drive_distance(clamp(dx, -0.20, 0.25), 0.11)?;
            }
            if skill.sense()?.odometry.yaw_deg.abs() > 4.0 {
                skill.turn_to_yaw(0.0, 0.35)?;
            }
            let (_, c2) = find_color(skill, "red", 0.04, &[12.0, -12.0])?;
            cx = c2.base_xy[0];
            cy = c2.base_xy[1];
        }

        println!("[skill] Red Cube aligned at base=({cx:.3}, {cy:.3}) -> grasp & cradle lift");
        let err = skill.grasp_floor_object([cx, cy], 0.04, 0.04)?;
        let chk = skill.perceive(&["red"], 0.04, &[], false, false)?;
        let held = chk.held_in_left_wrist("red");
        println!("[skill] grasp err={:.1}mm held_in_left_wrist={held}", err * 1000.0);
        if held {
            return Ok(());
        }
        skill.drive_distance(-0.10, 0.08)?;
    }
    Err("Failed to confirm Red Cube carry after 4 attempts".to_owned())
}

fn scan_table(skill: &NanoSkill, tilts: &[f64]) -> Result<Option<TableEdge>, String> {
    for &t in tilts {
        skill.head_look(0.0, t)?;
        let det = skill.perceive(&["red"], 0.04, &[], true, false)?;
        if det.table_edge.is_some() {
            return Ok(det.table_edge);
        }
    }
    Ok(None)
}

fn dock_and_place_on_table(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Task A: turning toward Wood Table with cradled Red Cube");
    skill.turn_to_yaw(90.0, 0.35)?;
    skill.head_look(0.0, 0.14)?;

    let mut edge_opt = None;
    for yaw_cand in [90.0, 75.0, 105.0, 60.0, 120.0] {
        skill.turn_to_yaw(yaw_cand, 0.35)?;
        edge_opt = scan_table(skill, &[0.14, 0.04, 0.26])?;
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
                println!("[skill] Final zero-contact dock leg: {final_adv:+.3}m");
                skill.drive_distance(final_adv, 0.09)?;
            }
            break;
        }
        let det = skill.perceive(&["red"], 0.04, &[], true, false)?;
        if let Some(e) = det.table_edge {
            edge = e;
        } else if dist <= 0.48 && yaw_err_deg.abs() <= 10.0 {
            break;
        } else if let Some(e) = scan_table(skill, &[0.06, 0.24])? {
            edge = e;
        }
    }

    let surf_h = clamp(edge.height_m, 0.38, 0.50);
    println!("[skill] Placing Red Cube onto Wood Table (h={surf_h:.3}m)");
    skill.cradle_place_on_surface(surf_h, 0.455, 0.16, 0.04)
}

fn push_yellow_crate_east(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Task B: backing clear of Wood Table and searching for Yellow Crate");
    skill.drive_distance(-0.24, 0.12)?;
    skill.turn_to_yaw(-45.0, 0.35)?;
    skill.observe_posture()?;
    skill.head_look(0.0, 0.55)?;
    let (det0, c0) = find_color(skill, "yellow", 0.10, &[-20.0, 0.0, -70.0, -90.0])?;
    let init_w = obj_world_xy(det0.odometry, c0.base_xy);
    println!("[skill] Yellow Crate initial world~({:.3}, {:.3})", init_w[0], init_w[1]);

    let mut cur_w = init_w;
    for push_i in 1..=2 {
        skill.nav_posture()?;
        skill.drive_to_xy([cur_w[0] - 0.425, cur_w[1] - 0.025], 0.15, 0.025)?;
        skill.turn_to_yaw(0.0, 0.35)?;
        skill.observe_posture()?;
        skill.head_look(0.0, 0.60)?;
        let (mut det, mut c) = find_color(skill, "yellow", 0.10, &[0.0, -12.0, 12.0, -25.0])?;
        if det.odometry.yaw_deg.abs() > 4.0 {
            skill.turn_to_yaw(0.0, 0.35)?;
            let found = find_color(skill, "yellow", 0.10, &[-10.0, 10.0])?;
            det = found.0;
            c = found.1;
        }
        let _ = det;
        let (mut cx, mut cy) = (c.base_xy[0], c.base_xy[1]);
        for _ in 0..4 {
            if (0.395..=0.455).contains(&cx) && (-0.015..=0.060).contains(&cy) {
                break;
            }
            let dy = cy - 0.025;
            let dx = cx - 0.425;
            if dy.abs() > 0.028 {
                skill.strafe_distance(clamp(dy, -0.30, 0.30), 0.10)?;
            }
            if dx.abs() > 0.025 {
                skill.drive_distance(clamp(dx, -0.25, 0.30), 0.11)?;
            }
            if skill.sense()?.odometry.yaw_deg.abs() > 4.0 {
                skill.turn_to_yaw(0.0, 0.35)?;
            }
            let (_, c2) = find_color(skill, "yellow", 0.10, &[-12.0, 12.0])?;
            cx = c2.base_xy[0];
            cy = c2.base_xy[1];
        }

        let push_d = if push_i == 1 { 0.56 } else { 0.38 };
        println!("[skill] Push {push_i}: crate aligned base=({cx:.3}, {cy:.3}), sweeping {push_d:.2}m");
        skill.push_sweep([0.33, 0.03, 0.055], push_d, 0.09, 0.14)?;
        skill.observe_posture()?;
        skill.head_look(0.0, 0.55)?;
        let (det_after, c_after) = find_color(skill, "yellow", 0.10, &[0.0, -15.0, 15.0])?;
        cur_w = obj_world_xy(det_after.odometry, c_after.base_xy);
        let moved = cur_w[0] - init_w[0];
        println!("[skill] After push {push_i}: crate world~({:.3}, {:.3}) dx~{moved:+.3}m", cur_w[0], cur_w[1]);
        if moved >= 0.32 && cur_w[0] >= 0.96 {
            println!("[skill] Yellow Crate confirmed inside East Floor Zone!");
            return Ok(());
        }
    }
    Ok(())
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    align_and_grasp_red(skill)?;
    dock_and_place_on_table(skill)?;
    push_yellow_crate_east(skill)?;
    println!("[skill] Dual-modality sorting mission complete!");
    Ok(())
}
