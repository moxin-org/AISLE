//! Static audit of agent-authored `skill_node.rs` sources.
//!
//! The audit is an allowlist over Rust tokens: a skill may use `crate::sdk` and a few pure
//! `std` modules, and nothing that reaches the network, files, processes, the environment,
//! `unsafe` code or other source files. It is a check on the source, not an OS sandbox.

/// `std`/`core`/`alloc` modules with no I/O, clock, environment or raw-memory access.
const ALLOWED_STD: &[&str] = &[
    "array",
    "borrow",
    "cell",
    "char",
    "cmp",
    "collections",
    "convert",
    "default",
    "f32",
    "f64",
    "fmt",
    "iter",
    "num",
    "ops",
    "option",
    "rc",
    "result",
    "slice",
    "str",
    "string",
    "vec",
];

const ALLOWED_ATTRIBUTES: &[&str] = &["allow", "derive", "expect", "inline", "must_use"];

const FORBIDDEN_IDENTIFIERS: &[&str] = &[
    "asm",
    "env",
    "extern",
    "global_asm",
    "include",
    "include_bytes",
    "include_str",
    "macro_rules",
    "mod",
    "naked_asm",
    "option_env",
    "super",
    "unsafe",
];

/// Evaluator-only names, rejected anywhere in the file, including strings and comments.
const FORBIDDEN_TEXT: &[&str] = &[
    "/debug/",
    "debug_eval",
    "debug_judge",
    "127.0.0.1",
    "localhost",
    "scenarios/",
    "judge_predicates",
];

const ENTRYPOINT: &[&str] = &["pub", "fn", "run", "("];

/// Splits Rust source into identifiers and single punctuation characters. Comments,
/// literals and lifetimes are dropped, so they can neither hide nor imitate code.
fn tokens(code: &str) -> Result<Vec<String>, String> {
    let c: Vec<char> = code.chars().collect();
    let is_word = |ch: char| ch == '_' || ch.is_alphanumeric();
    let mut out = Vec::new();
    let mut i = 0;
    while i < c.len() {
        let next = c.get(i + 1).copied();
        match c[i] {
            ch if ch.is_whitespace() => i += 1,
            '/' if next == Some('/') => {
                while i < c.len() && c[i] != '\n' {
                    i += 1;
                }
            }
            '/' if next == Some('*') => i = skip_block_comment(&c, i)?,
            '"' => i = skip_string(&c, i)?,
            '\'' if next == Some('\\') => {
                i += 3;
                while i < c.len() && c[i] != '\'' {
                    i += 1;
                }
                i += 1;
            }
            '\'' if c.get(i + 2) == Some(&'\'') => i += 3,
            '\'' => {
                i += 1;
                while i < c.len() && is_word(c[i]) {
                    i += 1;
                }
            }
            ch if is_word(ch) => {
                let start = i;
                while i < c.len() && is_word(c[i]) {
                    i += 1;
                }
                let word: String = c[start..i].iter().collect();
                let raw = matches!(word.as_str(), "r" | "br" | "cr");
                if raw && matches!(c.get(i), Some('"' | '#')) {
                    let hashes = c[i..].iter().take_while(|x| **x == '#').count();
                    if c.get(i + hashes) == Some(&'"') {
                        i = skip_raw_string(&c, i + hashes + 1, hashes)?;
                    } else {
                        // `r#name`: audit the identifier without its raw prefix.
                        i += hashes;
                    }
                } else {
                    out.push(word);
                }
            }
            ch => {
                out.push(ch.to_string());
                i += 1;
            }
        }
    }
    Ok(out)
}

fn skip_block_comment(c: &[char], mut i: usize) -> Result<usize, String> {
    let mut depth = 0usize;
    while i + 1 < c.len() {
        match (c[i], c[i + 1]) {
            ('/', '*') => {
                depth += 1;
                i += 2;
            }
            ('*', '/') => {
                depth -= 1;
                i += 2;
                if depth == 0 {
                    return Ok(i);
                }
            }
            _ => i += 1,
        }
    }
    Err("unterminated block comment".to_owned())
}

fn skip_string(c: &[char], mut i: usize) -> Result<usize, String> {
    i += 1;
    while i < c.len() {
        match c[i] {
            '\\' => i += 2,
            '"' => return Ok(i + 1),
            _ => i += 1,
        }
    }
    Err("unterminated string literal".to_owned())
}

fn skip_raw_string(c: &[char], mut i: usize, hashes: usize) -> Result<usize, String> {
    while i < c.len() {
        if c[i] == '"' && c[i + 1..].iter().take_while(|x| **x == '#').count() >= hashes {
            return Ok(i + 1 + hashes);
        }
        i += 1;
    }
    Err("unterminated raw string literal".to_owned())
}

/// The identifier after `::` at `at`, if that is what follows.
fn path_segment(t: &[String], at: usize) -> Option<&str> {
    match t.get(at..at + 3) {
        Some([a, b, name]) if a == ":" && b == ":" => Some(name),
        _ => None,
    }
}

