//! 100% Pure-Rust Dora 1.0.1 Atomic Skill Factory Orchestrator (0 Python).
//!
//! Runs outer-loop Codex <-> Relax JIT / rustc <-> 4-node native Rust Dora 1.0.1 <-> Metal Arena,
//! freezes passing skills into standalone native ARM64/x86-64 binaries (`skills/<id>/skill_node`),
//! replays frozen skills offline (0 LLM calls), and optionally encodes 2x H.264 MP4 videos.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use aisle_skill_factory::audit::audit_rust_skill_source;
use aisle_skill_factory::http::{http_bytes, http_json};
use serde_json::{Value, json};

const RUST_SDK_REFERENCE: &str = r#"### Pure-Rust Dora 1.0.1 Skill SDK (`crate::sdk::NanoSkill`)
Write ONLY `skill_node.rs` (zero external crates, pure `std` + `crate::sdk`) exporting:
```rust
use crate::sdk::{clamp, obj_world_xy, CubeDetection, NanoSkill, Obstacle, Perception, TableEdge};

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    // ...
    Ok(())
}
```
Every method below travels over real 4-node Dora 1.0.1 Arrow IPC (`skill_node` -> `perception_node` / `motion_node` -> `arena_node`):

1. **Perception (`perception_node`)**:
   - `skill.sense() -> Result<SenseState, String>` (`odometry { x_m, y_m, yaw_rad, yaw_deg }`, `wheel_guard_ok`, `tilt_deg`, `peak_tilt_deg`)
   - `skill.perceive(colors: &[&str], cube_height_m: f64, object_heights: &[(&str, f64)], detect_table: bool, scan_obstacles: bool) -> Result<Perception, String>`
     - `det.odometry`, `det.wheel_guard_ok`, `det.cube("red") -> Option<&CubeDetection>` (`base_xy: [f64; 2]`, `distance_m`, `bearing_rad`, `estimated_width_m`, `held_in_left_wrist`)
     - `det.table_edge: Option<TableEdge>` (`distance_m`, `height_m`, `normal: [nx, ny]`, `midpoint_xy: [mx, my]`)

2. **Motion & Manipulation (`motion_node`)**:
   - `skill.nav_posture() -> Result<(), String>`
   - `skill.observe_posture() -> Result<(), String>`
   - `skill.head_look(pan_rad: f64, tilt_rad: f64) -> Result<(), String>`
   - `skill.drive_distance(distance_m: f64, speed_m_s: f64) -> Result<(), String>`
   - `skill.strafe_distance(distance_m: f64, speed_m_s: f64) -> Result<(), String>`
   - `skill.turn_to_yaw(target_yaw_deg: f64, turn_rate: f64) -> Result<(), String>`
   - `skill.turn_by(angle_deg: f64, turn_rate: f64) -> Result<(), String>`
   - `skill.nav_plan(start: [f64; 2], goal: [f64; 2], obstacles: &[Obstacle], clearance_m: f64, bounds: Option<[f64; 4]>) -> Result<Vec<[f64; 2]>, String>`
   - `skill.drive_to_xy(target_xy: [f64; 2], speed_m_s: f64, tol_m: f64) -> Result<(), String>`
   - `skill.follow_waypoints(waypoints: &[[f64; 2]], speed_m_s: f64, tol_m: f64) -> Result<(), String>`
   - `skill.grasp_floor_object(target_xy: [f64; 2], obj_w: f64, obj_h: f64) -> Result<f64, String>` (returns IK error m; uses 5-point Cartesian descent + balanced 0.42 pinch + 220-step smooth wrist curl; best target base_xy is `x in [0.292, 0.328], y in [0.152, 0.188]`)
   - `skill.cradle_place_on_surface(surface_z_m: f64, reach_x_m: f64, reach_y_m: f64, cube_width_m: f64) -> Result<(), String>` (dock perpendicular to `table_edge.normal` at `distance_m ~ 0.365 m`, NEVER `< 0.33 m`!)
   - `skill.push_sweep(approach_xyz: [f64; 3], push_distance_m: f64, push_speed_m_s: f64, retreat_m: f64) -> Result<(), String>` (align crate behind paddle at `x in [0.40, 0.45], y in [-0.01, 0.06]`)
   - `skill.stop() -> Result<(), String>`

STRICT PROHIBITION: NEVER use `std::net`, `TcpStream`, `std::fs`, `std::process`, `unsafe`, or `/debug/*`. Use ONLY `NanoSkill`!
"#;

#[derive(Clone, Debug)]
struct Cli {
    studio_root: PathBuf,
    arena_url: String,
    dora_bin: PathBuf,
    relax_bin: Option<PathBuf>,
    codex_bin: PathBuf,
    ffmpeg_bin: PathBuf,
    runtime: String, // auto | relax | binary | rustc
    scenario: Option<String>,
    run_frozen: Option<String>,
    skill_file: Option<PathBuf>,
    outer_agent: String,
    max_rounds: usize,
    round: Option<usize>,
    record_video: bool,
    sim_fps: u32,
    speed: f64,
    freeze_after: bool,
}

