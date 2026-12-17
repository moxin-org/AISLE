//! Bounded child processes whose output goes to a file.
use std::fs::File;
use std::io;
use std::path::Path;
use std::process::{Command, ExitStatus};
use std::time::{Duration, Instant};

/// Runs `command` with stdout and stderr appended to `log`, for at most `limit`.
///
/// A file, not a pipe: nobody drains a pipe while we wait, so a chatty dataflow would block
/// on a full one until the timeout. On timeout the child gets SIGINT, which lets `dora run`
/// stop its nodes, and is killed after `grace`. Returns `None` for a timeout.
pub fn run_logged(
    command: &mut Command,
    log: &Path,
    limit: Duration,
    grace: Duration,
) -> io::Result<Option<ExitStatus>> {
    let out = File::create(log)?;
    let mut child = command.stdout(out.try_clone()?).stderr(out).spawn()?;
    if let Some(status) = wait(&mut child, limit)? {
        return Ok(Some(status));
    }
    Command::new("kill")
        .args(["-INT", &child.id().to_string()])
        .status()?;
    if wait(&mut child, grace)?.is_none() {
        child.kill()?;
        child.wait()?;
    }
    Ok(None)
}

fn wait(child: &mut std::process::Child, limit: Duration) -> io::Result<Option<ExitStatus>> {
    let start = Instant::now();
    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(Some(status));
        }
        if start.elapsed() >= limit {
            return Ok(None);
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}
