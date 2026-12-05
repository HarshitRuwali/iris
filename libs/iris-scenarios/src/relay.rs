//! The relay launcher: a relay as a child process, started from a command template.
//!
//! The command is what is run to start a relay, for now the Python relay
//! (`python3 -I -B <relay.py>`) and later the Rust one. It is started with the sandbox's
//! environment and nothing else, in its own process group, with stdin closed and its output
//! captured: stdout lines are the journal (lane `journal`, normalised) and stderr lines go to
//! the lane `stderr`, which a healthy relay leaves empty.
//!
//! **Ready** means the relay has printed its start line, `relay up, ` (the line that ends
//! `main()` before it serves the spool). **Stopped cleanly** means: SIGTERM to the process group,
//! the relay exits within [`STOP_WAIT`] with a success status or by that signal. A relay that
//! was already gone, that exits some other way, or that is still running after [`STOP_WAIT`]
//! (killed then) fails the scenario, as does one whose stderr holds a Python traceback.

use std::io::{BufRead, BufReader, Read};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::json;

use crate::error::{with_context, Error, Result};
use crate::normalise::Normaliser;
use crate::recorder::{count_matching, Recorder};

/// The journal line that says the relay is serving the spool.
pub const READY_LINE: &str = "relay up, ";
/// How long a relay may take to print its start line.
pub const READY_WAIT: Duration = Duration::from_secs(30);
/// How long a relay may take to exit after SIGTERM.
pub const STOP_WAIT: Duration = Duration::from_secs(5);

/// The command that starts a relay: a program and its arguments.
#[derive(Clone, Debug)]
pub struct RelayCmd {
    /// The program, as an absolute path.
    pub program: PathBuf,
    /// Its arguments.
    pub args: Vec<String>,
}

impl RelayCmd {
    /// Parse a command line: words separated by spaces, with `'...'` and `"..."` to hold a
    /// space. The program is looked up on the harness's own PATH (not the sandbox's).
    pub fn parse(line: &str) -> Result<RelayCmd> {
        let words = split_words(line)?;
        let (program, args) = words
            .split_first()
            .ok_or_else(|| Error::new("the relay command is empty"))?;
        Ok(RelayCmd {
            program: resolve(program)?,
            args: args.to_vec(),
        })
    }
}

/// Split `line` into words; quotes group, nothing else is special.
pub fn split_words(line: &str) -> Result<Vec<String>> {
    let mut words = Vec::new();
    let mut current = String::new();
    let mut quote: Option<char> = None;
    let mut started = false;
    for c in line.chars() {
        match (quote, c) {
            (Some(q), c) if c == q => quote = None,
            (Some(_), c) => current.push(c),
            (None, '\'' | '"') => {
                quote = Some(c);
                started = true;
            }
            (None, c) if c.is_whitespace() => {
                if started || !current.is_empty() {
                    words.push(std::mem::take(&mut current));
                    started = false;
                }
            }
            (None, c) => current.push(c),
        }
    }
    if quote.is_some() {
        return Err(Error::new(format!(
            "unbalanced quote in the relay command: {line}"
        )));
    }
    if started || !current.is_empty() {
        words.push(current);
    }
    Ok(words)
}

/// The absolute path of `program`: itself when it has a slash, else the first match on PATH.
pub fn resolve(program: &str) -> Result<PathBuf> {
    if program.contains('/') {
        return Ok(PathBuf::from(program));
    }
    let path = std::env::var_os("PATH").unwrap_or_default();
    std::env::split_paths(&path)
        .map(|dir| dir.join(program))
        .find(|candidate| candidate.is_file())
        .ok_or_else(|| Error::new(format!("`{program}` is not on PATH")))
}

/// A relay process.
pub struct Relay {
    child: Child,
    exit: Option<ExitStatus>,
    readers: Vec<JoinHandle<()>>,
    recorder: Arc<Recorder>,
    stopped: bool,
    stop_wait: Duration,
    pgid: u32,
}