fn find_exe_candidates(env_key: &str, candidates: &[PathBuf], fallback: &str) -> PathBuf {
    if let Some(v) = std::env::var_os(env_key) {
        let p = PathBuf::from(v);
        if p.is_file() {
            return p;
        }
    }
    for c in candidates {
        if c.is_file() {
            return c.clone();
        }
    }
    PathBuf::from(fallback)
}

fn parse_cli() -> Result<Cli, String> {
    let args: Vec<String> = std::env::args().collect();
    let home = std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_default();
    let mut studio_root = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut arena_url =
        std::env::var("ARENA_URL").unwrap_or_else(|_| "http://127.0.0.1:8766".to_owned());
    let mut dora_bin = find_exe_candidates(
        "DOROBOT_DORA_BIN",
        &[
            home.join(".cargo/bin/dora"),
            PathBuf::from("/opt/homebrew/bin/dora"),
        ],
        "dora",
    );
    let default_relax = [
        home.join(".octos-jit/relax/target/release/relax"),
        home.join("home/relax/target/release/relax"),
        home.join("relax/target/release/relax"),
        home.join(".local/bin/relax"),
    ]
    .into_iter()
    .find(|p| p.is_file());
    let mut relax_bin = std::env::var_os("AISLE_JIT_RUNNER")
        .or_else(|| std::env::var_os("DOROBOT_RELAX_BIN"))
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or(default_relax);
    let mut codex_bin = find_exe_candidates(
        "CODEX_BIN",
        &[
            PathBuf::from("/opt/homebrew/bin/codex"),
            home.join(".local/bin/codex"),
        ],
        "codex",
    );
    let mut ffmpeg_bin = find_exe_candidates(
        "FFMPEG_BIN",
        &[
            PathBuf::from("/opt/homebrew/bin/ffmpeg"),
            PathBuf::from("/usr/local/bin/ffmpeg"),
        ],
        "ffmpeg",
    );
    let mut runtime = "auto".to_owned();
    let mut scenario = None;
    let mut run_frozen = None;
    let mut skill_file = None;
    let mut outer_agent = "codex".to_owned();
    let mut max_rounds = 4usize;
    let mut round = None;
    let mut record_video = false;
    let mut sim_fps = 10u32;
    let mut speed = 2.0f64;
    let mut freeze_after = true;

    let mut i = 1;
    while i < args.len() {
        let next = |idx: usize| -> Result<String, String> {
            args.get(idx + 1)
                .cloned()
                .ok_or_else(|| format!("Missing value for {}", args[idx]))
        };
        match args[i].as_str() {
            "--studio-root" => {
                studio_root = PathBuf::from(next(i)?);
                i += 2;
            }
            "--arena" => {
                arena_url = next(i)?;
                i += 2;
            }
            "--dora-bin" => {
                dora_bin = PathBuf::from(next(i)?);
                i += 2;
            }
            "--relax-bin" => {
                relax_bin = Some(PathBuf::from(next(i)?));
                i += 2;
            }
            "--codex-bin" => {
                codex_bin = PathBuf::from(next(i)?);
                i += 2;
            }
            "--ffmpeg" => {
                ffmpeg_bin = PathBuf::from(next(i)?);
                i += 2;
            }
            "--runtime" => {
                runtime = next(i)?;
                i += 2;
            }
            "--scenario" => {
                scenario = Some(next(i)?);
                i += 2;
            }
            "--run-frozen" | "--replay-skill" => {
                run_frozen = Some(next(i)?);
                i += 2;
            }
            "--skill-file" => {
                skill_file = Some(PathBuf::from(next(i)?));
                i += 2;
            }
            "--outer-agent" => {
                outer_agent = next(i)?;
                i += 2;
            }
            "--max-rounds" => {
                max_rounds = next(i)?.parse().map_err(|_| "bad --max-rounds")?;
                i += 2;
            }
            "--round" => {
                round = Some(next(i)?.parse().map_err(|_| "bad --round")?);
                i += 2;
            }
            "--record-video" | "--export-mp4" => {
                record_video = true;
                i += 1;
            }
            "--no-freeze" => {
                freeze_after = false;
                i += 1;
            }
            "--sim-fps" | "--video-fps" => {
                sim_fps = next(i)?.parse().map_err(|_| "bad --sim-fps")?;
                i += 2;
            }
            "--speed" => {
                speed = next(i)?.parse().map_err(|_| "bad --speed")?;
                i += 2;
            }
            // Silently tolerate legacy --python-bin flag if passed by old scripts
            "--python-bin" => {
                i += 2;
            }
            other => return Err(format!("Unknown argument: {other}")),
        }
    }
    Ok(Cli {
        studio_root,
        arena_url: arena_url.trim_end_matches('/').to_owned(),
        dora_bin,
        relax_bin,
        codex_bin,
        ffmpeg_bin,
        runtime,
        scenario,
        run_frozen,
        skill_file,
        outer_agent,
        max_rounds,
        round,
        record_video,
        sim_fps,
        speed,
        freeze_after,
    })
}

