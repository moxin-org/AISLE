//! Pure-Rust Native Dora 1.0.1 Atomic Nodes for Adora Nano (`0` Python).
//!
//! One fast native binary supporting all 4 Dora dataflow roles via `--role`:
//!   - `--role arena`:        Pure-Rust HTTP bridge to `nano_sim_server` (onboard routes only).
//!   - `--role perception`:   Pure-RGB onboard vision (`detect`, `sense`).
//!   - `--role motion`:       Composable motion & manipulation primitives over Dora `arena_req`/`arena_res`.
//!   - `--role skill-bridge`: Runs a zero-dep pure-Rust skill (via `makepad/relax` JIT or frozen
//!     `rustc --release` binary) and relays its requests strictly onto real Dora 1.0.1 Arrow IPC
//!     (`perceive_req`, `motion_req`).

use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::process::Command;

use aisle_skill_factory::http::http_json;
use dora_node_api::futures::{StreamExt, executor::block_on};
use dora_node_api::{DoraArray, DoraNode, Event, EventStream, MetadataParameters};
use serde_json::{Map, Value, json};

const BASE_Z_M: f64 = 0.036;
const GRIP_OPEN_RAD: f64 = -0.295;
const GRIP_CLOSED_RAD: f64 = 0.42;
const GRIP_PUSH_RAD: f64 = 0.65;

fn wrap_angle(a: f64) -> f64 {
    let pi = std::f64::consts::PI;
    let tau = 2.0 * pi;
    let mut r = (a + pi) % tau;
    if r < 0.0 {
        r += tau;
    }
    r - pi
}

fn clamp(v: f64, lo: f64, hi: f64) -> f64 {
    v.max(lo).min(hi)
}

fn nav_posture() -> Value {
    json!({
        "head_pan_joint": 0.0,
        "head_tilt_joint": 0.60,
        "left_j1_yaw": 0.0,
        "left_j2_pitch": -0.85,
        "left_j3_pitch": -1.25,
        "left_j4_pitch": 1.15,
        "left_j5_roll": 0.0,
        "left_j6_gripper": -0.25,
        "right_j1_yaw": -2.60,
        "right_j2_pitch": 2.15,
        "right_j3_pitch": -0.90,
        "right_j4_pitch": -0.35,
        "right_j5_roll": 0.0,
        "right_j6_gripper": 0.40,
    })
}

fn observe_posture() -> Value {
    json!({
        "head_pan_joint": 0.0,
        "head_tilt_joint": 0.62,
        "left_j1_yaw": 0.20,
        "left_j2_pitch": 0.0,
        "left_j3_pitch": 0.35,
        "left_j4_pitch": -1.00,
        "left_j5_roll": 0.0,
        "left_j6_gripper": -0.25,
        "right_j1_yaw": -2.60,
        "right_j2_pitch": 2.15,
        "right_j3_pitch": -0.90,
        "right_j4_pitch": -0.35,
        "right_j5_roll": 0.0,
        "right_j6_gripper": 0.40,
    })
}

fn send_json(node: &mut DoraNode, topic: &str, msg: &Value) -> Result<(), String> {
    let text = serde_json::to_string(msg).map_err(|e| e.to_string())?;
    node.send_output(topic.to_owned().into(), MetadataParameters::default(), text)
        .map_err(|e| format!("send_output({topic}) failed: {e}"))
}

fn decode_arrow_json(data: &DoraArray) -> Value {
    if let Ok(text) = <&str>::try_from(data) {
        return serde_json::from_str(text).unwrap_or_else(|_| json!({}));
    }
    if let Ok(bytes) = <&[u8]>::try_from(data)
        && let Ok(text) = std::str::from_utf8(bytes)
    {
        return serde_json::from_str(text).unwrap_or_else(|_| json!({}));
    }
    json!({})
}

fn run_arena_role(arena_url: &str) -> Result<(), String> {
    let (mut node, mut events) =
        DoraNode::init_from_env().map_err(|e| format!("DoraNode::init_from_env: {e}"))?;
    while let Some(ev) = block_on(events.next()) {
        match ev {
            Event::Input { id, data, .. } => {
                if id.as_str() != "arena_req" {
                    continue;
                }
                let msg = decode_arrow_json(&data);
                let req_id = msg["req_id"].as_str().unwrap_or("").to_owned();
                let op = msg["op"].as_str().unwrap_or("");
                let args = &msg["args"];
                let res = match op {
                    "sense" => http_json(arena_url, "GET", "/sense", None),
                    "act_wheel" => http_json(arena_url, "POST", "/act/wheel", Some(args)),
                    "act_joint" => http_json(arena_url, "POST", "/act/joint", Some(args)),
                    "act_stop" => http_json(arena_url, "POST", "/act/stop", Some(&json!({}))),
                    "act_step" => http_json(arena_url, "POST", "/act/step", Some(args)),
                    "fk" => http_json(arena_url, "POST", "/kinematics/fk", Some(args)),
                    "ik" => http_json(arena_url, "POST", "/kinematics/ik", Some(args)),
                    "nav_plan" => http_json(arena_url, "POST", "/nav/plan", Some(args)),
                    other => Err(std::io::Error::other(format!("Unknown arena op: {other}"))),
                };
                let result_val = match res {
                    Ok(v) => v,
                    Err(e) => json!({ "ok": false, "error": e.to_string() }),
                };
                send_json(
                    &mut node,
                    "arena_res",
                    &json!({ "req_id": req_id, "op": op, "result": result_val }),
                )?;
            }
            Event::InputClosed { id } if id.as_str() == "arena_req" => break,
            Event::Stop { .. } => break,
            _ => {}
        }
    }
    Ok(())
}