impl Relay {
    /// Start a relay with `cmd` and the sandbox environment `env`, in directory `cwd`, and wait
    /// until it is ready.
    pub fn start(
        cmd: &RelayCmd,
        env: &[(String, String)],
        cwd: &Path,
        recorder: &Arc<Recorder>,
        norm: &Normaliser,
    ) -> Result<Relay> {
        let mut command = Command::new(&cmd.program);
        command
            .args(&cmd.args)
            .env_clear()
            .envs(env.iter().map(|(k, v)| (k, v)))
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        let mut child = with_context(
            command.spawn(),
            format!("starting {}", cmd.program.display()),
        )?;
        let pgid = child.id();
        let readers = vec![
            line_reader(child.stdout.take(), "journal", recorder, norm),
            line_reader(child.stderr.take(), "stderr", recorder, norm),
        ];
        let mut relay = Relay {
            child,
            exit: None,
            readers,
            recorder: Arc::clone(recorder),
            stopped: false,
            stop_wait: STOP_WAIT,
            pgid,
        };
        relay.wait_ready()?;
        Ok(relay)
    }

    /// How long `stop` waits for the relay to exit after SIGTERM: [`STOP_WAIT`] unless this says
    /// otherwise. A test of the stop itself shortens it; a scenario never does.
    pub fn set_stop_wait(&mut self, wait: Duration) {
        self.stop_wait = wait;
    }

    /// The relay's process id.
    pub fn pid(&self) -> u32 {
        self.child.id()
    }

    fn poll_exit(&mut self) -> Option<ExitStatus> {
        if self.exit.is_none() {
            self.exit = self.child.try_wait().ok().flatten();
        }
        self.exit
    }

    fn wait_ready(&mut self) -> Result<()> {
        let deadline = Instant::now() + READY_WAIT;
        loop {
            let ready = self.recorder.wait_for(Duration::from_millis(50), |e| {
                count_matching(e, "journal", READY_LINE) > 0
            });
            if ready {
                return Ok(());
            }
            if let Some(status) = self.poll_exit() {
                return Err(Error::new(format!(
                    "the relay exited before it was ready ({})",
                    describe(status)
                )));
            }
            if Instant::now() >= deadline {
                return Err(Error::new(format!(
                    "the relay printed no `{READY_LINE}` line within {} s",
                    READY_WAIT.as_secs()
                )));
            }
        }
    }

    /// True while the relay process is running.
    pub fn alive(&mut self) -> bool {
        self.poll_exit().is_none()
    }

    /// Stop the relay with SIGTERM and check how it ended. An error says what was wrong; the
    /// relay is gone either way.
    pub fn stop(&mut self) -> Result<()> {
        if self.stopped {
            return Ok(());
        }
        self.stopped = true;
        let outcome = self.end();
        kill_group(self.pgid, "-KILL");
        for reader in self.readers.drain(..) {
            let _ = reader.join();
        }
        outcome
    }

    fn end(&mut self) -> Result<()> {
        if let Some(status) = self.poll_exit() {
            return Err(Error::new(format!(
                "the relay was gone before the scenario ended ({})",
                describe(status)
            )));
        }
        kill_group(self.pgid, "-TERM");
        let deadline = Instant::now() + self.stop_wait;
        loop {
            if let Some(status) = self.poll_exit() {
                return clean_exit(status);
            }
            if Instant::now() >= deadline {
                let _ = self.child.kill();
                let _ = self.child.wait();
                return Err(Error::new(format!(
                    "the relay did not exit within {} s of SIGTERM (a thread or handler is hanging); killed",
                    self.stop_wait.as_secs_f64()
                )));
            }
            thread::sleep(Duration::from_millis(10));
        }
    }
}

impl Drop for Relay {
    fn drop(&mut self) {
        if !self.stopped {
            kill_group(self.pgid, "-KILL");
            let _ = self.child.wait();
            for reader in self.readers.drain(..) {
                let _ = reader.join();
            }
        }
    }
}

/// The journal entries in one line of output: more than one when another thread's line was
/// written into the middle of this one.
fn split_entries(line: &str) -> Vec<&str> {
    let mut entries = Vec::new();
    let mut rest = line;
    while let Some(at) = crate::normalise::embedded_stamp(rest) {
        entries.push(&rest[..at]);
        rest = &rest[at..];
    }
    entries.push(rest);
    entries
}

/// A clean end is exit 0 or death by SIGTERM (what the Python relay does with no handler).
fn clean_exit(status: ExitStatus) -> Result<()> {
    if status.success() || status.signal() == Some(15) || status.code() == Some(143) {
        Ok(())
    } else {
        Err(Error::new(format!(
            "the relay ended with {} after SIGTERM",
            describe(status)
        )))
    }
}

fn describe(status: ExitStatus) -> String {
    match (status.code(), status.signal()) {
        (Some(code), _) => format!("exit code {code}"),
        (None, Some(signal)) => format!("signal {signal}"),
        _ => "an unknown status".to_string(),
    }
}