fn find_nano_dora_node(studio_root: &Path) -> Result<PathBuf, String> {
    if let Ok(exe) = std::env::current_exe() {
        let sib = exe.with_file_name("nano_dora_node");
        if sib.is_file() {
            return Ok(sib);
        }
    }
    for rel in [
        "target/release/nano_dora_node",
        "target/debug/nano_dora_node",
    ] {
        let p = studio_root.join(rel);
        if p.is_file() {
            return Ok(p);
        }
    }
    Err("Missing `nano_dora_node` binary (build with `cargo build -p dorobot-dora-factory --release`)".to_owned())
}

fn write_dataflow_yaml(
    out_path: &Path,
    dora_node_bin: &Path,
    arena_url: &str,
    use_relax: bool,
    relax_bin: Option<&Path>,
    runner_dir: &Path,
    frozen_bin: Option<&Path>,
) -> io::Result<()> {
    let node_path = dora_node_bin.display();
    let skill_env = if use_relax {
        let rb = relax_bin
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "relax".to_owned());
        format!(
            "      SKILL_RUNTIME: \"relax\"\n      RELAX_BIN: \"{rb}\"\n      SKILL_PKG_DIR: \"{}\"\n      SKILL_PKG_NAME: \"nano_dora_skill\"",
            runner_dir.display()
        )
    } else {
        let sb = frozen_bin
            .map(|p| p.display().to_string())
            .unwrap_or_default();
        format!("      SKILL_RUNTIME: \"binary\"\n      SKILL_BIN: \"{sb}\"")
    };

    let yaml = format!(
        r#"nodes:
  - id: arena_node
    path: {node_path}
    args: --role arena
    env:
      ARENA_URL: "{arena_url}"
    inputs:
      arena_req: motion_node/arena_req
    outputs:
      - arena_res

  - id: perception_node
    path: {node_path}
    args: --role perception
    env:
      ARENA_URL: "{arena_url}"
    inputs:
      perceive_req: skill_node/perceive_req
    outputs:
      - perceive_res

  - id: motion_node
    path: {node_path}
    args: --role motion
    inputs:
      motion_req: skill_node/motion_req
      arena_res: arena_node/arena_res
    outputs:
      - arena_req
      - motion_res

  - id: skill_node
    path: {node_path}
    args: --role skill-bridge
    env:
{skill_env}
    inputs:
      perceive_res: perception_node/perceive_res
      motion_res: motion_node/motion_res
    outputs:
      - perceive_req
      - motion_req
"#
    );
    fs::write(out_path, yaml)
}

fn compile_skill_release(runner_dir: &Path) -> Result<PathBuf, String> {
    let out = Command::new("cargo")
        .current_dir(runner_dir)
        .args(["build", "--release"])
        .output()
        .map_err(|e| format!("cargo build --release failed: {e}"))?;
    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!("rustc --release build failed:\n{err}"));
    }
    let bin = runner_dir.join("target/release/nano_dora_skill");
    if !bin.is_file() {
        return Err(format!("Built binary not found at {}", bin.display()));
    }
    Ok(bin)
}

fn check_skill_compile(
    runner_dir: &Path,
    use_relax: bool,
    relax_bin: Option<&Path>,
) -> Result<(), String> {
    let out = if use_relax {
        let rb = relax_bin.ok_or_else(|| "Missing relax binary".to_owned())?;
        Command::new(rb)
            .current_dir(runner_dir)
            .args(["check", "nano_dora_skill"])
            .output()
            .map_err(|e| format!("relax check failed: {e}"))?
    } else {
        Command::new("cargo")
            .current_dir(runner_dir)
            .args(["check"])
            .output()
            .map_err(|e| format!("cargo check failed: {e}"))?
    };
    if !out.status.success() {
        let stderr = String::from_utf8_lossy(&out.stderr);
        let stdout = String::from_utf8_lossy(&out.stdout);
        return Err(format!("{stdout}\n{stderr}"));
    }
    Ok(())
}

fn run_dora_with_timeout(
    dora_bin: &Path,
    df_path: &Path,
    run_dir: &Path,
    timeout_s: u64,
) -> (i32, bool, String) {
    let mut child = match Command::new(dora_bin)
        .current_dir(run_dir)
        .args(["run", df_path.to_str().unwrap_or("dataflow.yml")])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(e) => return (1, false, format!("Failed to spawn dora: {e}")),
    };
    let start = Instant::now();
    let deadline = Duration::from_secs(timeout_s);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => {
                let out = child.wait_with_output().ok();
                let (rc, text) = match out {
                    Some(o) => (
                        o.status.code().unwrap_or(1),
                        format!(
                            "{}\n{}",
                            String::from_utf8_lossy(&o.stdout),
                            String::from_utf8_lossy(&o.stderr)
                        ),
                    ),
                    None => (1, String::new()),
                };
                return (rc, false, text);
            }
            Ok(None) => {
                if start.elapsed() >= deadline {
                    let _ = child.kill();
                    let out = child.wait_with_output().ok();
                    let text = out
                        .map(|o| {
                            format!(
                                "{}\n{}\n--- TIMEOUT ({timeout_s}s) ---",
                                String::from_utf8_lossy(&o.stdout),
                                String::from_utf8_lossy(&o.stderr)
                            )
                        })
                        .unwrap_or_else(|| format!("--- TIMEOUT ({timeout_s}s) ---"));
                    return (124, true, text);
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(e) => return (1, false, format!("wait error: {e}")),
        }
    }
}

