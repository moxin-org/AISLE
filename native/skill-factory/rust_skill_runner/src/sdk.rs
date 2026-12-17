//! Zero-dependency Pure-Rust Dora 1.0.1 Skill Client SDK (`NanoSkill`).
//!
//! Runs identically under `makepad/relax` JIT (90 ms!) AND `cargo build --release` (`rustc`).
//! Every method sends a newline-JSON RPC over `DORA_BRIDGE_ADDR` to `nano_dora_node --role skill-bridge`,
//! which dispatches over real Dora 1.0.1 Arrow IPC (`perceive_req`/`motion_req`).

use std::cell::RefCell;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpStream;

use crate::json::{quote, Json};

#[derive(Clone, Copy, Debug, Default)]
pub struct Odometry {
    pub x_m: f64,
    pub y_m: f64,
    pub yaw_rad: f64,
    pub yaw_deg: f64,
}

#[derive(Clone, Copy, Debug)]
pub struct SenseState {
    pub odometry: Odometry,
    pub wheel_guard_ok: bool,
    pub tilt_deg: f64,
    pub peak_tilt_deg: f64,
}

#[derive(Clone, Debug)]
pub struct CubeDetection {
    pub color: String,
    pub base_xy: [f64; 2],
    pub distance_m: f64,
    pub bearing_rad: f64,
    pub estimated_width_m: f64,
    pub held_in_left_wrist: bool,
}

#[derive(Clone, Debug)]
pub struct TableEdge {
    pub distance_m: f64,
    pub height_m: f64,
    pub normal: [f64; 2],
    pub midpoint_xy: [f64; 2],
}

#[derive(Clone, Debug)]
pub struct Perception {
    pub odometry: Odometry,
    pub wheel_guard_ok: bool,
    pub tilt_deg: f64,
    pub peak_tilt_deg: f64,
    pub cubes: Vec<CubeDetection>,
    pub held_colors: Vec<String>,
    pub table_edge: Option<TableEdge>,
}

impl Perception {
    pub fn cube(&self, color: &str) -> Option<&CubeDetection> {
        self.cubes.iter().find(|c| c.color == color)
    }

    pub fn held_in_left_wrist(&self, color: &str) -> bool {
        self.held_colors.iter().any(|c| c == color)
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Obstacle<'a> {
    pub name: &'a str,
    pub center: [f64; 2],
    pub half: [f64; 2],
    pub yaw_deg: f64,
}

pub fn clamp(v: f64, lo: f64, hi: f64) -> f64 {
    if v < lo {
        lo
    } else if v > hi {
        hi
    } else {
        v
    }
}

pub fn dist2(a: [f64; 2], b: [f64; 2]) -> f64 {
    (a[0] - b[0]).hypot(a[1] - b[1])
}

pub fn obj_world_xy(odom: Odometry, base_xy: [f64; 2]) -> [f64; 2] {
    let c = odom.yaw_rad.cos();
    let s = odom.yaw_rad.sin();
    [
        odom.x_m + c * base_xy[0] - s * base_xy[1],
        odom.y_m + s * base_xy[0] + c * base_xy[1],
    ]
}

struct BridgeConn {
    writer: TcpStream,
    reader: BufReader<TcpStream>,
}

pub struct NanoSkill {
    conn: RefCell<BridgeConn>,
}

impl NanoSkill {
    pub fn connect_from_env() -> Result<Self, String> {
        let addr = std::env::var("DORA_BRIDGE_ADDR").map_err(|_| {
            "DORA_BRIDGE_ADDR env var not set (launch inside Dora dataflow)".to_owned()
        })?;
        Self::connect(&addr)
    }

    fn connect(addr: &str) -> Result<Self, String> {
        let writer = TcpStream::connect(addr)
            .map_err(|e| format!("connect DORA_BRIDGE_ADDR ({addr}) failed: {e}"))?;
        let reader_stream = writer.try_clone().map_err(|e| e.to_string())?;
        Ok(Self {
            conn: RefCell::new(BridgeConn {
                writer,
                reader: BufReader::new(reader_stream),
            }),
        })
    }

