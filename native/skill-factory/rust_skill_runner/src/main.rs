#[allow(dead_code)]
mod json;
#[allow(dead_code)]
mod sdk;
mod skill_node;

fn main() {
    let skill = match sdk::NanoSkill::connect_from_env() {
        Ok(s) => s,
        Err(e) => {
            eprintln!("[skill] Bridge connect failed: {e}");
            std::process::exit(1);
        }
    };
    let res = skill_node::run(&skill);
    if let Err(e) = skill.stop() {
        eprintln!("[skill] final stop failed: {e}");
    }
    if let Err(e) = res {
        eprintln!("[skill] ERROR: {e}");
        std::process::exit(1);
    }
}