fn capture_keyframes(arena_url: &str, run_dir: &Path) {
    let kf_dir = run_dir.join("keyframes");
    let _ = fs::create_dir_all(&kf_dir);
    let cam_dir = run_dir.join("camera");
    if let Ok(entries) = fs::read_dir(&cam_dir) {
        let mut pngs: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("png"))
            .collect();
        pngs.sort();
        if let Some(first) = pngs.first() {
            let _ = fs::copy(first, kf_dir.join("start.png"));
        }
        if !pngs.is_empty() {
            let _ = fs::copy(&pngs[pngs.len() / 2], kf_dir.join("mid.png"));
            let _ = fs::copy(pngs.last().unwrap(), kf_dir.join("final.png"));
        }
    }
    for (cam, name) in [("topdown", "topdown_final.png"), ("head", "head_final.png")] {
        if let Ok(bytes) = http_bytes(arena_url, &format!("/camera/{cam}.png")) {
            let _ = fs::write(kf_dir.join(name), bytes);
        }
    }
}

fn encode_mp4(
    ffmpeg_bin: &Path,
    cam_dir: &Path,
    out_mp4: &Path,
    out_fps: f64,
) -> Result<Value, String> {
    if let Some(p) = out_mp4.parent() {
        let _ = fs::create_dir_all(p);
    }
    let out = Command::new(ffmpeg_bin)
        .args([
            "-y",
            "-framerate",
            &format!("{out_fps:.3}"),
            "-i",
            &cam_dir.join("%06d.png").to_string_lossy(),
            "-vf",
            "scale=1280:800:flags=lanczos",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            &out_mp4.to_string_lossy(),
        ])
        .output()
        .map_err(|e| format!("ffmpeg spawn failed: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "ffmpeg failed: {}",
            String::from_utf8_lossy(&out.stderr)
        ));
    }
    let size = fs::metadata(out_mp4).map(|m| m.len()).unwrap_or(0);
    Ok(json!({ "size_bytes": size, "resolution": "1280x800", "codec": "h264" }))
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> io::Result<()> {
    if dst.exists() {
        fs::remove_dir_all(dst)?;
    }
    fs::create_dir_all(dst)?;
    for entry in fs::read_dir(src)? {
        let entry = entry?;
        let p = entry.path();
        let target = dst.join(entry.file_name());
        if p.is_dir() {
            copy_dir_recursive(&p, &target)?;
        } else {
            fs::copy(&p, &target)?;
        }
    }
    Ok(())
}

fn prompt_codex_rust(
    codex_bin: &Path,
    studio_root: &Path,
    scenario: &Value,
    round_num: usize,
    prev_code: Option<&str>,
    prev_feedback: Option<&str>,
    out_rs_path: &Path,
) -> Result<String, String> {
    let mut prompt = format!(
        "You are authoring a pure-Rust inner-loop Dora 1.0.1 skill (`skill_node.rs`) for Adora Nano.\n\n\
         ### Scenario: {} — {}\n\
         ### Task Instruction:\n{}\n\n\
         ### Physical Judge Criteria (for awareness; NEVER access /debug/*):\n{}\n\n\
         {}\n",
        scenario["id"].as_str().unwrap_or(""),
        scenario["title"].as_str().unwrap_or(""),
        scenario["instruction"].as_str().unwrap_or(""),
        serde_json::to_string_pretty(&scenario["judge_predicates"]).unwrap_or_default(),
        RUST_SDK_REFERENCE
    );
    if let (Some(code), Some(fb)) = (prev_code, prev_feedback) {
        prompt.push_str(&format!(
            "\n### Round {} Failure Feedback:\n{}\n\n### Previous `skill_node.rs`:\n```rust\n{}\n```\n\
             Fix the physical or compile issue cleanly.",
            round_num.saturating_sub(1),
            fb,
            code
        ));
    }
    prompt.push_str("\nOutput ONLY the complete valid Rust source code for `skill_node.rs` inside one ```rust ... ``` fenced block.");

    let out_msg = out_rs_path.with_extension("codex_reply.txt");
    let status = Command::new(codex_bin)
        .current_dir(studio_root)
        .args([
            "exec",
            "--skip-git-repo-check",
            "-o",
            &out_msg.to_string_lossy(),
            &prompt,
        ])
        .status()
        .map_err(|e| format!("Failed to invoke codex: {e}"))?;
    if !status.success() {
        return Err(format!("codex exec exited with {status}"));
    }
    let reply = fs::read_to_string(&out_msg).map_err(|e| e.to_string())?;
    let extracted = if let Some(s) = reply.find("```rust") {
        let rest = &reply[s + 7..];
        rest.split("```").next().unwrap_or(rest).trim().to_owned()
    } else if let Some(s) = reply.find("```") {
        let rest = &reply[s + 3..];
        rest.split("```").next().unwrap_or(rest).trim().to_owned()
    } else {
        reply.trim().to_owned()
    };
    fs::write(out_rs_path, &extracted).map_err(|e| e.to_string())?;
    Ok(extracted)
}