    fn rpc(&self, topic: &str, op: &str, args_json: &str) -> Result<Json, String> {
        let mut c = self.conn.borrow_mut();
        let line = format!(r#"{{"topic":"{topic}","op":"{op}","args":{args_json}}}"#);
        writeln!(c.writer, "{line}").map_err(|e| format!("bridge write failed: {e}"))?;
        c.writer
            .flush()
            .map_err(|e| format!("bridge flush failed: {e}"))?;
        let mut resp = String::new();
        let n = c
            .reader
            .read_line(&mut resp)
            .map_err(|e| format!("bridge read failed: {e}"))?;
        if n == 0 {
            return Err("Dora bridge closed".to_owned());
        }
        let reply = Json::parse(resp.trim())?;
        if reply.get("ok").and_then(|v| v.as_bool()) == Some(false) {
            return Err(format!("{op} failed: {reply:?}"));
        }
        Ok(reply)
    }

    // ---- Perception (`perception_node` via Dora `perceive_req`/`perceive_res`) ----
    pub fn sense(&self) -> Result<SenseState, String> {
        let j = self.rpc("perceive_req", "sense", "{}")?;
        parse_sense(&j)
    }

    pub fn perceive(
        &self,
        colors: &[&str],
        cube_height_m: f64,
        object_heights: &[(&str, f64)],
        detect_table: bool,
        scan_obstacles: bool,
    ) -> Result<Perception, String> {
        let mut col_arr = String::from("[");
        for (i, c) in colors.iter().enumerate() {
            if i > 0 {
                col_arr.push(',');
            }
            col_arr.push_str(&quote(c));
        }
        col_arr.push(']');

        let mut h_obj = String::from("{");
        for (i, (k, v)) in object_heights.iter().enumerate() {
            if i > 0 {
                h_obj.push(',');
            }
            h_obj.push_str(&format!("{}:{v:.4}", quote(k)));
        }
        h_obj.push('}');

        let args = format!(
            r#"{{"colors":{col_arr},"cube_height_m":{cube_height_m:.4},"object_heights_m":{h_obj},"detect_table":{detect_table},"scan_obstacles":{scan_obstacles}}}"#
        );
        let j = self.rpc("perceive_req", "detect", &args)?;
        let st = parse_sense(&j)?;

        let mut cubes = Vec::new();
        let mut held_colors = Vec::new();
        if let Some(entries) = j.get("cubes").and_then(|c| c.as_obj()) {
            for (cname, val) in entries {
                let held = val
                    .get("held_in_left_wrist")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false);
                if held {
                    held_colors.push(cname.clone());
                }
                if let Some(f) = val.get("fused").filter(|x| !x.is_null()) {
                    let xy = f.get("base_xy_m");
                    if let (Some(x), Some(y)) = (
                        xy.and_then(|a| a.idx(0)).and_then(|v| v.as_f64()),
                        xy.and_then(|a| a.idx(1)).and_then(|v| v.as_f64()),
                    ) {
                        cubes.push(CubeDetection {
                            color: cname.clone(),
                            base_xy: [x, y],
                            distance_m: f.get("distance_m").and_then(|v| v.as_f64()).unwrap_or(0.0),
                            bearing_rad: f
                                .get("bearing_rad")
                                .and_then(|v| v.as_f64())
                                .unwrap_or(0.0),
                            estimated_width_m: f
                                .get("estimated_width_m")
                                .and_then(|v| v.as_f64())
                                .unwrap_or(0.04),
                            held_in_left_wrist: held,
                        });
                    }
                }
            }
        }

        let table_edge = j.get("table_edge").filter(|e| !e.is_null()).and_then(|e| {
            let n = e.get("normal")?;
            let m = e.get("midpoint_xy_base")?;
            Some(TableEdge {
                distance_m: e.get("distance_m")?.as_f64()?,
                height_m: e.get("height_m").and_then(|v| v.as_f64()).unwrap_or(0.44),
                normal: [n.idx(0)?.as_f64()?, n.idx(1)?.as_f64()?],
                midpoint_xy: [m.idx(0)?.as_f64()?, m.idx(1)?.as_f64()?],
            })
        });

        Ok(Perception {
            odometry: st.odometry,
            wheel_guard_ok: st.wheel_guard_ok,
            tilt_deg: st.tilt_deg,
            peak_tilt_deg: st.peak_tilt_deg,
            cubes,
            held_colors,
            table_edge,
        })
    }

