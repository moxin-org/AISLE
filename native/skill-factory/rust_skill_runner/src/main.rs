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
    let _ = skill.stop();
    if let Err(e) = res {
        eprintln!("[skill] ERROR: {e}");
        std::process::exit(1);
    }
}