fn run_perception_role(arena_url: &str) -> Result<(), String> {
    let (mut node, mut events) =
        DoraNode::init_from_env().map_err(|e| format!("DoraNode::init_from_env: {e}"))?;
    while let Some(ev) = block_on(events.next()) {
        match ev {
            Event::Input { id, data, .. } => {
                if id.as_str() != "perceive_req" {
                    continue;
                }
                let msg = decode_arrow_json(&data);
                let req_id = msg["req_id"].as_str().unwrap_or("").to_owned();
                let op = msg["op"].as_str().unwrap_or("detect");
                let args = &msg["args"];

                let result_val = match op {
                    "sense" => match http_json(arena_url, "GET", "/sense", None) {
                        Ok(v) => v,
                        Err(e) => json!({ "ok": false, "error": e.to_string() }),
                    },
                    "detect" => match (
                        http_json(arena_url, "POST", "/vision/detect", Some(args)),
                        http_json(arena_url, "GET", "/sense", None),
                    ) {
                        (Ok(mut det), Ok(sense)) => {
                            if let Some(m) = det.as_object_mut() {
                                m.insert("ok".to_owned(), json!(true));
                                m.insert("odometry".to_owned(), sense["odometry"].clone());
                                m.insert(
                                    "encoders_by_name".to_owned(),
                                    sense["encoders_by_name"].clone(),
                                );
                                m.insert("wheel_guard".to_owned(), sense["wheel_guard"].clone());
                            }
                            det
                        }
                        (Err(e), _) | (_, Err(e)) => json!({ "ok": false, "error": e.to_string() }),
                    },
                    other => {
                        json!({ "ok": false, "error": format!("Unknown perception op: {other}") })
                    }
                };

                send_json(
                    &mut node,
                    "perceive_res",
                    &json!({ "req_id": req_id, "op": op, "result": result_val }),
                )?;
            }
            Event::InputClosed { id } if id.as_str() == "perceive_req" => break,
            Event::Stop { .. } => break,
            _ => {}
        }
    }
    Ok(())
}

/// A finished primitive, or the failure reply that ended it.
type Motion = Result<Value, Value>;

/// Reads `(x, y, yaw)`. A failed or incomplete reading ends the motion: driving on from an
/// assumed origin would steer the robot somewhere nobody asked for.
fn odometry(sense: &Value) -> Result<(f64, f64, f64), Value> {
    let read = |key: &str| sense["odometry"][key].as_f64();
    match (read("x_m"), read("y_m"), read("yaw_rad")) {
        (Some(x), Some(y), Some(yaw)) => Ok((x, y, yaw)),
        _ => Err(json!({
            "ok": false,
            "error": "odometry unavailable",
            "detail": sense["error"],
        })),
    }
}

/// Passes an arena reply through unless it reports an error.
fn accepted(reply: Value) -> Motion {
    if reply["error"].is_string() {
        Err(json!({ "ok": false, "error": reply["error"] }))
    } else {
        Ok(reply)
    }
}

struct MotionExecutor {
    node: DoraNode,
    events: EventStream,
    pending_motion: VecDeque<Value>,
    stopped: bool,
    seq: u64,
}

impl MotionExecutor {
    fn arena_call(&mut self, op: &str, args: Value) -> Value {
        self.seq += 1;
        let req_id = format!("m{:08x}", self.seq);
        let payload = json!({ "req_id": req_id, "op": op, "args": args });
        if let Err(e) = send_json(&mut self.node, "arena_req", &payload) {
            self.stopped = true;
            return json!({ "ok": false, "error": e });
        }
        while let Some(ev) = block_on(self.events.next()) {
            match ev {
                Event::Input { id, data, .. } => {
                    let msg = decode_arrow_json(&data);
                    if id.as_str() == "arena_res" && msg["req_id"].as_str() == Some(req_id.as_str())
                    {
                        return msg["result"].clone();
                    }
                    if id.as_str() == "motion_req" {
                        self.pending_motion.push_back(msg);
                    }
                }
                Event::InputClosed { id }
                    if id.as_str() == "motion_req" || id.as_str() == "arena_res" =>
                {
                    self.stopped = true;
                    return json!({ "ok": false, "error": "Dora input closed" });
                }
                Event::Stop { .. } => {
                    self.stopped = true;
                    return json!({ "ok": false, "error": "Dora stream stopped" });
                }
                _ => {}
            }
        }
        self.stopped = true;
        json!({ "ok": false, "error": "Dora stream ended" })
    }