    // ---- Motion (`motion_node` via Dora `motion_req`/`motion_res`) ----
    pub fn nav_posture(&self) -> Result<(), String> {
        self.rpc("motion_req", "nav_posture", r#"{"steps":55}"#)?;
        Ok(())
    }

    pub fn observe_posture(&self) -> Result<(), String> {
        self.rpc("motion_req", "observe_posture", r#"{"steps":55}"#)?;
        Ok(())
    }

    pub fn head_look(&self, pan_rad: f64, tilt_rad: f64) -> Result<(), String> {
        self.rpc(
            "motion_req",
            "head_look",
            &format!(r#"{{"pan_rad":{pan_rad:.5},"tilt_rad":{tilt_rad:.5},"steps":28}}"#),
        )?;
        Ok(())
    }

    pub fn drive_distance(&self, distance_m: f64, speed_m_s: f64) -> Result<(), String> {
        self.rpc(
            "motion_req",
            "drive_distance",
            &format!(r#"{{"distance_m":{distance_m:.5},"speed_m_s":{speed_m_s:.4}}}"#),
        )?;
        Ok(())
    }

    pub fn strafe_distance(&self, distance_m: f64, speed_m_s: f64) -> Result<(), String> {
        self.rpc(
            "motion_req",
            "strafe_distance",
            &format!(r#"{{"distance_m":{distance_m:.5},"speed_m_s":{speed_m_s:.4}}}"#),
        )?;
        Ok(())
    }

    pub fn turn_by(&self, angle_deg: f64, turn_rate: f64) -> Result<(), String> {
        self.rpc(
            "motion_req",
            "turn_by",
            &format!(r#"{{"angle_deg":{angle_deg:.4},"turn_rate":{turn_rate:.4}}}"#),
        )?;
        Ok(())
    }

    pub fn turn_to_yaw(&self, target_yaw_deg: f64, turn_rate: f64) -> Result<(), String> {
        self.rpc(
            "motion_req",
            "turn_to_yaw",
            &format!(r#"{{"target_yaw_deg":{target_yaw_deg:.4},"turn_rate":{turn_rate:.4}}}"#),
        )?;
        Ok(())
    }

    pub fn nav_plan(
        &self,
        start: [f64; 2],
        goal: [f64; 2],
        obstacles: &[Obstacle],
        clearance_m: f64,
        bounds: Option<[f64; 4]>,
    ) -> Result<Vec<[f64; 2]>, String> {
        let mut obs_s = String::from("[");
        for (i, o) in obstacles.iter().enumerate() {
            if i > 0 {
                obs_s.push(',');
            }
            obs_s.push_str(&format!(
                r#"{{"name":{},"center":[{:.5},{:.5}],"half":[{:.5},{:.5}],"yaw_deg":{:.3}}}"#,
                quote(o.name),
                o.center[0],
                o.center[1],
                o.half[0],
                o.half[1],
                o.yaw_deg
            ));
        }
        obs_s.push(']');
        let b_field = match bounds {
            Some(b) => format!(
                r#","bounds":[{:.4},{:.4},{:.4},{:.4}]"#,
                b[0], b[1], b[2], b[3]
            ),
            None => String::new(),
        };
        let args = format!(
            r#"{{"start":[{:.5},{:.5}],"goal":[{:.5},{:.5}],"obstacles":{obs_s},"clearance_m":{clearance_m:.4}{b_field}}}"#,
            start[0], start[1], goal[0], goal[1]
        );
        let j = self.rpc("motion_req", "nav_plan", &args)?;
        if !j.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(format!("nav_plan failed: {j:?}"));
        }
        let mut wps = Vec::new();
        if let Some(arr) = j.get("waypoints").and_then(|v| v.as_arr()) {
            for item in arr {
                if let (Some(x), Some(y)) = (
                    item.idx(0).and_then(|v| v.as_f64()),
                    item.idx(1).and_then(|v| v.as_f64()),
                ) {
                    wps.push([x, y]);
                }
            }
        }
        Ok(wps)
    }

    pub fn drive_to_xy(
        &self,
        target_xy: [f64; 2],
        speed_m_s: f64,
        tol_m: f64,
    ) -> Result<(), String> {
        let args = format!(
            r#"{{"target_xy":[{:.5},{:.5}],"speed_m_s":{speed_m_s:.4},"tol_m":{tol_m:.4}}}"#,
            target_xy[0], target_xy[1]
        );
        self.rpc("motion_req", "drive_to_xy", &args)?;
        Ok(())
    }

    pub fn follow_waypoints(
        &self,
        waypoints: &[[f64; 2]],
        speed_m_s: f64,
        tol_m: f64,
    ) -> Result<(), String> {
        let mut arr = String::from("[");
        for (i, w) in waypoints.iter().enumerate() {
            if i > 0 {
                arr.push(',');
            }
            arr.push_str(&format!("[{:.5},{:.5}]", w[0], w[1]));
        }
        arr.push(']');
        let args =
            format!(r#"{{"waypoints":{arr},"speed_m_s":{speed_m_s:.4},"tol_m":{tol_m:.4}}}"#);
        self.rpc("motion_req", "follow_waypoints", &args)?;
        Ok(())
    }

    pub fn grasp_floor_object(
        &self,
        target_xy: [f64; 2],
        obj_w: f64,
        obj_h: f64,
    ) -> Result<f64, String> {
        let args = format!(
            r#"{{"target_xy":[{:.5},{:.5}],"object_width_m":{obj_w:.4},"object_height_m":{obj_h:.4}}}"#,
            target_xy[0], target_xy[1]
        );
        let j = self.rpc("motion_req", "grasp_floor_object", &args)?;
        if !j.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(format!("grasp_floor_object failed: {j:?}"));
        }
        Ok(j.get("grasp_ik_error_m")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0))
    }

    pub fn cradle_place_on_surface(
        &self,
        surface_z_m: f64,
        reach_x_m: f64,
        reach_y_m: f64,
        cube_width_m: f64,
    ) -> Result<(), String> {
        let args = format!(
            r#"{{"surface_z_m":{surface_z_m:.4},"reach_x_m":{reach_x_m:.4},"reach_y_m":{reach_y_m:.4},"cube_width_m":{cube_width_m:.4}}}"#
        );
        let j = self.rpc("motion_req", "cradle_place_on_surface", &args)?;
        if !j.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(format!("cradle_place_on_surface failed: {j:?}"));
        }
        Ok(())
    }

    pub fn push_sweep(
        &self,
        approach_xyz: [f64; 3],
        push_distance_m: f64,
        push_speed_m_s: f64,
        retreat_m: f64,
    ) -> Result<(), String> {
        let args = format!(
            r#"{{"approach_xyz":[{:.4},{:.4},{:.4}],"push_distance_m":{push_distance_m:.4},"push_speed_m_s":{push_speed_m_s:.4},"retreat_m":{retreat_m:.4}}}"#,
            approach_xyz[0], approach_xyz[1], approach_xyz[2]
        );
        let j = self.rpc("motion_req", "push_sweep", &args)?;
        if !j.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(format!("push_sweep failed: {j:?}"));
        }
        Ok(())
    }

    pub fn stop(&self) -> Result<(), String> {
        let _ = self.rpc("motion_req", "stop", "{}")?;
        Ok(())
    }
}

/// Reads odometry and the wheel guard. A reply without either is an error: a skill must
/// not act on an assumed pose or an assumed healthy base.
fn parse_sense(j: &Json) -> Result<SenseState, String> {
    let field = |section: &str, key: &str| j.get(section).and_then(|o| o.get(key));
    let pose = |key: &str| {
        field("odometry", key)
            .and_then(|v| v.as_f64())
            .ok_or_else(|| format!("reply has no odometry.{key}"))
    };
    let yaw_rad = pose("yaw_rad")?;
    let tilt = |key: &str| {
        field("wheel_guard", key)
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0)
    };
    Ok(SenseState {
        odometry: Odometry {
            x_m: pose("x_m")?,
            y_m: pose("y_m")?,
            yaw_rad,
            yaw_deg: yaw_rad.to_degrees(),
        },
        wheel_guard_ok: field("wheel_guard", "ok")
            .and_then(|v| v.as_bool())
            .ok_or("reply has no wheel_guard.ok")?,
        tilt_deg: tilt("tilt_deg"),
        peak_tilt_deg: tilt("peak_tilt_deg"),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    /// Serves `replies` in order and returns the request lines it received.
    fn bridge(replies: &[&str]) -> (NanoSkill, std::thread::JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap().to_string();
        let replies: Vec<String> = replies.iter().map(|r| r.to_string()).collect();
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut seen = Vec::new();
            for reply in &replies {
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                writeln!(stream, "{reply}").unwrap();
                seen.push(line);
            }
            seen.extend(reader.lines().map_while(Result::ok));
            seen
        });
        (NanoSkill::connect(&addr).unwrap(), server)
    }

    const SENSE: &str =
        r#"{"odometry":{"x_m":1.0,"y_m":2.0,"yaw_rad":0.0},"wheel_guard":{"ok":true}}"#;

    #[test]
    fn a_failed_motion_is_an_error() {
        let (skill, _server) = bridge(&[r#"{"ok":false,"error":"arena offline"}"#]);
        let e = skill.drive_distance(0.1, 0.1).unwrap_err();
        assert!(e.contains("arena offline"), "{e}");
    }

    #[test]
    fn missing_odometry_or_guard_is_an_error_not_a_default() {
        let (skill, _server) = bridge(&[
            SENSE,
            r#"{"wheel_guard":{"ok":true}}"#,
            r#"{"odometry":{"x_m":1.0,"y_m":2.0,"yaw_rad":0.0}}"#,
        ]);
        assert_eq!(skill.sense().unwrap().odometry.x_m, 1.0);
        assert!(skill.sense().is_err());
        assert!(skill.sense().is_err());
    }

    #[test]
    fn caller_text_cannot_inject_a_bridge_request() {
        let (skill, server) = bridge(&[SENSE]);
        let evil = "red\"],\"x\":1},\"op\":\"snapshot\",\"args\":{\"y\":[\"\n{}";
        skill.perceive(&[evil], 0.04, &[], false, false).unwrap();
        drop(skill);
        let seen = server.join().unwrap();
        assert_eq!(seen.len(), 1);
        let request = Json::parse(&seen[0]).unwrap();
        let entries = request.as_obj().unwrap();
        assert_eq!(entries.len(), 3);
        assert_eq!(request.get("op").unwrap().as_str(), Some("detect"));
        let colors = request.get("args").unwrap().get("colors").unwrap();
        assert_eq!(colors.idx(0).unwrap().as_str(), Some(evil));
    }
}