/// Send `signal` (`-TERM`, `-KILL`) to every process of the group `pgid`.
fn kill_group(pgid: u32, signal: &str) {
    let _ = Command::new("kill")
        .args([signal, "--", &format!("-{pgid}")])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}

/// Read `stream` line by line into `lane` until it closes.
fn line_reader(
    stream: Option<impl Read + Send + 'static>,
    lane: &'static str,
    recorder: &Arc<Recorder>,
    norm: &Normaliser,
) -> JoinHandle<()> {
    let recorder = Arc::clone(recorder);
    let norm = norm.clone();
    thread::spawn(move || {
        let Some(stream) = stream else {
            return;
        };
        for line in BufReader::new(stream)
            .lines()
            .map_while(std::result::Result::ok)
        {
            if lane == "journal" {
                for entry in split_entries(&line) {
                    if let Some(text) = norm.journal(entry) {
                        recorder.push(lane, json!(text));
                    }
                }
            } else {
                recorder.push(lane, json!(norm.text(&line)));
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_command_line_splits_on_spaces_and_keeps_quoted_words() {
        assert_eq!(
            split_words("python3 -I -u '/a b/relay.py'").unwrap(),
            vec!["python3", "-I", "-u", "/a b/relay.py"]
        );
        assert_eq!(split_words("a \"\" b").unwrap(), vec!["a", "", "b"]);
        assert!(split_words("a 'b").is_err());
        assert!(RelayCmd::parse("  ").is_err());
    }

    /// A relay that is a shell script. It is run by `sh`, not executed itself: a file that has
    /// just been written can still be open for writing in a process another test forked, and
    /// executing it then fails with "Text file busy".
    fn script_cmd(dir: &Scratch, body: &str) -> RelayCmd {
        let path = dir.join("relay.sh");
        std::fs::write(&path, format!("{body}\n")).unwrap();
        RelayCmd {
            program: PathBuf::from("/bin/sh"),
            args: vec![path.to_string_lossy().into_owned()],
        }
    }

    #[test]
    fn a_relay_that_prints_its_start_line_is_ready_and_stops_cleanly() {
        let dir = Scratch::new("relay-test").unwrap();
        let rec = Recorder::new();
        let norm = Normaliser::new(dir.path());
        let cmd = script_cmd(&dir, "echo '12:00:00 relay up, spool x'; exec sleep 30");
        let mut relay = Relay::start(&cmd, &[], dir.path(), &rec, &norm).unwrap();
        assert!(relay.alive());
        relay.stop().unwrap();
        assert!(rec.events()[0].line().contains("relay up, spool x"));
    }

    #[test]
    fn a_relay_that_dies_early_or_never_starts_is_an_error() {
        let dir = Scratch::new("relay-test2").unwrap();
        let norm = Normaliser::new(dir.path());
        let gone = script_cmd(&dir, "echo oops >&2; exit 3");
        let err = Relay::start(&gone, &[], dir.path(), &Recorder::new(), &norm).err();
        assert!(err.unwrap().message().contains("exit code 3"));
    }

    #[test]
    fn a_relay_that_crashes_mid_scenario_fails_the_stop() {
        let dir = Scratch::new("relay-test3").unwrap();
        let rec = Recorder::new();
        let norm = Normaliser::new(dir.path());
        let cmd = script_cmd(&dir, "echo '12:00:00 relay up, x'; sleep 0.2; exit 1");
        let mut relay = Relay::start(&cmd, &[], dir.path(), &rec, &norm).unwrap();
        thread::sleep(Duration::from_millis(600));
        assert!(relay.stop().unwrap_err().message().contains("was gone"));
    }

    #[test]
    fn a_relay_that_ignores_sigterm_is_killed_and_reported() {
        let dir = Scratch::new("relay-test4").unwrap();
        let rec = Recorder::new();
        let norm = Normaliser::new(dir.path());
        let cmd = script_cmd(
            &dir,
            "trap '' TERM; echo '12:00:00 relay up, x'; while true; do sleep 0.1; done",
        );
        let mut relay = Relay::start(&cmd, &[], dir.path(), &rec, &norm).unwrap();
        relay.set_stop_wait(Duration::from_millis(300));
        let started = Instant::now();
        let err = relay.stop().unwrap_err();
        assert!(err.message().contains("did not exit within 0.3 s"), "{err}");
        assert!(started.elapsed() >= Duration::from_millis(300));
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "stop waited the default, not 0.3 s"
        );
    }
}