type EpisodeResult = (bool, Value, i32, f64, usize, f64, String);

#[allow(clippy::too_many_arguments)]
fn execute_episode(
    cli: &Cli,
    dora_node_bin: &Path,
    runner_dir: &Path,
    scenario: &Value,
    run_dir: &Path,
    use_relax: bool,
    frozen_bin: Option<&Path>,
    record_video: bool,
) -> Result<EpisodeResult, String> {
    if run_dir.exists() {
        let _ = fs::remove_dir_all(run_dir);
    }
    fs::create_dir_all(run_dir).map_err(|e| e.to_string())?;

    let t0 = Instant::now();
    http_json(
        &cli.arena_url,
        "POST",
        "/reset",
        Some(&json!({
            "scene": scenario["scene"],
            "robot_start": scenario.get("robot_start").cloned().unwrap_or_else(|| json!([0.0, 0.0, 0.0])),
            "dynamic_objects": scenario.get("dynamic_objects").cloned().unwrap_or_else(|| json!([])),
        })),
    )
    .map_err(|e| e.to_string())?;

    let mut actual_sim_fps = cli.sim_fps as f64;
    if record_video {
        let vstart = http_json(
            &cli.arena_url,
            "POST",
            "/video/start",
            Some(&json!({
                "out_dir": run_dir.to_string_lossy(),
                "fps": cli.sim_fps,
                "robot": "Adora Nano",
                "view": "operator",
            })),
        )
        .map_err(|e| e.to_string())?;
        let stride = vstart["stride_ticks"]
            .as_u64()
            .unwrap_or((100 / cli.sim_fps.max(1)) as u64)
            .max(1);
        actual_sim_fps = 100.0 / stride as f64;
    }

    let df_path = run_dir.join("dataflow.yml");
    write_dataflow_yaml(
        &df_path,
        dora_node_bin,
        &cli.arena_url,
        use_relax,
        cli.relax_bin.as_deref(),
        runner_dir,
        frozen_bin,
    )
    .map_err(|e| e.to_string())?;

    let timeout_s = scenario["timeout_s"].as_u64().unwrap_or(360).max(480) + 300;
    let (rc, timed_out, log_text) =
        run_dora_with_timeout(&cli.dora_bin, &df_path, run_dir, timeout_s);
    let _ = fs::write(run_dir.join("dora.log"), &log_text);

    let frames = if record_video {
        let vstop = http_json(&cli.arena_url, "POST", "/video/stop", Some(&json!({})))
            .map_err(|e| e.to_string())?;
        vstop["video_frames"].as_u64().unwrap_or(0) as usize
    } else {
        0
    };
    capture_keyframes(&cli.arena_url, run_dir);

    let verdict = http_json(
        &cli.arena_url,
        "POST",
        "/debug/judge",
        Some(&json!({
            "predicates": scenario["judge_predicates"],
            "write_result_path": run_dir.join("result.json").to_string_lossy(),
        })),
    )
    .map_err(|e| e.to_string())?;
    let wall_s = t0.elapsed().as_secs_f64();
    let passed = verdict["passed"].as_bool().unwrap_or(false) && !timed_out;
    Ok((
        passed,
        verdict,
        rc,
        wall_s,
        frames,
        actual_sim_fps,
        log_text,
    ))
}

