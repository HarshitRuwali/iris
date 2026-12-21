//! Run a program with a deadline, as `subprocess.run(..., capture_output=True, timeout=)`.

use std::io::{self, Read, Write};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// A finished program.
pub struct Done {
    /// The exit status; the negated signal number for one a signal ended, as Python says it.
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Why there is no [`Done`].
#[derive(Debug)]
pub enum Failed {
    Start(io::Error),
    Timeout,
}

impl Failed {
    /// The Python exception this would be, for the journal line that names it.
    pub fn name(&self) -> &'static str {
        match self {
            Failed::Timeout => "TimeoutExpired",
            Failed::Start(e) => match e.kind() {
                io::ErrorKind::NotFound => "FileNotFoundError",
                io::ErrorKind::PermissionDenied => "PermissionError",
                _ => "OSError",
            },
        }
    }
}

fn drain<R: Read + Send + 'static>(from: Option<R>) -> thread::JoinHandle<String> {
    thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut from) = from {
            // A read error leaves what was read; the exit status still says how it went.
            let _ = from.read_to_end(&mut bytes);
        }
        String::from_utf8_lossy(&bytes).into_owned()
    })
}

/// Pipe the child's output, and its input when there is some to give it.
pub fn piped(command: &mut Command, input: bool) -> &mut Command {
    command
        .stdin(if input { Stdio::piped() } else { Stdio::null() })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
}

/// Run `argv` with `input` on stdin (`None`: no stdin), killed after `timeout`.
pub fn run(argv: &[&str], input: Option<&str>, timeout: Duration) -> Result<Done, Failed> {
    let Some((program, args)) = argv.split_first() else {
        return Err(Failed::Start(io::ErrorKind::NotFound.into()));
    };
    let mut command = Command::new(program);
    let mut child = piped(command.args(args), input.is_some())
        .spawn()
        .map_err(Failed::Start)?;
    let stdin = child.stdin.take();
    let text = input.unwrap_or_default().to_owned();
    // Written from a thread of its own: a program that does not read must not block the clock.
    thread::spawn(move || {
        if let Some(mut pipe) = stdin {
            let _ = pipe.write_all(text.as_bytes());
        }
    });
    let out = drain(child.stdout.take());
    let err = drain(child.stderr.take());
    let deadline = Instant::now() + timeout;
    let mut pause = Duration::from_micros(200);
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => thread::sleep(pause),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Failed::Timeout);
            }
            Err(e) => return Err(Failed::Start(e)),
        }
        pause = (pause * 2).min(Duration::from_millis(20));
    };
    use std::os::unix::process::ExitStatusExt;
    Ok(Done {
        code: status
            .code()
            .unwrap_or_else(|| -status.signal().unwrap_or(1)),
        stdout: out.join().unwrap_or_default(),
        stderr: err.join().unwrap_or_default(),
    })
}

#[cfg(test)]
mod tests {
    use super::run;
    use std::time::Duration;

    #[test]
    fn stdin_goes_in_and_the_status_and_both_streams_come_out() {
        let done = run(
            &["sh", "-c", "cat; echo no >&2; exit 3"],
            Some("yes"),
            Duration::from_secs(5),
        )
        .unwrap();
        assert_eq!(
            (done.code, done.stdout.as_str(), done.stderr.as_str()),
            (3, "yes", "no\n")
        );
    }

    #[test]
    fn a_slow_program_is_killed_and_a_missing_one_is_named() {
        let slow = run(&["sleep", "5"], None, Duration::from_millis(50));
        assert_eq!(slow.err().map(|e| e.name()), Some("TimeoutExpired"));
        let gone = run(&["/nonexistent/x"], None, Duration::from_secs(1));
        assert_eq!(gone.err().map(|e| e.name()), Some("FileNotFoundError"));
    }
}
