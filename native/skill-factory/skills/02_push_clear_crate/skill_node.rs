//! Pure-Rust Dora 0.4.1 Skill: Non-Prehensile Heavy Crate Push (Scenario 2).

use crate::sdk::{clamp, obj_world_xy, NanoSkill, Odometry};

const SWEEP_M: f64 = 0.56;
const NORTH_PLAN_LIMIT_M: f64 = 0.23;

fn check_pose(od: Odometry, wg_ok: bool) -> Result<Odometry, String> {
    if !wg_ok {
        return Err("Wheel support lost".to_owned());
    }
    if od.y_m > 0.25 {
        return Err(format!("North travel limit exceeded at y={:.3}", od.y_m));
    }
    Ok(od)
}

fn observe_crate(skill: &NanoSkill) -> Result<(Odometry, [f64; 2], f64), String> {
    for tilt_opt in [None, Some(0.60), Some(0.35)] {
        if let Some(t) = tilt_opt {
            println!("[skill] Reacquiring yellow crate at head tilt {t:.2}");
            skill.head_look(0.0, t)?;
        }
        let det = skill.perceive(&["yellow"], 0.10, &[("yellow", 0.10)], false, false)?;
        let od = check_pose(det.odometry, det.wheel_guard_ok)?;
        if let Some(c) = det.cube("yellow") {
            if c.base_xy[0] > 0.0 && c.estimated_width_m > 0.0 {
                println!(
                    "[skill] Crate base=({:.3}, {:.3}) m, width={:.3} m, yaw={:+.1} deg",
                    c.base_xy[0], c.base_xy[1], c.estimated_width_m, od.yaw_deg
                );
                return Ok((od, c.base_xy, c.estimated_width_m));
            }
        }
    }
    Err("Yellow crate could not be localized".to_owned())
}

fn face_east(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Folding arms and turning east");
    skill.nav_posture()?;
    let s = skill.sense()?;
    check_pose(s.odometry, s.wheel_guard_ok)?;
    skill.turn_to_yaw(0.0, 0.35)?;
    skill.observe_posture()
}

fn check_travel(od: Odometry, forward: f64, left: f64) -> Result<(), String> {
    let end_y = od.y_m + forward * od.yaw_rad.sin() + left * od.yaw_rad.cos();
    if od.y_m.max(end_y) > NORTH_PLAN_LIMIT_M {
        return Err(format!("Insufficient guide-wall clearance for move to y={end_y:.3}"));
    }
    Ok(())
}

fn align(skill: &NanoSkill, mut obs: (Odometry, [f64; 2], f64)) -> Result<(), String> {
    let mut heading_corrected = false;
    for _ in 0..8 {
        let (od, xy, _) = obs;
        let yaw_deg = od.yaw_rad.sin().atan2(od.yaw_rad.cos()).to_degrees();
        if yaw_deg.abs() > 4.0 {
            if heading_corrected {
                return Err(format!("East heading unavailable, yaw={yaw_deg:+.1} deg"));
            }
            println!("[skill] Trimming yaw by {:+.1} deg", -yaw_deg);
            skill.turn_by(-yaw_deg, 0.30)?;
            heading_corrected = true;
        } else if !(-0.01..=0.06).contains(&xy[1]) {
            let left = clamp(xy[1] - 0.025, -0.20, 0.20);
            check_travel(od, 0.0, left)?;
            println!("[skill] Strafing {left:+.3} m to align paddle");
            skill.strafe_distance(left, 0.08)?;
        } else if !(0.40..=0.45).contains(&xy[0]) {
            let forward = clamp(xy[0] - 0.425, -0.20, 0.35);
            check_travel(od, forward, 0.0)?;
            println!("[skill] Adjusting rear-face clearance by {forward:+.3} m");
            skill.drive_distance(forward, 0.11)?;
        } else {
            check_travel(od, SWEEP_M, 0.0)?;
            println!("[skill] Paddle aligned behind crate at ({:.3}, {:.3}) m", xy[0], xy[1]);
            return Ok(());
        }
        obs = observe_crate(skill)?;
    }
    Err("Crate remained outside paddle alignment window".to_owned())
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    face_east(skill)?;
    let mut obs = observe_crate(skill)?;
    let initial_x = obj_world_xy(obs.0, obs.1)[0];
    if obs.2 <= 0.085 {
        return Err(format!("Measured width {:.3} m does not confirm push target", obs.2));
    }
    println!("[skill] Width {:.3}m > jaw opening -> initial world x={initial_x:.3} m", obs.2);

    for attempt in 1..=3 {
        align(skill, obs)?;
        println!("[skill] Starting eastward sweep {attempt}");
        skill.push_sweep([0.33, 0.03, 0.055], SWEEP_M, 0.09, 0.14)?;
        obs = observe_crate(skill)?;
        let w = obj_world_xy(obs.0, obs.1);
        let dx = w[0] - initial_x;
        println!("[skill] Crate world=({:.3}, {:.3}) m, dx={dx:.3} m", w[0], w[1]);
        if dx >= 0.36 && (1.00..=1.65).contains(&w[0]) && (-0.35..=0.35).contains(&w[1]) {
            println!("[skill] Yellow crate verified inside east target zone!");
            return Ok(());
        }
        if attempt < 3 {
            face_east(skill)?;
            obs = observe_crate(skill)?;
        }
    }
    Err("Target position unverified after three sweeps".to_owned())
}
