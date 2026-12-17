//! Orchestrator behaviour that does not need an arena or a Dora runtime.
use aisle_skill_factory::process::run_logged;
use std::process::Command;
use std::time::{Duration, Instant};

fn factory(args: &[&str]) -> (Option<i32>, serde_json::Value) {
    let out = Command::new(env!("CARGO_BIN_EXE_dora_skill_factory"))
        .args(["--studio-root", env!("CARGO_MANIFEST_DIR")])
        .args(args)
        .output()
        .unwrap();
    let stdout = String::from_utf8(out.stdout).unwrap();
    (out.status.code(), serde_json::from_str(&stdout).unwrap())
}

/// CON-8: every failure is one JSON object on stdout and a non-zero exit code.
#[test]
fn failures_are_json_on_stdout() {
    for args in [
        &["--bogus"][..],
        &[][..],
        &["--runtime", "python"][..],
        // Port 9 (discard) is not served on loopback.
        &[
            "--arena",
            "http://127.0.0.1:9",
            "--run-frozen",
            "01_slalom_inspect",
        ][..],
    ] {
        let (code, report) = factory(args);
        assert_eq!(code, Some(1), "{args:?}");
        assert_eq!(report["ok"], false, "{args:?}");
        assert!(report["error"].is_string(), "{args:?}");
    }
}

/// CON-8: output larger than a pipe buffer neither blocks the child nor is lost.
#[test]
fn a_chatty_dataflow_does_not_block_on_its_own_log() {
    let log = std::env::temp_dir().join(format!("factory-chatty-{}.log", std::process::id()));
    let status = run_logged(
        Command::new("sh").args(["-c", "yes line | head -n 200000; echo end >&2; exit 3"]),
        &log,
        Duration::from_secs(30),
        Duration::from_secs(1),
    )
    .unwrap();
    assert_eq!(status.and_then(|s| s.code()), Some(3));
    assert!(std::fs::metadata(&log).unwrap().len() >= 1_000_000);
    std::fs::remove_file(log).unwrap();
}

/// CON-8: a timeout ends the child, first politely and then by force.
#[test]
fn a_timeout_interrupts_and_then_kills() {
    let log = std::env::temp_dir().join(format!("factory-timeout-{}.log", std::process::id()));
    for (script, interrupted) in [
        (
            "trap 'echo stopped; exit 0' INT; while :; do sleep 0.05; done",
            true,
        ),
        ("trap '' INT; while :; do sleep 0.05; done", false),
    ] {
        let start = Instant::now();
        let status = run_logged(
            Command::new("sh").args(["-c", script]),
            &log,
            Duration::from_millis(400),
            Duration::from_millis(600),
        )
        .unwrap();
        assert!(status.is_none());
        assert!(start.elapsed() < Duration::from_secs(10));
        let text = std::fs::read_to_string(&log).unwrap();
        assert_eq!(text.contains("stopped"), interrupted);
    }
    std::fs::remove_file(log).unwrap();
}
