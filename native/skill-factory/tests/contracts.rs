//! Contract tests for the pure-Rust Dora skill factory (audit boundary, scenario specs, and skills).
use aisle_skill_factory::audit::audit_rust_skill_source;
use std::fs;
use std::path::PathBuf;

fn factory_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

/// TC-9, BG-2: static audit rejects oracle shortcuts, raw networking, filesystem, process, and unsafe.
#[test]
fn static_audit_rejects_cheating_and_sandbox_escapes() {
    let cases = [
        ("fn run() { let _ = \"/debug/state\"; }", "/debug/"),
        ("use std::net::TcpStream;", "std::net"),
        ("fn run() { let _ = std::fs::read(\"x\"); }", "std::fs"),
        (
            "fn run() { std::process::Command::new(\"sh\"); }",
            "std::process",
        ),
        (
            "fn run() { unsafe { std::ptr::null::<u8>().read(); } }",
            "unsafe",
        ),
        (
            "const S: &str = include_str!(\"/etc/hosts\");",
            "include_str!",
        ),
    ];
    for (src, label) in cases {
        let violations = audit_rust_skill_source(src);
        assert!(
            !violations.is_empty(),
            "audit failed to reject forbidden construct {label}"
        );
    }
}

/// TC-9, BG-2: every bundled pure-Rust skill passes the static anti-cheat audit with zero violations.
#[test]
fn all_bundled_pure_rust_skills_pass_static_audit() {
    let skills_dir = factory_root().join("skills");
    let mut count = 0usize;
    for entry in fs::read_dir(&skills_dir).unwrap() {
        let path = entry.unwrap().path();
        if !path.is_dir() {
            continue;
        }
        let skill_rs = path.join("skill_node.rs");
        assert!(
            skill_rs.is_file(),
            "missing skill_node.rs in {}",
            path.display()
        );
        let src = fs::read_to_string(&skill_rs).unwrap();
        let violations = audit_rust_skill_source(&src);
        assert!(
            violations.is_empty(),
            "{} failed audit: {violations:?}",
            skill_rs.display()
        );
        assert!(
            src.contains("pub fn run(skill: &NanoSkill) -> Result<(), String>"),
            "{} missing NanoSkill entrypoint",
            skill_rs.display()
        );
        count += 1;
    }
    assert_eq!(count, 6, "expected 6 bundled pure-Rust Nano skills");
}

/// TC-8, CON-8: every bundled scenario and skill metadata parses cleanly and declares judge predicates.
#[test]
fn all_six_scenarios_and_manifests_are_valid_json() {
    let scenarios_dir = factory_root().join("scenarios");
    let skills_dir = factory_root().join("skills");
    let mut ids = Vec::new();
    for entry in fs::read_dir(&scenarios_dir).unwrap() {
        let path = entry.unwrap().path();
        if path.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let v: serde_json::Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        let id = v["id"].as_str().unwrap().to_owned();
        assert!(
            v["instruction"].as_str().is_some_and(|p| !p.is_empty()),
            "{id}: missing instruction"
        );
        assert!(
            v["judge_predicates"]
                .as_array()
                .is_some_and(|c| !c.is_empty()),
            "{id}: missing judge_predicates"
        );
        let meta_path = skills_dir.join(&id).join("skill.json");
        assert!(meta_path.is_file(), "missing skill.json for {id}");
        let m: serde_json::Value = serde_json::from_slice(&fs::read(&meta_path).unwrap()).unwrap();
        assert_eq!(
            m["id"].as_str().or_else(|| m["scenario_id"].as_str()),
            Some(id.as_str())
        );
        ids.push(id);
    }
    ids.sort();
    assert_eq!(ids.len(), 6);
}
