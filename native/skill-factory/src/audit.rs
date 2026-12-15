//! Anti-cheat static audit for outer-loop authored pure-Rust `skill_node.rs`.

const FORBIDDEN_SUBSTRINGS: &[&str] = &[
    "/debug/",
    "debug_eval",
    "debug_judge",
    "std::net",
    "TcpStream",
    "UdpSocket",
    "std::process",
    "Command::new",
    "std::fs",
    "include_str!",
    "include_bytes!",
    "127.0.0.1",
    "localhost",
    "scenarios/",
    "judge_predicates",
    "unsafe ",
    "unsafe{",
];

/// Audits outer-loop generated `skill_node.rs` before Relax JIT / `rustc` compilation.
pub fn audit_rust_skill_source(code: &str) -> Vec<String> {
    let mut issues = Vec::new();
    if code.trim().is_empty() {
        issues.push("Generated skill_node.rs is empty".to_owned());
        return issues;
    }
    if !code.contains("pub fn run(") {
        issues.push(
            "skill_node.rs must export `pub fn run(skill: &NanoSkill) -> Result<(), String>`"
                .to_owned(),
        );
    }
    if !code.contains("NanoSkill") {
        issues.push("skill_node.rs must use `NanoSkill` over Dora 0.4.1 IPC".to_owned());
    }
    for &pat in FORBIDDEN_SUBSTRINGS {
        if code.contains(pat) {
            issues.push(format!(
                "Forbidden token `{pat}` in skill_node.rs: skills may ONLY use `NanoSkill` Dora IPC"
            ));
        }
    }
    issues
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_clean_rust_skill() {
        let ok = r#"
            use crate::sdk::NanoSkill;
            pub fn run(skill: &NanoSkill) -> Result<(), String> {
                skill.nav_posture()?;
                Ok(())
            }
        "#;
        assert!(audit_rust_skill_source(ok).is_empty());
    }

    #[test]
    fn rejects_cheating_or_network_or_unsafe() {
        let bad = r#"
            use std::net::TcpStream;
            use crate::sdk::NanoSkill;
            pub fn run(skill: &NanoSkill) -> Result<(), String> {
                let _ = TcpStream::connect("127.0.0.1:8766");
                let _ = "/debug/eval";
                Ok(())
            }
        "#;
        let issues = audit_rust_skill_source(bad);
        assert!(
            issues.len() >= 3,
            "expected multiple issues, got {issues:?}"
        );
    }
}