    fn get_odom(&mut self) -> Result<(f64, f64, f64), Value> {
        odometry(&self.arena_call("sense", json!({})))
    }

    fn act_joint(&mut self, values: Value, steps: usize, settle_steps: usize) -> Value {
        self.arena_call(
            "act_joint",
            json!({ "values": values, "steps": steps, "settle_steps": settle_steps }),
        )
    }

    fn act_wheel(
        &mut self,
        speed_m_s: f64,
        turn_rad_s: f64,
        steps: usize,
        strafe_m_s: f64,
        brake: bool,
    ) -> Motion {
        accepted(self.arena_call(
            "act_wheel",
            json!({
                "speed_m_s": speed_m_s,
                "strafe_m_s": strafe_m_s,
                "turn_rad_s": turn_rad_s,
                "steps": steps,
                "brake": brake,
            }),
        ))
    }

    fn turn_to_yaw(&mut self, target_yaw_rad: f64, turn_rate: f64, tol_deg: f64) -> Motion {
        let tol = tol_deg.to_radians();
        let mut last = json!({ "ok": true });
        for _ in 0..45 {
            let (_, _, yaw) = self.get_odom()?;
            let err = wrap_angle(target_yaw_rad - yaw);
            if err.abs() <= tol {
                break;
            }
            let mut rate = clamp(err * 1.9, -turn_rate.abs(), turn_rate.abs());
            if rate.abs() < 0.14 {
                rate = 0.14 * err.signum();
            }
            let steps = clamp(err.abs() / rate.abs().max(0.12) / 0.01, 5.0, 22.0) as usize;
            last = self.act_wheel(0.0, rate, steps, 0.0, err.abs() < 0.18)?;
        }
        let (x, y, yaw) = self.get_odom()?;
        Ok(json!({
            "ok": true,
            "odometry": { "x_m": x, "y_m": y, "yaw_rad": yaw, "yaw_deg": yaw.to_degrees() },
            "contacts": last["contacts"],
            "tick": last["tick"],
        }))
    }

    fn turn_by(&mut self, angle_deg: f64, turn_rate: f64) -> Motion {
        let (_, _, yaw0) = self.get_odom()?;
        self.turn_to_yaw(wrap_angle(yaw0 + angle_deg.to_radians()), turn_rate, 3.0)
    }

    fn drive_distance(&mut self, distance_m: f64, speed_m_s: f64) -> Motion {
        let (x0, y0, yaw0) = self.get_odom()?;
        let sign = if distance_m >= 0.0 { 1.0 } else { -1.0 };
        let spd_lim = clamp(speed_m_s.abs(), 0.04, if sign > 0.0 { 0.16 } else { 0.13 });
        let mut last = json!({ "ok": true });
        for _ in 0..90 {
            let (x, y, yaw) = self.get_odom()?;
            let prog = (x - x0) * yaw0.cos() + (y - y0) * yaw0.sin();
            let rem = distance_m - prog;
            if rem * sign <= 0.012 {
                break;
            }
            let v = sign * clamp(rem.abs() * 1.4, 0.045, spd_lim);
            let w = clamp(wrap_angle(yaw0 - yaw) * 1.5, -0.35, 0.35);
            let steps = clamp(rem.abs() / v.abs().max(0.04) / 0.01, 6.0, 20.0) as usize;
            last = self.act_wheel(v, w, steps, 0.0, rem.abs() < 0.06)?;
        }
        self.act_wheel(0.0, 0.0, 8, 0.0, true)?;
        let (x, y, yaw) = self.get_odom()?;
        let moved = (x - x0) * yaw0.cos() + (y - y0) * yaw0.sin();
        Ok(json!({
            "ok": true,
            "requested_m": distance_m,
            "moved_m": (moved * 10000.0).round() / 10000.0,
            "odometry": { "x_m": x, "y_m": y, "yaw_rad": yaw, "yaw_deg": yaw.to_degrees() },
            "contacts": last["contacts"],
            "tick": last["tick"],
        }))
    }

    fn drive_to_xy(&mut self, tx: f64, ty: f64, speed_m_s: f64, tol_m: f64) -> Motion {
        let tol = tol_m.max(0.012);
        let mut last = json!({ "ok": true });
        for _ in 0..90 {
            let (x, y, yaw) = self.get_odom()?;
            let dx = tx - x;
            let dy = ty - y;
            let dist = dx.hypot(dy);
            if dist <= tol {
                break;
            }
            let err = wrap_angle(dy.atan2(dx) - yaw);
            if err.abs() > 0.28 {
                let mut w = clamp(err * 1.9, -0.55, 0.55);
                if w.abs() < 0.18 {
                    w = 0.18 * err.signum();
                }
                let steps = clamp(err.abs() / w.abs() / 0.01, 10.0, 32.0) as usize;
                last = self.act_wheel(0.0, w, steps, 0.0, false)?;
            } else {
                let v = clamp(dist * 1.2, 0.06, clamp(speed_m_s, 0.07, 0.16));
                let w = clamp(err * 1.6, -0.45, 0.45);
                let steps = clamp(dist / v / 0.01, 12.0, 35.0) as usize;
                last = self.act_wheel(v, w, steps, 0.0, dist < 0.12)?;
            }
        }
        self.act_wheel(0.0, 0.0, 10, 0.0, true)?;
        let (x, y, yaw) = self.get_odom()?;
        Ok(json!({
            "ok": true,
            "target_xy": [tx, ty],
            "remaining_m": (tx - x).hypot(ty - y),
            "odometry": { "x_m": x, "y_m": y, "yaw_rad": yaw, "yaw_deg": yaw.to_degrees() },
            "contacts": last["contacts"],
            "tick": last["tick"],
        }))
    }

