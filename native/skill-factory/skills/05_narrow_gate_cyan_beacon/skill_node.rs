//! Pure-Rust Dora 0.4.1 Skill: S-Chicane Narrow-Gate A* Slalom & Cyan Inspection (Scenario 5).

use crate::sdk::{clamp, dist2, NanoSkill, Obstacle};

const OBSTACLES: &[Obstacle<'static>] = &[
    Obstacle { name: "West South Wall", center: [0.75, -0.32], half: [0.07, 0.38], yaw_deg: 0.0 },
    Obstacle { name: "East North Wall", center: [1.80, 0.34], half: [0.07, 0.38], yaw_deg: 0.0 },
    Obstacle { name: "Purple Distractor Pillar", center: [2.42, 0.32], half: [0.06, 0.06], yaw_deg: 0.0 },
];

fn sparsify_waypoints(pts: &[[f64; 2]], min_sep: f64) -> Vec<[f64; 2]> {
    if pts.len() <= 2 {
        return pts.to_vec();
    }
    let mut kept = vec![pts[0]];
    for &p in &pts[1..pts.len() - 1] {
        if dist2(p, *kept.last().unwrap()) >= min_sep {
            kept.push(p);
        }
    }
    let last = *pts.last().unwrap();
    if dist2(last, *kept.last().unwrap()) > 0.04 {
        kept.push(last);
    } else {
        *kept.last_mut().unwrap() = last;
    }
    kept
}

fn navigate_leg(skill: &NanoSkill, label: &str, goal: [f64; 2]) -> Result<(), String> {
    println!("[skill] {label}: A* planning to ({:.2}, {:.2})", goal[0], goal[1]);
    let s0 = skill.sense()?;
    if !s0.wheel_guard_ok {
        return Err("wheel guard tripped".to_owned());
    }
    let (mut x, mut y) = (s0.odometry.x_m, s0.odometry.y_m);
    for attempt in 1..=6 {
        if dist2([x, y], goal) <= 0.08 {
            return Ok(());
        }
        let mut pts = skill.nav_plan([x, y], goal, OBSTACLES, 0.30, Some([-0.5, 3.0, -1.2, 1.2]))?;
        while pts.len() > 1 && dist2(pts[0], [x, y]) <= 0.05 {
            pts.remove(0);
        }
        let sparse = sparsify_waypoints(&pts, 0.30);
        skill.follow_waypoints(&sparse, 0.18, 0.07)?;
        let s = skill.sense()?;
        if !s.wheel_guard_ok {
            return Err("wheel guard tripped".to_owned());
        }
        x = s.odometry.x_m;
        y = s.odometry.y_m;
        println!("[skill] {label} pass {attempt}: odom=({x:.3}, {y:.3})");
        if dist2([x, y], goal) <= 0.08 {
            return Ok(());
        }
    }
    Err(format!("{label}: did not reach ({:.2}, {:.2}); at ({x:.3}, {y:.3})", goal[0], goal[1]))
}

fn inspect_cyan_beacon(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Acquiring Cyan Target Beacon from east vantage");
    skill.turn_to_yaw(0.0, 0.60)?;
    skill.head_look(0.0, 0.35)?;
    let scan_yaws = [15.0, -15.0, 35.0, -35.0, 55.0, -55.0];
    let mut scan_idx = 0usize;
    let mut settled = false;

    for _ in 0..18 {
        let det = skill.perceive(
            &["cyan", "purple"],
            0.20,
            &[("cyan", 0.20), ("purple", 0.20)],
            false,
            false,
        )?;
        if !det.wheel_guard_ok {
            return Err("wheel guard tripped".to_owned());
        }
        if let Some(p) = det.cube("purple") {
            println!("[skill] Ignoring purple distractor at dist={:.3}m", p.distance_m);
        }
        let Some(c) = det.cube("cyan") else {
            settled = false;
            if scan_idx >= scan_yaws.len() {
                return Err("Cyan Target Beacon not detected after scan".to_owned());
            }
            let cand = scan_yaws[scan_idx];
            scan_idx += 1;
            println!("[skill] Scanning at yaw {cand:+.1} deg for cyan beacon");
            skill.turn_to_yaw(cand, 0.55)?;
            continue;
        };
        let dist = c.distance_m;
        let bearing_deg = c.bearing_rad.to_degrees();
        println!("[skill] Cyan RGB: dist={dist:.3}m bearing={bearing_deg:+.1}deg");
        if (0.32..=0.54).contains(&dist) && bearing_deg.abs() <= 15.0 {
            if settled {
                println!("[skill] Cyan Target Beacon inspection confirmed at rest!");
                return Ok(());
            }
            skill.stop()?;
            settled = true;
            continue;
        }
        settled = false;
        if bearing_deg.abs() > 10.0 {
            skill.turn_by(bearing_deg * 0.9, 0.50)?;
            continue;
        }
        let step_m = clamp(dist - 0.42, -0.12, 0.18);
        println!("[skill] Servoing range by {step_m:+.3}m toward Cyan Target Beacon");
        skill.drive_distance(step_m, 0.14)?;
    }
    Err("Cyan inspection loop did not converge".to_owned())
}

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    println!("[skill] Tucking arms for S-chicane transit");
    skill.nav_posture()?;
    navigate_leg(skill, "north entry", [0.12, 0.56])?;
    navigate_leg(skill, "center chicane north", [1.30, 0.56])?;
    navigate_leg(skill, "center chicane south", [1.30, -0.44])?;
    navigate_leg(skill, "east vantage", [1.96, -0.34])?;
    inspect_cyan_beacon(skill)
}
