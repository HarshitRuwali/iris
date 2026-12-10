//! The two programs the transport runs: `busctl` (ships with systemd) for every BlueZ call and
//! `bluetoothctl` (ships with BlueZ) for a scan. They sit behind [`Tools`], so a test answers
//! for them and no Bluetooth is touched.

use crate::error::{log, LampError};
use crate::pyfmt::{os_error_name, secs, strerror};
use std::io::{self, Read};
use std::os::unix::process::ExitStatusExt;
use std::process::{Child as Process, Command, Stdio};
use std::time::{Duration, Instant};

/// What a finished program printed. `code` is negative when a signal ended it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Output {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// A running program that is not waited for: a scan.
pub trait Child: Send {
    /// The program's name, for the journal.
    fn program(&self) -> &str;
    /// The exit code when it has ended, none while it runs.
    fn poll(&mut self) -> Option<i32>;
    /// Wait up to `timeout` for it to end; none when it is still running.
    fn wait(&mut self, timeout: Duration) -> Option<i32>;
    fn terminate(&mut self) -> io::Result<()>;
    fn kill(&mut self) -> io::Result<()>;
}

/// Running the programs. No shell, no stdin, output captured.
pub trait Tools: Send + Sync {
    /// Run `program` with `args` and wait at most `timeout`; an error names the program when
    /// it is missing, cannot run or does not finish.
    fn run(&self, program: &str, args: &[String], timeout: Duration) -> Result<Output, LampError>;
    /// Start `program` with `args` and leave it running.
    fn spawn(&self, program: &str, args: &[String]) -> Result<Box<dyn Child>, LampError>;
}

/// The real programs.
pub struct SystemTools;

/// The error for a program that could not start. `purpose` says what iris-lamp needs it for.
fn start_failure(program: &str, e: &io::Error, needs: &str, ships: &str) -> LampError {
    if e.kind() == io::ErrorKind::NotFound {
        LampError::lamp(format!(
            "{program} is not installed, and iris-lamp needs it to {needs} ({ships})"
        ))
    } else {
        LampError::lamp(format!("{program} could not run ({})", strerror(e)))
    }
}

fn command(program: &str, args: &[String]) -> Command {
    let mut cmd = Command::new(program);
    cmd.args(args).stdin(Stdio::null());
    cmd
}

fn code_of(status: std::process::ExitStatus) -> i32 {
    status
        .code()
        .unwrap_or_else(|| -status.signal().unwrap_or(1))
}

/// Read a pipe to its end on its own thread, so a program that fills it never blocks.
fn drain<R: Read + Send + 'static>(pipe: Option<R>) -> std::sync::mpsc::Receiver<String> {
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        let _ = tx.send(String::from_utf8_lossy(&bytes).into_owned());
    });
    rx
}

/// Wait for `child` until `timeout`, polling; the exit code, or none when it still runs.
fn wait_for(child: &mut Process, timeout: Duration) -> Option<i32> {
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(code_of(status)),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(2)),
            _ => return None,
        }
    }
}

impl Tools for SystemTools {
    fn run(&self, program: &str, args: &[String], timeout: Duration) -> Result<Output, LampError> {
        let mut child = command(program, args)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| {
                start_failure(
                    program,
                    &e,
                    "reach the lamp",
                    "busctl ships with systemd, bluetoothctl with BlueZ",
                )
            })?;
        let deadline = Instant::now() + timeout;
        let out = drain(child.stdout.take());
        let err = drain(child.stderr.take());
        let too_slow = || {
            LampError::timeout(format!(
                "{program} did not finish within {} s",
                secs(timeout)
            ))
        };
        let Some(code) = wait_for(&mut child, timeout) else {
            let _ = child.kill();
            let _ = child.wait();
            return Err(too_slow());
        };
        // The pipes can outlive the program: a child it left behind keeps them open. The limit
        // covers them too, as `subprocess.run(timeout=...)` does.
        let read = |rx: &std::sync::mpsc::Receiver<String>| {
            rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
                .map_err(|_| too_slow())
        };
        Ok(Output {
            code,
            stdout: read(&out)?,
            stderr: read(&err)?,
        })
    }

    fn spawn(&self, program: &str, args: &[String]) -> Result<Box<dyn Child>, LampError> {
        let child = command(program, args)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| start_failure(program, &e, "find the lamp", "it ships with BlueZ"))?;
        Ok(Box::new(Scan {
            program: program.to_string(),
            child,
        }))
    }
}

/// A `bluetoothctl` scan child.
struct Scan {
    program: String,
    child: Process,
}

impl Child for Scan {
    fn program(&self) -> &str {
        &self.program
    }

    fn poll(&mut self) -> Option<i32> {
        self.child.try_wait().ok().flatten().map(code_of)
    }

    fn wait(&mut self, timeout: Duration) -> Option<i32> {
        wait_for(&mut self.child, timeout)
    }

    fn terminate(&mut self) -> io::Result<()> {
        if self.child.try_wait()?.is_some() {
            return Ok(());
        }
        let pid = libc::pid_t::try_from(self.child.id()).unwrap_or(0);
        // SAFETY: sends a signal to the child this struct owns and has not yet reaped.
        match unsafe { libc::kill(pid, libc::SIGTERM) } {
            0 => Ok(()),
            _ => Err(io::Error::last_os_error()),
        }
    }

    fn kill(&mut self) -> io::Result<()> {
        self.child.kill()
    }
}

/// Stop a child process and reap it; each wait is bounded, so this always returns.
pub fn stop_child(child: &mut dyn Child, patience: Duration) {
    let name = child.program().to_string();
    for step in ["terminate", "kill"] {
        let sent = if step == "terminate" {
            child.terminate()
        } else {
            child.kill()
        };
        match sent {
            Err(e) => return log(&format!("{name} not stopped ({})", os_error_name(&e))),
            Ok(()) if child.wait(patience).is_some() => return,
            Ok(()) => log(&format!("{name} did not stop on {step}")),
        }
    }
    log(&format!("{name} is still running after kill"));
}