    fn strafe_distance(&mut self, distance_m: f64, speed_m_s: f64) -> Motion {
        let (x0, y0, yaw0) = self.get_odom()?;
        if distance_m.abs() < 0.015 {
            return Ok(json!({
                "ok": true,
                "odometry": { "x_m": x0, "y_m": y0, "yaw_rad": yaw0, "yaw_deg": yaw0.to_degrees() },
                "contacts": {},
            }));
        }
        let tx = x0 - yaw0.sin() * distance_m;
        let ty = y0 + yaw0.cos() * distance_m;
        self.drive_to_xy(tx, ty, speed_m_s.abs().max(0.10), 0.015)?;
        self.turn_to_yaw(yaw0, 0.35, 3.0)
    }

    fn move_arm_ik(
        &mut self,
        xyz: [f64; 3],
        mode: &str,
        cube_width_m: f64,
        steps: usize,
        settle_steps: usize,
        gripper: Option<f64>,
    ) -> Value {
        let mut ik = self.arena_call(
            "ik",
            json!({ "target_xyz": xyz, "mode": mode, "cube_width_m": cube_width_m }),
        );
        if (!ik["ok"].as_bool().unwrap_or(true) || !ik["values"].is_object()) && mode == "nearby" {
            ik = self.arena_call(
                "ik",
                json!({ "target_xyz": xyz, "mode": "down", "cube_width_m": cube_width_m }),
            );
        }
        let Some(mut vals) = ik["values"].as_object().cloned() else {
            return json!({ "ok": false, "error": ik["error"], "ik": ik });
        };
        if let Some(g) = gripper {
            vals.insert("left_j6_gripper".to_owned(), json!(g));
        }
        let ack = self.act_joint(Value::Object(vals), steps, settle_steps);
        json!({
            "ok": ack["ok"].as_bool().unwrap_or(false),
            "ik_error_m": ik["error_m"],
            "achieved_xyz_base": ik["achieved_xyz_base"],
            "tick": ack["tick"],
            "contacts": ack["contacts"],
        })
    }

    fn cradle_carry_lift(&mut self, cube_width_m: f64) -> Value {
        let fk = self.arena_call("fk", json!({}));
        let gp = &fk["left_grip_xyz_base"];
        let gx = gp[0].as_f64().unwrap_or(0.31);
        let gy = gp[1].as_f64().unwrap_or(0.17);
        let gz = gp[2].as_f64().unwrap_or(0.0);

        self.move_arm_ik(
            [gx, gy, (gz + 0.040).max(0.032)],
            "nearby",
            cube_width_m,
            40,
            8,
            Some(GRIP_CLOSED_RAD),
        );

        let sense = self.arena_call("sense", json!({}));
        let enc = &sense["encoders_by_name"];
        let j2 = enc["left_j2_pitch"].as_f64().unwrap_or(-0.5);
        let j3 = enc["left_j3_pitch"].as_f64().unwrap_or(0.9);
        let j4_curl = clamp(-0.84 - j2 - j3, -2.0, 2.0);
        self.act_joint(
            json!({
                "left_j4_pitch": j4_curl,
                "left_j5_roll": 1.35,
                "left_j6_gripper": GRIP_CLOSED_RAD,
            }),
            220,
            10,
        );

        let ack = self.act_joint(
            json!({
                "left_j2_pitch": 0.05,
                "left_j3_pitch": -0.95,
                "left_j4_pitch": -0.67,
                "left_j5_roll": 1.35,
                "left_j6_gripper": GRIP_CLOSED_RAD,
                "right_j1_yaw": -2.60,
                "right_j2_pitch": 2.15,
                "right_j3_pitch": -0.90,
                "right_j4_pitch": -0.35,
            }),
            180,
            18,
        );
        json!({
            "ok": ack["ok"].as_bool().unwrap_or(false),
            "tick": ack["tick"],
            "contacts": ack["contacts"],
            "wheel_guard": ack["wheel_guard"],
        })
    }

