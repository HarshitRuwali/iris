//! Running an external command with a time limit, as Python's `subprocess.run(capture_output=True,
//! timeout=...)`: the exit code and stdout followed by stderr, or the reason it could not run.
//! The reason is worded as Python words it, because the phone check reads it: a ping that hangs
//! past its limit reads as "timed out", which is "unseen".

use crate::pytext::repr;
use std::io::{Read, Write};
use std::os::unix::process::ExitStatusExt;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

/// How a command ended.
pub struct Ran {
    /// The exit code; `None` when it could not be run or ran out of time.
    pub code: Option<i32>,
    /// Stdout then stderr, or the reason there is no code.
    pub out: String,
}

impl Ran {
    /// The code as Python prints it, `None` included.
    pub fn code_text(&self) -> String {
        self.code
            .map_or_else(|| "None".to_owned(), |c| c.to_string())
    }

    fn failed(reason: String) -> Ran {
        Ran {
            code: None,
            out: reason,
        }
    }
}

/// Collect everything a pipe holds on a thread of its own, so a full pipe never blocks the child.
fn drain<R: Read + Send + 'static>(pipe: Option<R>) -> mpsc::Receiver<Vec<u8>> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        let _ = tx.send(bytes);
    });
    rx
}

/// Python's text for a failed launch: `[Errno 2] No such file or directory: 'name'`.
fn launch_error(err: &std::io::Error, program: &str) -> String {
    let text = err.to_string();
    let reason = text.split(" (os error").next().unwrap_or(&text);
    match err.raw_os_error() {
        Some(errno) => format!("[Errno {errno}] {reason}: {}", repr(program)),
        None => text,
    }
}

/// `ETXTBSY`: the program file is still open for writing somewhere, as a script is for an
/// instant after it was written by a process that forks at the same time.
const TEXT_FILE_BUSY: i32 = 26;

/// Start the command, trying again a few times when its file is momentarily busy.
fn spawn(command: &mut Command) -> std::io::Result<std::process::Child> {
    let mut tries = 0;
    loop {
        match command.spawn() {
            Err(err) if err.raw_os_error() == Some(TEXT_FILE_BUSY) && tries < 20 => {
                tries += 1;
                thread::sleep(Duration::from_millis(25));
            }
            other => return other,
        }
    }
}

/// Run `argv` for at most `timeout_s` seconds, feeding it `stdin` when there is some. A command
/// that runs out of time is killed.
pub fn run(argv: &[&str], timeout_s: u64, stdin: Option<&str>) -> Ran {
    let mut command = Command::new(argv[0]);
    command
        .args(&argv[1..])
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = match spawn(&mut command) {
        Ok(child) => child,
        Err(err) => return Ran::failed(launch_error(&err, argv[0])),
    };
    if let Some((mut pipe, text)) = child.stdin.take().zip(stdin) {
        let bytes = text.as_bytes().to_vec();
        thread::spawn(move || {
            let _ = pipe.write_all(&bytes);
        });
    }
    let (stdout, stderr) = (drain(child.stdout.take()), drain(child.stderr.take()));
    let deadline = Instant::now() + Duration::from_secs(timeout_s);
    let mut status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(10)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };
    // The pipes can outlive the command: a child it left behind keeps them open. The limit
    // covers them too, as `subprocess.run(timeout=...)` does, so the command then counts as out
    // of time. The feeder is not waited for: a left-behind child may never read its stdin.
    let mut out = String::new();
    for pipe in [stdout, stderr] {
        let left = deadline.saturating_duration_since(Instant::now());
        match pipe.recv_timeout(left) {
            Ok(bytes) => out.push_str(&String::from_utf8_lossy(&bytes)),
            Err(_) => status = None,
        }
    }
    match status {
        Some(status) => Ran {
            // A command a signal ended has no exit code; Python's `returncode` is minus the signal.
            code: Some(
                status
                    .code()
                    .unwrap_or_else(|| -status.signal().unwrap_or(1)),
            ),
            out,
        },
        None => {
            let shown: Vec<String> = argv.iter().map(|a| repr(a)).collect();
            Ran::failed(format!(
                "Command '[{}]' timed out after {timeout_s} seconds",
                shown.join(", ")
            ))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::run;

    #[test]
    fn stdout_then_stderr_and_the_exit_code() {
        let ran = run(&["sh", "-c", "echo out; echo err >&2; exit 3"], 5, None);
        assert_eq!((ran.code, ran.out.as_str()), (Some(3), "out\nerr\n"));
    }

    #[test]
    fn a_command_a_signal_ended_has_minus_the_signal_for_its_code() {
        let ran = run(&["sh", "-c", "kill -TERM $$"], 5, None);
        assert_eq!(ran.code, Some(-15));
        assert_eq!(ran.code_text(), "-15");
        let ran = run(&["sh", "-c", "kill -KILL $$"], 5, None);
        assert_eq!(ran.code, Some(-9));
    }

    #[test]
    fn the_text_goes_on_stdin() {
        let ran = run(&["cat"], 5, Some("--help me"));
        assert_eq!((ran.code, ran.out.as_str()), (Some(0), "--help me"));
    }

    #[test]
    fn a_missing_command_is_python_worded() {
        let ran = run(&["/no/such/command"], 5, None);
        assert_eq!(ran.code, None);
        assert_eq!(
            ran.out,
            "[Errno 2] No such file or directory: '/no/such/command'"
        );
    }

    #[test]
    fn a_background_child_holding_the_pipes_ends_at_the_limit() {
        let started = std::time::Instant::now();
        let ran = run(&["sh", "-c", "sleep 8 & echo started"], 1, None);
        assert_eq!(ran.code, None);
        assert_eq!(
            ran.out,
            "Command '['sh', '-c', 'sleep 8 & echo started']' timed out after 1 seconds"
        );
        assert!(started.elapsed().as_secs() < 4, "{:?}", started.elapsed());
    }

    #[test]
    fn a_command_out_of_time_is_killed_and_says_timed_out() {
        let started = std::time::Instant::now();
        let ran = run(&["sleep", "30"], 1, None);
        assert_eq!(ran.code, None);
        assert_eq!(
            ran.out,
            "Command '['sleep', '30']' timed out after 1 seconds"
        );
        assert!(started.elapsed().as_secs() < 10);
    }
}