/// Audits agent-authored `skill_node.rs` before it is compiled or run. Empty means accepted.
pub fn audit_rust_skill_source(code: &str) -> Vec<String> {
    if code.trim().is_empty() {
        return vec!["Generated skill_node.rs is empty".to_owned()];
    }
    let mut issues: Vec<String> = FORBIDDEN_TEXT
        .iter()
        .filter(|text| code.contains(**text))
        .map(|text| format!("Forbidden text `{text}` in skill_node.rs"))
        .collect();
    let t = match tokens(code) {
        Ok(t) => t,
        Err(e) => {
            issues.push(format!("skill_node.rs cannot be audited: {e}"));
            return issues;
        }
    };
    if !t.windows(ENTRYPOINT.len()).any(|w| w == ENTRYPOINT) {
        issues.push(
            "skill_node.rs must export `pub fn run(skill: &NanoSkill) -> Result<(), String>`"
                .to_owned(),
        );
    }
    if !t.iter().any(|x| x == "NanoSkill") {
        issues.push("skill_node.rs must use `NanoSkill` over Dora IPC".to_owned());
    }
    for (i, word) in t.iter().enumerate() {
        match word.as_str() {
            w if FORBIDDEN_IDENTIFIERS.contains(&w) => {
                issues.push(format!("Forbidden `{w}` in skill_node.rs"));
            }
            w @ ("std" | "core" | "alloc") => {
                if !path_segment(&t, i + 1).is_some_and(|m| ALLOWED_STD.contains(&m)) {
                    issues.push(format!(
                        "`{w}` may only be used as `{w}::<module>` with one of {ALLOWED_STD:?}"
                    ));
                }
            }
            "crate" if path_segment(&t, i + 1) != Some("sdk") => {
                issues.push("`crate` may only be used as `crate::sdk`".to_owned());
            }
            "#" => {
                let open = i + 1 + usize::from(t.get(i + 1).is_some_and(|x| x == "!"));
                let allowed = t.get(open).is_some_and(|x| x == "[")
                    && t.get(open + 1)
                        .is_some_and(|x| ALLOWED_ATTRIBUTES.contains(&x.as_str()));
                if !allowed {
                    issues.push(format!("Attributes are limited to {ALLOWED_ATTRIBUTES:?}"));
                }
            }
            _ => {}
        }
    }
    issues
}

#[cfg(test)]
mod tests {
    use super::*;

    fn skill(prelude: &str, body: &str) -> String {
        format!(
            "{prelude}\nuse crate::sdk::NanoSkill;\npub fn run(skill: &NanoSkill) -> Result<(), String> {{\n{body}\nOk(())\n}}\n"
        )
    }

    #[test]
    fn accepts_pure_skills() {
        for (prelude, body) in [
            ("", "skill.nav_posture()?;"),
            (
                "use std::collections::BTreeMap;",
                "let _ = std::f64::consts::PI;",
            ),
            (
                "#[derive(Clone)]\nstruct S<'a> { n: &'a str }",
                "let _ = ('x', '\\'', '\"', b'\\n', r#\"unsafe std::fs\"#);",
            ),
            (
                "// unsafe std::fs in a comment\n/* mod /* nested */ extern */",
                "",
            ),
        ] {
            let issues = audit_rust_skill_source(&skill(prelude, body));
            assert!(issues.is_empty(), "{prelude} {body}: {issues:?}");
        }
    }

    /// Each of these compiles in a skill and passed the earlier substring denylist.
    #[test]
    fn rejects_spellings_that_evade_a_substring_denylist() {
        for (prelude, body) in [
            ("use std::{fs, net};", "let _ = fs::read(\"x\");"),
            ("use std as s;", "let _ = s::fs::read(\"x\");"),
            ("use ::std::{process as p};", "p::abort();"),
            ("", "let _ = std :: process :: id();"),
            ("", "let _ = std::/* gap */fs::read(\"x\");"),
            ("", "let _ = std::env::vars();"),
            ("", "let _ = std::r#fs::read(\"x\");"),
            ("", "unsafe\n{ }"),
            ("", "include!(\"x\");"),
            ("", "let _ = env!(\"HOME\");"),
            ("#[path = \"x.rs\"]\nmod x;", ""),
            ("extern crate std as s;", ""),
            ("#[no_mangle]\npub fn f() {}", ""),
            ("use crate::json::Json;", ""),
            ("use super::sdk;", ""),
        ] {
            let source = skill(prelude, body);
            assert!(
                !audit_rust_skill_source(&source).is_empty(),
                "accepted: {prelude} {body}"
            );
        }
    }

    #[test]
    fn a_quote_character_cannot_hide_the_code_after_it() {
        let source = skill(
            "",
            "let _ = '\"'; let _ = std::fs::read(\"x\"); let _ = '\"';",
        );
        assert!(!audit_rust_skill_source(&source).is_empty());
    }

    #[test]
    fn the_entrypoint_must_be_code() {
        let source = "// pub fn run(skill: &NanoSkill)\nuse crate::sdk::NanoSkill;\n";
        assert!(!audit_rust_skill_source(source).is_empty());
        assert!(!audit_rust_skill_source("/* open").is_empty());
        assert!(!audit_rust_skill_source("  ").is_empty());
    }
}