    fn grasp_floor_object(&mut self, tx: f64, ty: f64, obj_w: f64, obj_h: f64) -> Value {
        let z_grasp = -BASE_Z_M + obj_h * 0.5 + 0.004;
        let grasp_ik = self.arena_call(
            "ik",
            json!({ "target_xyz": [tx, ty, z_grasp], "mode": "down", "cube_width_m": obj_w }),
        );
        let Some(grasp_vals) = grasp_ik["values"].as_object().cloned() else {
            return json!({ "ok": false, "stage": "grasp_ik", "detail": grasp_ik });
        };

        let sense = self.arena_call("sense", json!({}));
        let names: Vec<String> = sense["joint_names"]
            .as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_owned))
                    .collect()
            })
            .unwrap_or_default();
        let base_enc: Vec<f64> = sense["encoders"]
            .as_array()
            .map(|a| a.iter().filter_map(|v| v.as_f64()).collect())
            .unwrap_or_default();

        let make_seed = |vals: &Map<String, Value>| -> Vec<f64> {
            let mut s = base_enc.clone();
            for (idx, jn) in names.iter().enumerate() {
                if let Some(v) = vals.get(jn).and_then(|x| x.as_f64())
                    && idx < s.len()
                {
                    s[idx] = v;
                }
            }
            s
        };

        let mut descent_wps: Vec<Map<String, Value>> = vec![grasp_vals.clone()];
        if !names.is_empty() && base_enc.len() == names.len() {
            let mut prev = grasp_vals;
            for dz in [0.022, 0.044, 0.066, 0.090] {
                let wp_ik = self.arena_call(
                    "ik",
                    json!({
                        "target_xyz": [tx, ty, z_grasp + dz],
                        "mode": "nearby",
                        "cube_width_m": obj_w,
                        "encoders": make_seed(&prev),
                    }),
                );
                if let Some(vals) = wp_ik["values"].as_object().cloned() {
                    prev = vals.clone();
                    descent_wps.push(vals);
                }
            }
        }
        descent_wps.reverse();

        self.act_joint(json!({ "left_j6_gripper": GRIP_OPEN_RAD }), 25, 4);
        let n = descent_wps.len();
        for (i, mut wp) in descent_wps.into_iter().enumerate() {
            wp.insert("left_j6_gripper".to_owned(), json!(GRIP_OPEN_RAD));
            let steps = if i == 0 { 55 } else { 16 };
            let settle = if i == 0 {
                6
            } else if i + 1 == n {
                12
            } else {
                2
            };
            let ack = self.act_joint(Value::Object(wp), steps, settle);
            if !ack["ok"].as_bool().unwrap_or(false) {
                return json!({ "ok": false, "stage": "descend", "detail": ack });
            }
        }

        self.act_joint(json!({ "left_j6_gripper": GRIP_CLOSED_RAD }), 5, 80);
        let mut lift_res = self.cradle_carry_lift(obj_w);
        if let Some(m) = lift_res.as_object_mut() {
            m.insert("grasp_ik_error_m".to_owned(), grasp_ik["error_m"].clone());
            // Below 5 the descent lost intermediate waypoints and was less straight.
            m.insert("descent_waypoints".to_owned(), json!(n));
        }
        lift_res
    }

    fn cradle_place_on_surface(
        &mut self,
        surface_z_m: f64,
        reach_x_m: f64,
        reach_y_m: f64,
        cube_width_m: f64,
    ) -> Value {
        let place_z = (surface_z_m + cube_width_m * 0.5 + 0.106) - BASE_Z_M;
        let hover_z = place_z + 0.030;
        let raise_z = clamp(hover_z, 0.46, 0.62);

        let r1 = self.move_arm_ik(
            [0.22, 0.21, raise_z],
            "supported",
            cube_width_m,
            55,
            10,
            Some(GRIP_CLOSED_RAD),
        );
        if !r1["ok"].as_bool().unwrap_or(false) {
            return json!({ "ok": false, "stage": "raise", "detail": r1 });
        }
        let r2 = self.move_arm_ik(
            [reach_x_m, reach_y_m, hover_z],
            "supported",
            cube_width_m,
            55,
            10,
            Some(GRIP_CLOSED_RAD),
        );
        if !r2["ok"].as_bool().unwrap_or(false) {
            return json!({ "ok": false, "stage": "hover", "detail": r2 });
        }
        let r3 = self.move_arm_ik(
            [reach_x_m, reach_y_m, place_z],
            "supported",
            cube_width_m,
            40,
            10,
            Some(GRIP_CLOSED_RAD),
        );
        if !r3["ok"].as_bool().unwrap_or(false) {
            return json!({ "ok": false, "stage": "place", "detail": r3 });
        }
        self.act_joint(json!({ "left_j6_gripper": GRIP_OPEN_RAD }), 35, 8);
        self.act_joint(
            json!({ "left_j5_roll": -1.00, "left_j6_gripper": GRIP_OPEN_RAD }),
            60,
            20,
        );
        self.move_arm_ik(
            [
                (reach_x_m - 0.14).max(0.20),
                reach_y_m,
                (place_z + 0.06).min(0.60),
            ],
            "free",
            cube_width_m,
            45,
            10,
            Some(GRIP_OPEN_RAD),
        );
        let ack = self.act_joint(nav_posture(), 60, 25);
        json!({
            "ok": ack["ok"].as_bool().unwrap_or(false),
            "tick": ack["tick"],
            "contacts": ack["contacts"],
            "wheel_guard": ack["wheel_guard"],
        })
    }

    fn push_sweep(
        &mut self,
        approach_xyz: [f64; 3],
        push_distance_m: f64,
        push_speed_m_s: f64,
        retreat_m: f64,
    ) -> Motion {
        self.act_joint(
            json!({
                "right_j1_yaw": -2.60,
                "right_j2_pitch": 2.15,
                "right_j3_pitch": -0.90,
                "right_j4_pitch": -0.35,
                "right_j5_roll": 0.0,
                "right_j6_gripper": 0.40,
                "left_j6_gripper": GRIP_PUSH_RAD,
            }),
            40,
            8,
        );
        let r_arm = self.move_arm_ik(approach_xyz, "push", 0.04, 60, 12, Some(GRIP_PUSH_RAD));
        if !r_arm["ok"].as_bool().unwrap_or(false) {
            return Err(json!({ "ok": false, "stage": "push_ik", "detail": r_arm }));
        }
        let drive_res = self.drive_distance(push_distance_m, push_speed_m_s)?;
        if retreat_m > 0.01 {
            self.drive_distance(-retreat_m.abs(), 0.08)?;
        }
        self.act_joint(observe_posture(), 55, 12);
        Ok(json!({
            "ok": true,
            "moved_m": drive_res["moved_m"],
            "odometry": drive_res["odometry"],
            "contacts": drive_res["contacts"],
            "tick": drive_res["tick"],
        }))
    }

    /// Runs one request. A failed primitive also stops the base before it is reported.
    fn handle(&mut self, req: &Value) -> Value {
        match self.dispatch(req) {
            Ok(result) => result,
            Err(failure) => {
                if !self.stopped {
                    self.arena_call("act_stop", json!({}));
                }
                failure
            }
        }
    }

    fn dispatch(&mut self, req: &Value) -> Motion {
        let op = req["op"].as_str().unwrap_or("");
        let args = &req["args"];
        Ok(match op {
            "nav_posture" => self.act_joint(
                nav_posture(),
                args["steps"].as_u64().unwrap_or(55) as usize,
                12,
            ),
            "observe_posture" => self.act_joint(
                observe_posture(),
                args["steps"].as_u64().unwrap_or(55) as usize,
                12,
            ),
            "head_look" => {
                let mut m = Map::new();
                if let Some(p) = args["pan_rad"].as_f64() {
                    m.insert("head_pan_joint".to_owned(), json!(p));
                }
                if let Some(t) = args["tilt_rad"].as_f64() {
                    m.insert("head_tilt_joint".to_owned(), json!(t));
                }
                self.act_joint(
                    Value::Object(m),
                    args["steps"].as_u64().unwrap_or(28) as usize,
                    6,
                )
            }
            "drive_wheel" => self.act_wheel(
                args["speed_m_s"].as_f64().unwrap_or(0.0),
                args["turn_rad_s"].as_f64().unwrap_or(0.0),
                args["steps"].as_u64().unwrap_or(20) as usize,
                args["strafe_m_s"].as_f64().unwrap_or(0.0),
                args["brake"].as_bool().unwrap_or(true),
            )?,
            "drive_distance" => self.drive_distance(
                args["distance_m"].as_f64().unwrap_or(0.0),
                args["speed_m_s"].as_f64().unwrap_or(0.11),
            )?,
            "strafe_distance" => self.strafe_distance(
                args["distance_m"].as_f64().unwrap_or(0.0),
                args["speed_m_s"].as_f64().unwrap_or(0.08),
            )?,
            "turn_by" => self.turn_by(
                args["angle_deg"].as_f64().unwrap_or(0.0),
                args["turn_rate"].as_f64().unwrap_or(0.35),
            )?,
            "turn_to_yaw" => self.turn_to_yaw(
                args["target_yaw_deg"].as_f64().unwrap_or(0.0).to_radians(),
                args["turn_rate"].as_f64().unwrap_or(0.35),
                3.0,
            )?,
            "nav_plan" => self.arena_call("nav_plan", args.clone()),
            "drive_to_xy" => {
                let xy = &args["target_xy"];
                self.drive_to_xy(
                    xy[0].as_f64().unwrap_or(0.0),
                    xy[1].as_f64().unwrap_or(0.0),
                    args["speed_m_s"].as_f64().unwrap_or(0.12),
                    args["tol_m"].as_f64().unwrap_or(0.06),
                )?
            }
            "follow_waypoints" => {
                let spd = args["speed_m_s"].as_f64().unwrap_or(0.12);
                let tol = args["tol_m"].as_f64().unwrap_or(0.07);
                let mut last = json!({ "ok": true });
                if let Some(wps) = args["waypoints"].as_array() {
                    for wp in wps {
                        let tx = wp[0].as_f64().unwrap_or(0.0);
                        let ty = wp[1].as_f64().unwrap_or(0.0);
                        last = self.drive_to_xy(tx, ty, spd, tol)?;
                    }
                }
                last
            }
            "move_arm_ik" => {
                let xyz = &args["target_xyz"];
                self.move_arm_ik(
                    [
                        xyz[0].as_f64().unwrap_or(0.31),
                        xyz[1].as_f64().unwrap_or(0.17),
                        xyz[2].as_f64().unwrap_or(0.0),
                    ],
                    args["mode"].as_str().unwrap_or("down"),
                    args["cube_width_m"].as_f64().unwrap_or(0.04),
                    args["steps"].as_u64().unwrap_or(60) as usize,
                    args["settle_steps"].as_u64().unwrap_or(12) as usize,
                    args["gripper"].as_f64(),
                )
            }
            "open_gripper" => self.act_joint(
                json!({ "left_j6_gripper": args["val"].as_f64().unwrap_or(GRIP_OPEN_RAD) }),
                35,
                8,
            ),
            "close_gripper" => self.act_joint(
                json!({ "left_j6_gripper": args["val"].as_f64().unwrap_or(GRIP_CLOSED_RAD) }),
                40,
                16,
            ),
            "set_joints" => self.act_joint(
                args["values"].clone(),
                args["steps"].as_u64().unwrap_or(55) as usize,
                args["settle_steps"].as_u64().unwrap_or(10) as usize,
            ),
            "grasp_floor_object" => {
                let xy = &args["target_xy"];
                self.grasp_floor_object(
                    xy[0].as_f64().unwrap_or(0.31),
                    xy[1].as_f64().unwrap_or(0.17),
                    args["object_width_m"].as_f64().unwrap_or(0.04),
                    args["object_height_m"].as_f64().unwrap_or(0.04),
                )
            }
            "cradle_carry_lift" => {
                self.cradle_carry_lift(args["cube_width_m"].as_f64().unwrap_or(0.04))
            }
            "cradle_place_on_surface" => self.cradle_place_on_surface(
                args["surface_z_m"].as_f64().unwrap_or(0.44),
                args["reach_x_m"].as_f64().unwrap_or(0.445),
                args["reach_y_m"].as_f64().unwrap_or(0.16),
                args["cube_width_m"].as_f64().unwrap_or(0.04),
            ),
            "push_sweep" => {
                let a = &args["approach_xyz"];
                let xyz = [
                    a[0].as_f64().unwrap_or(0.33),
                    a[1].as_f64().unwrap_or(0.03),
                    a[2].as_f64().unwrap_or(0.055),
                ];
                self.push_sweep(
                    xyz,
                    args["push_distance_m"].as_f64().unwrap_or(0.40),
                    args["push_speed_m_s"].as_f64().unwrap_or(0.09),
                    args["retreat_m"].as_f64().unwrap_or(0.14),
                )?
            }
            "fk" => self.arena_call("fk", json!({})),
            "step" => self.arena_call(
                "act_step",
                json!({ "steps": args["steps"].as_u64().unwrap_or(20) }),
            ),
            "stop" => self.arena_call("act_stop", json!({})),
            other => json!({ "ok": false, "error": format!("Unknown motion op: {other}") }),
        })
    }
}

