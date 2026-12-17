//! Pure-Rust Dora 0.4.1 Skill: Obstacle Slalom & Yellow Beacon Inspection (Scenario 1).

use crate::sdk::{clamp, dist2, NanoSkill, Obstacle};

const WALLS: &[Obstacle<'static>] = &[
    Obstacle { name: "Center Barrier Wall", center: [0.78, 0.20], half: [0.07, 0.43], yaw_deg: 0.0 },
    Obstacle { name: "North Wing Wall", center: [0.78, 0.96], half: [0.07, 0.28], yaw_deg: 0.0 },
];

fn read_pose(skill: &NanoSkill) -> Result<(f64, f64, f64), String> {
    let s = skill.sense()?;
    if !s.wheel_guard_ok {
        return Err(format!("wheel guard tripped: tilt={:.2}", s.tilt_deg));
    }
    Ok((s.odometry.x_m, s.odometry.y_m, s.odometry.yaw_rad))
}

fn transit_leg(skill: &NanoSkill, name: &str, goal: [f64; 2]) -> Result<(), String> {
    println!("[skill] {name}: navigating to ({:.2}, {:.2})", goal[0], goal[1]);
    let (mut x, mut y, _) = read_pose(skill)?;
    for attempt in 1..=8 {
        if dist2([x, y], goal) <= 0.055 {
            return Ok(());
        }
        let mut pts = skill.nav_plan([x, y], goal, WALLS, 0.28, None)?;
        while pts.len() > 1 && dist2(pts[0], [x, y]) <= 0.035 {
            pts.remove(0);
        }
        skill.follow_waypoints(&pts, 0.16, 0.035)?;
        let p = read_pose(skill)?;
        x = p.0;
        y = p.1;
        println!("[skill] {name} pass {attempt}: measured ({x:.3}, {y:.3})");
        if dist2([x, y], goal) <= 0.055 {
            return Ok(());
        }
    }
    Err(format!("{name}: gate still out of reach at ({x:.3}, {y:.3})"))
}

fn inspect(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] acquiring yellow beacon from east vantage");
    skill.turn_to_yaw(55.0, 0.65)?;
    skill.head_look(0.0, 0.35)?;
    let scan_yaws = [35.0, 75.0, 15.0, 95.0, -10.0, 120.0, -45.0, 160.0, -90.0, -135.0];
    let mut scan_idx = 0usize;
    let mut stopped = false;

    for _ in 0..24 {
        let det = skill.perceive(&["yellow"], 0.18, &[("yellow", 0.18)], false, false)?;
        if !det.wheel_guard_ok {
            return Err("wheel guard tripped".to_owned());
        }
        let (x, yaw) = (det.odometry.x_m, det.odometry.yaw_rad);
        let Some(c) = det.cube("yellow") else {
            stopped = false;
            if scan_idx >= scan_yaws.len() {
                return Err("yellow beacon unavailable after scan".to_owned());
            }
            let heading = scan_yaws[scan_idx];
            scan_idx += 1;
            println!("[skill] scanning at yaw {heading:.1} deg");
            skill.turn_to_yaw(heading, 0.65)?;
            continue;
        };
        let distance = c.distance_m;
        let angle = c.bearing_rad.to_degrees();
        println!("[skill] yellow RGB range {distance:.3} m, bearing {angle:+.1} deg");
        if (0.36..=0.48).contains(&distance) && angle.abs() <= 12.0 {
            if stopped {
                println!("[skill] yellow inspection confirmed at rest");
                return Ok(());
            }
            skill.stop()?;
            stopped = true;
            continue;
        }
        stopped = false;
        if angle.abs() > 12.0 {
            skill.turn_by(angle, 0.55)?;
            continue;
        }
        let mut travel = clamp(distance - 0.42, -0.10, 0.15);
        let dx = travel * yaw.cos();
        if dx < 0.0 && x + dx < 1.19 {
            travel *= (x - 1.19).max(0.0) / -dx;
        }
        if travel.abs() < 0.01 {
            return Err("insufficient wall clearance for range correction".to_owned());
        }
        println!("[skill] adjusting inspection range by {travel:+.3} m");
        skill.drive_distance(travel, 0.13)?;
    }
    Err("yellow inspection did not converge".to_owned())
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] folding arms for slalom transit");
    skill.nav_posture()?;
    transit_leg(skill, "south entry", [0.10, -0.70])?;
    transit_leg(skill, "south crossing", [1.33, -0.70])?;
    transit_leg(skill, "east vantage", [1.33, -0.19])?;
    inspect(skill)
}
