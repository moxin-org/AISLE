//! Default placeholder skill node replaced at runtime by the active scenario's `skill_node.rs`.
use crate::sdk::NanoSkill;

pub fn run(skill: &NanoSkill) -> Result<(), String> {
    let _ = skill.sense()?;
    skill.stop()
}