fn run_motion_role() -> Result<(), String> {
    let (node, events) =
        DoraNode::init_from_env().map_err(|e| format!("DoraNode::init_from_env: {e}"))?;
    let mut exec = MotionExecutor {
        node,
        events,
        pending_motion: VecDeque::new(),
        stopped: false,
        seq: 0,
    };
    while !exec.stopped {
        let next_req = if let Some(m) = exec.pending_motion.pop_front() {
            Some(m)
        } else {
            match block_on(exec.events.next()) {
                Some(Event::Input { id, data, .. }) if id.as_str() == "motion_req" => {
                    Some(decode_arrow_json(&data))
                }
                Some(Event::InputClosed { id })
                    if id.as_str() == "motion_req" || id.as_str() == "arena_res" =>
                {
                    break;
                }
                Some(Event::Stop { .. }) | None => break,
                _ => None,
            }
        };
        if let Some(req) = next_req {
            let req_id = req["req_id"].as_str().unwrap_or("").to_owned();
            let op = req["op"].as_str().unwrap_or("").to_owned();
            let result = exec.handle(&req);
            if exec.stopped {
                break;
            }
            send_json(
                &mut exec.node,
                "motion_res",
                &json!({ "req_id": req_id, "op": op, "result": result }),
            )?;
        }
    }
    Ok(())
}