#[allow(clippy::too_many_arguments)]
fn freeze_skill_package(
    factory_dir: &Path,
    dora_node_bin: &Path,
    runner_dir: &Path,
    arena_url: &str,
    scenario: &Value,
    skill_code: &str,
    run_dir: &Path,
    verdict: &Value,
    outer_agent: &str,
    solved_round: usize,
    wall_s: f64,
    frames: usize,
    runtime_label: &str,
) -> Result<PathBuf, String> {
    let sid = scenario["id"].as_str().ok_or("Scenario missing id")?;
    let pkg_dir = factory_dir.join("skills").join(sid);
    fs::create_dir_all(&pkg_dir).map_err(|e| e.to_string())?;

    // Write pure-Rust skill source & compile production standalone binary via `rustc --release`!
    fs::write(pkg_dir.join("skill_node.rs"), skill_code).map_err(|e| e.to_string())?;
    fs::write(runner_dir.join("src/skill_node.rs"), skill_code).map_err(|e| e.to_string())?;
    let built_bin = compile_skill_release(runner_dir)?;
    let frozen_bin = pkg_dir.join("skill_node");
    fs::copy(&built_bin, &frozen_bin).map_err(|e| e.to_string())?;

    // Write pure-Rust production dataflow.yml (0 Python!)
    write_dataflow_yaml(
        &pkg_dir.join("dataflow.yml"),
        dora_node_bin,
        arena_url,
        false,
        None,
        runner_dir,
        Some(&frozen_bin),
    )
    .map_err(|e| e.to_string())?;

    // Sync evidence files
    for fname in ["result.json", "recording.json", "frame.png", "dora.log"] {
        let src = run_dir.join(fname);
        if src.is_file() {
            let _ = fs::copy(&src, pkg_dir.join(fname));
        }
    }
    if run_dir.join("result.json").is_file() {
        let _ = fs::copy(run_dir.join("result.json"), pkg_dir.join("verdict.json"));
    }
    if run_dir.join("keyframes").is_dir() {
        let dst_kf = pkg_dir.join("keyframes");
        let _ = fs::create_dir_all(&dst_kf);
        if let Ok(entries) = fs::read_dir(run_dir.join("keyframes")) {
            for e in entries.flatten() {
                if e.path().is_file() {
                    let _ = fs::copy(e.path(), dst_kf.join(e.file_name()));
                }
            }
        }
    }
    if run_dir.join("camera").is_dir() {
        let _ = copy_dir_recursive(&run_dir.join("camera"), &pkg_dir.join("camera"));
    }

    let skill_meta = json!({
        "id": sid,
        "title": scenario["title"],
        "outer_agent": outer_agent,
        "runtime": runtime_label,
        "language": "rust",
        "passed": true,
        "solved_on_round": solved_round,
        "ticks": verdict["tick"],
        "sim_time_s": verdict["sim_time_s"],
        "wall_time_s": (wall_s * 100.0).round() / 100.0,
        "video_frames": if frames > 0 {
            frames
        } else {
            fs::read_to_string(pkg_dir.join("skill.json"))
                .ok()
                .and_then(|t| serde_json::from_str::<Value>(&t).ok())
                .and_then(|v| v["video_frames"].as_u64())
                .unwrap_or(0) as usize
        },
        "checks": verdict["checks"],
    });
    fs::write(
        pkg_dir.join("skill.json"),
        serde_json::to_vec_pretty(&skill_meta).map_err(|e| e.to_string())?,
    )
    .map_err(|e| e.to_string())?;
    Ok(pkg_dir)
}

fn print_verdict(
    tag: &str,
    passed: bool,
    verdict: &Value,
    wall_s: f64,
    frames: usize,
    rc: i32,
    rt: &str,
) {
    println!(
        "[{tag}] passed={passed} runtime={rt} ticks={} sim_t={:.2}s wall_t={wall_s:.2}s frames={frames} dora_rc={rc}",
        verdict["tick"].as_u64().unwrap_or(0),
        verdict["sim_time_s"].as_f64().unwrap_or(0.0),
    );
    if let Some(checks) = verdict["checks"].as_array() {
        for c in checks {
            let mark = if c["passed"].as_bool().unwrap_or(false) {
                "PASS"
            } else {
                "FAIL"
            };
            println!(
                "    [{mark}] {}: {}",
                c["name"].as_str().unwrap_or(""),
                c["detail"].as_str().unwrap_or("")
            );
        }
    }
}