/// Pure-Rust Dora 1.0.1 Skill Bridge: runs a zero-dep pure-Rust skill (via `makepad/relax` JIT or
/// frozen `rustc --release` binary) and dispatches every request over real Dora 1.0.1 Arrow IPC!
fn run_skill_bridge_role() -> Result<(), String> {
    let (mut node, mut events) =
        DoraNode::init_from_env().map_err(|e| format!("DoraNode::init_from_env: {e}"))?;

    let listener =
        TcpListener::bind("127.0.0.1:0").map_err(|e| format!("skill-bridge bind failed: {e}"))?;
    let bridge_addr = listener
        .local_addr()
        .map_err(|e| e.to_string())?
        .to_string();

    let runtime = std::env::var("SKILL_RUNTIME").unwrap_or_else(|_| "binary".to_owned());
    let mut child = if runtime == "relax" {
        let relax_bin = std::env::var("RELAX_BIN")
            .map_err(|_| "SKILL_RUNTIME=relax requires RELAX_BIN".to_owned())?;
        let pkg_dir = std::env::var("SKILL_PKG_DIR")
            .map_err(|_| "SKILL_RUNTIME=relax requires SKILL_PKG_DIR".to_owned())?;
        let pkg_name =
            std::env::var("SKILL_PKG_NAME").unwrap_or_else(|_| "nano_dora_skill".to_owned());
        Command::new(&relax_bin)
            .current_dir(&pkg_dir)
            .args(["run", "--quiet", &pkg_name])
            .env("DORA_BRIDGE_ADDR", &bridge_addr)
            .spawn()
            .map_err(|e| format!("Failed to launch Relax JIT ({relax_bin}): {e}"))?
    } else {
        let skill_bin = std::env::var("SKILL_BIN")
            .map_err(|_| "SKILL_RUNTIME=binary requires SKILL_BIN".to_owned())?;
        Command::new(&skill_bin)
            .env("DORA_BRIDGE_ADDR", &bridge_addr)
            .spawn()
            .map_err(|e| format!("Failed to launch frozen Rust skill ({skill_bin}): {e}"))?
    };

    listener.set_nonblocking(true).map_err(|e| e.to_string())?;
    let stream = loop {
        match listener.accept() {
            Ok((s, _)) => {
                let _ = s.set_nonblocking(false);
                break s;
            }
            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                    return Err(format!("Skill process exited before connecting ({status})"));
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(e) => return Err(format!("accept failed: {e}")),
        }
    };

    let mut writer = stream.try_clone().map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    let mut seq: u64 = 0;

    loop {
        line.clear();
        let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value =
            serde_json::from_str(trimmed).map_err(|e| format!("Invalid bridge RPC JSON: {e}"))?;
        let topic = req["topic"].as_str().unwrap_or("");
        let (out_topic, in_topic) = match topic {
            "perceive_req" => ("perceive_req", "perceive_res"),
            "motion_req" => ("motion_req", "motion_res"),
            other => {
                let err_line = serde_json::to_string(&json!({
                    "ok": false,
                    "error": format!("Forbidden bridge topic '{other}'")
                }))
                .unwrap();
                let _ = writeln!(writer, "{err_line}");
                continue;
            }
        };
        seq += 1;
        let req_id = format!("s{:08x}", seq);
        let dora_msg = json!({
            "req_id": req_id,
            "op": req["op"],
            "args": req["args"],
        });
        send_json(&mut node, out_topic, &dora_msg)?;

        let mut reply = json!({ "ok": false, "error": "Dora stream closed" });
        while let Some(ev) = block_on(events.next()) {
            match ev {
                Event::Input { id, data, .. } if id.as_str() == in_topic => {
                    let msg = decode_arrow_json(&data);
                    if msg["req_id"].as_str() == Some(req_id.as_str()) {
                        reply = msg["result"].clone();
                        break;
                    }
                }
                Event::Stop { .. } => break,
                _ => {}
            }
        }
        let out_str = serde_json::to_string(&reply).map_err(|e| e.to_string())?;
        writeln!(writer, "{out_str}").map_err(|e| e.to_string())?;
        writer.flush().map_err(|e| e.to_string())?;
    }

    let status = child.wait().map_err(|e| e.to_string())?;
    if !status.success() {
        return Err(format!("Skill exited with {status}"));
    }
    Ok(())
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let mut role = String::new();
    let mut i = 1;
    while i < args.len() {
        if args[i] == "--role" && i + 1 < args.len() {
            role = args[i + 1].clone();
            i += 2;
        } else {
            i += 1;
        }
    }
    let arena_url = std::env::var("ARENA_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:8766".to_owned())
        .trim_end_matches('/')
        .to_owned();

    let res = match role.as_str() {
        "arena" => run_arena_role(&arena_url),
        "perception" => run_perception_role(&arena_url),
        "motion" => run_motion_role(),
        "skill-bridge" => run_skill_bridge_role(),
        other => Err(format!(
            "Usage: nano_dora_node --role <arena|perception|motion|skill-bridge> (got '{other}')"
        )),
    };
    if let Err(e) = res {
        eprintln!("[nano_dora_node:{role}] ERROR: {e}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn odometry_is_never_assumed() {
        let good = json!({ "odometry": { "x_m": 1.0, "y_m": 2.0, "yaw_rad": 0.5 } });
        assert_eq!(odometry(&good), Ok((1.0, 2.0, 0.5)));
        for bad in [
            json!({ "ok": false, "error": "arena offline" }),
            json!({ "odometry": { "x_m": 1.0, "y_m": 2.0 } }),
            json!({ "odometry": { "x_m": 1.0, "y_m": null, "yaw_rad": 0.0 } }),
        ] {
            assert_eq!(odometry(&bad).unwrap_err()["ok"], false);
        }
    }

    #[test]
    fn an_arena_error_ends_the_motion() {
        assert!(accepted(json!({ "ok": false, "error": "HTTP 500" })).is_err());
        assert!(accepted(json!({ "ok": true, "tick": 3 })).is_ok());
    }
}