fn main() {
    let cli = match parse_cli() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("[dora_skill_factory] CLI error: {e}");
            std::process::exit(2);
        }
    };

    let health = match http_json(&cli.arena_url, "GET", "/health", None) {
        Ok(h) => h,
        Err(e) => {
            eprintln!(
                "[dora_skill_factory] Arena offline at {}: {e}",
                cli.arena_url
            );
            std::process::exit(1);
        }
    };
    println!("[dora_skill_factory] Pure-Rust 0-Python Arena healthy: {health}");

    let dora_node_bin = match find_nano_dora_node(&cli.studio_root) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("[dora_skill_factory] {e}");
            std::process::exit(1);
        }
    };
    let factory_dir = if cli.studio_root.join("scenarios").is_dir() {
        cli.studio_root.clone()
    } else if cli
        .studio_root
        .join("native/skill-factory/scenarios")
        .is_dir()
    {
        cli.studio_root.join("native/skill-factory")
    } else {
        cli.studio_root.join("tools/dora_skill_factory")
    };
    let runner_dir = factory_dir.join("rust_skill_runner");

    // Mode 1: Replay frozen pure-Rust skill (0 LLM calls, 0 Python!)
    if let Some(sid) = cli.run_frozen.as_deref() {
        let sc_path = factory_dir.join("scenarios").join(format!("{sid}.json"));
        let pkg_dir = factory_dir.join("skills").join(sid);
        let rs_path = pkg_dir.join("skill_node.rs");
        let bin_path = pkg_dir.join("skill_node");
        let scenario: Value = match fs::read_to_string(&sc_path)
            .and_then(|s| serde_json::from_str(&s).map_err(|e| io::Error::other(e.to_string())))
        {
            Ok(v) => v,
            Err(e) => {
                eprintln!(
                    "[dora_skill_factory] Missing scenario {}: {e}",
                    sc_path.display()
                );
                std::process::exit(1);
            }
        };
        let skill_code = match fs::read_to_string(&rs_path) {
            Ok(c) => c,
            Err(e) => {
                eprintln!(
                    "[dora_skill_factory] Missing pure-Rust skill {}: {e}",
                    rs_path.display()
                );
                std::process::exit(1);
            }
        };
        let issues = audit_rust_skill_source(&skill_code);
        if !issues.is_empty() {
            eprintln!("[dora_skill_factory] Anti-cheat audit failed: {issues:?}");
            std::process::exit(1);
        }

        let want_relax = match cli.runtime.as_str() {
            "relax" => true,
            "binary" | "rustc" => false,
            _ => !bin_path.is_file() && cli.relax_bin.is_some(),
        };
        let frozen_bin_opt = if want_relax {
            if let Err(e) = fs::write(runner_dir.join("src/skill_node.rs"), &skill_code) {
                eprintln!("[dora_skill_factory] Write runner skill failed: {e}");
                std::process::exit(1);
            }
            None
        } else if bin_path.is_file() {
            Some(bin_path.clone())
        } else {
            let _ = fs::write(runner_dir.join("src/skill_node.rs"), &skill_code);
            match compile_skill_release(&runner_dir) {
                Ok(b) => Some(b),
                Err(e) => {
                    eprintln!("[dora_skill_factory] {e}");
                    std::process::exit(1);
                }
            }
        };

        let rt_label = if want_relax {
            "relax-jit+dora1.0.1"
        } else {
            "rustc-native+dora1.0.1"
        };
        let run_dir = factory_dir.join("runs").join(format!("_rust_run_{sid}"));
        match execute_episode(
            &cli,
            &dora_node_bin,
            &runner_dir,
            &scenario,
            &run_dir,
            want_relax,
            frozen_bin_opt.as_deref(),
            cli.record_video,
        ) {
            Ok((passed, verdict, rc, wall_s, frames, actual_fps, _)) => {
                print_verdict(sid, passed, &verdict, wall_s, frames, rc, rt_label);
                if !passed {
                    std::process::exit(1);
                }
                if cli.freeze_after {
                    match freeze_skill_package(
                        &factory_dir,
                        &dora_node_bin,
                        &runner_dir,
                        &cli.arena_url,
                        &scenario,
                        &skill_code,
                        &run_dir,
                        &verdict,
                        "rust-dora-factory",
                        1,
                        wall_s,
                        frames,
                        rt_label,
                    ) {
                        Ok(p) => println!("[{sid}] FROZEN PURE-RUST DORA SKILL -> {}", p.display()),
                        Err(e) => {
                            eprintln!("[{sid}] Freeze failed: {e}");
                            std::process::exit(1);
                        }
                    }
                }
                if cli.record_video {
                    let out_fps = actual_fps * cli.speed;
                    let mp4 = factory_dir.join("videos").join(format!("{sid}_2x.mp4"));
                    match encode_mp4(&cli.ffmpeg_bin, &run_dir.join("camera"), &mp4, out_fps) {
                        Ok(info) => println!("[{sid}] ENCODED MP4 -> {} ({info})", mp4.display()),
                        Err(e) => {
                            eprintln!("[{sid}] ffmpeg error: {e}");
                            std::process::exit(1);
                        }
                    }
                }
            }
            Err(e) => {
                eprintln!("[{sid}] Episode failed: {e}");
                std::process::exit(1);
            }
        }
        return;
    }

    // Mode 2: Outer-loop authoring / verification for a scenario (`--scenario <id>`)
    let Some(sid) = cli.scenario.as_deref() else {
        eprintln!(
            "Usage: dora_skill_factory --run-frozen <id> | --scenario <id> [--skill-file <path.rs>] [--outer-agent codex] [--runtime auto|relax|rustc]"
        );
        std::process::exit(2);
    };
    let sc_path = factory_dir.join("scenarios").join(format!("{sid}.json"));
    let scenario: Value = match fs::read_to_string(&sc_path)
        .and_then(|s| serde_json::from_str(&s).map_err(|e| io::Error::other(e.to_string())))
    {
        Ok(v) => v,
        Err(e) => {
            eprintln!(
                "[dora_skill_factory] Failed to load {}: {e}",
                sc_path.display()
            );
            std::process::exit(1);
        }
    };

    let use_relax_iter = match cli.runtime.as_str() {
        "relax" => cli.relax_bin.is_some(),
        "rustc" | "binary" => false,
        _ => cli.relax_bin.is_some(),
    };
    let rt_label = if use_relax_iter {
        "relax-jit+dora1.0.1"
    } else {
        "rustc+dora1.0.1"
    };
    let rounds: Vec<usize> = match cli.round {
        Some(r) => vec![r],
        None => (1..=cli.max_rounds).collect(),
    };

    let mut prev_code: Option<String> = None;
    let mut prev_fb: Option<String> = None;

    for rnum in rounds {
        let run_dir = factory_dir.join("runs").join(format!("{sid}_r{rnum}"));
        let _ = fs::create_dir_all(&run_dir);
        let code = if let Some(sf) = &cli.skill_file {
            match fs::read_to_string(sf) {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("[round {rnum}] Failed to read {}: {e}", sf.display());
                    std::process::exit(1);
                }
            }
        } else {
            println!(
                "=== [{}] Authoring pure-Rust skill_node.rs for {sid} (round {rnum}, runtime={rt_label}) ===",
                cli.outer_agent
            );
            match prompt_codex_rust(
                &cli.codex_bin,
                &cli.studio_root,
                &scenario,
                rnum,
                prev_code.as_deref(),
                prev_fb.as_deref(),
                &run_dir.join("skill_node.rs"),
            ) {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("[round {rnum}] Codex error: {e}");
                    prev_fb = Some(e);
                    continue;
                }
            }
        };

        let issues = audit_rust_skill_source(&code);
        if !issues.is_empty() {
            let msg = format!("Anti-cheat audit rejected skill_node.rs: {issues:?}");
            eprintln!("[round {rnum}] {msg}");
            prev_code = Some(code);
            prev_fb = Some(msg);
            if cli.skill_file.is_some() {
                std::process::exit(1);
            }
            continue;
        }

        if let Err(e) = fs::write(runner_dir.join("src/skill_node.rs"), &code) {
            eprintln!("[round {rnum}] Write runner failed: {e}");
            std::process::exit(1);
        }
        if let Err(e) = check_skill_compile(&runner_dir, use_relax_iter, cli.relax_bin.as_deref()) {
            let msg = format!("Rust compile/check error:\n{e}");
            eprintln!("[round {rnum}] {msg}");
            prev_code = Some(code);
            prev_fb = Some(msg);
            if cli.skill_file.is_some() {
                std::process::exit(1);
            }
            continue;
        }

        let built_opt = if use_relax_iter {
            None
        } else {
            match compile_skill_release(&runner_dir) {
                Ok(b) => Some(b),
                Err(e) => {
                    prev_code = Some(code);
                    prev_fb = Some(e);
                    continue;
                }
            }
        };

        println!(
            "=== [{}] Running {sid} round {rnum} via real 4-node pure-Rust Dora 1.0.1 ({rt_label}) ===",
            cli.outer_agent
        );
        match execute_episode(
            &cli,
            &dora_node_bin,
            &runner_dir,
            &scenario,
            &run_dir,
            use_relax_iter,
            built_opt.as_deref(),
            cli.record_video,
        ) {
            Ok((passed, verdict, rc, wall_s, frames, actual_fps, log_text)) => {
                print_verdict(
                    &format!("round {rnum}"),
                    passed,
                    &verdict,
                    wall_s,
                    frames,
                    rc,
                    rt_label,
                );
                if passed {
                    match freeze_skill_package(
                        &factory_dir,
                        &dora_node_bin,
                        &runner_dir,
                        &cli.arena_url,
                        &scenario,
                        &code,
                        &run_dir,
                        &verdict,
                        &cli.outer_agent,
                        rnum,
                        wall_s,
                        frames,
                        rt_label,
                    ) {
                        Ok(pkg) => println!(
                            "[round {rnum}] FROZEN REUSABLE PURE-RUST DORA SKILL -> {}",
                            pkg.display()
                        ),
                        Err(e) => {
                            eprintln!("[round {rnum}] Freeze failed: {e}");
                            std::process::exit(1);
                        }
                    }
                    if cli.record_video {
                        let out_fps = actual_fps * cli.speed;
                        let mp4 = factory_dir.join("videos").join(format!("{sid}_2x.mp4"));
                        let _ = encode_mp4(&cli.ffmpeg_bin, &run_dir.join("camera"), &mp4, out_fps);
                    }
                    return;
                }
                let tail: String = log_text
                    .lines()
                    .rev()
                    .take(25)
                    .collect::<Vec<_>>()
                    .into_iter()
                    .rev()
                    .collect::<Vec<_>>()
                    .join("\n");
                prev_code = Some(code);
                prev_fb = Some(format!(
                    "Judge verdict:\n{}\n\nSkill log tail:\n{}",
                    serde_json::to_string_pretty(&verdict["checks"]).unwrap_or_default(),
                    tail
                ));
            }
            Err(e) => {
                eprintln!("[round {rnum}] Execution error: {e}");
                prev_code = Some(code);
                prev_fb = Some(e);
            }
        }
    }

    eprintln!("[dora_skill_factory] Scenario {sid} did not pass within requested rounds.");
    std::process::exit(1);
}
