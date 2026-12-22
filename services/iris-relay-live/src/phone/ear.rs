//! Speech to text for the phone: one warm `iris-listen --transcribe <model>` child. It prints
//! `READY ...` once loaded; then a line with the byte count and that many bytes of samples go in,
//! and one line `TEXT <words>` comes out. One recording at a time. A child that dies, hangs or
//! answers anything else is killed and costs its request; the next one starts a new child.

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use iris_core::text::trim;

use super::unit::{wanted, Setup};
use crate::clock::{lock, log, spawn};
use crate::config::Phone;
use crate::fault::io_kind;

/// How long the child may take to load, to take a recording and to answer one.
const READY: Duration = Duration::from_secs(120);
const TAKE: Duration = Duration::from_secs(30);
const REPLY: Duration = Duration::from_secs(60);
/// Settings that did not load are tried again after so long.
const RETRY: Duration = Duration::from_secs(60);

/// A child that runs.
struct Running {
    child: Child,
    /// Away while a recording is written.
    stdin: Option<ChildStdin>,
    lines: Receiver<String>,
}

impl Running {
    /// Start a child with `setup` and wait until it is ready.
    fn start(bin: &str, setup: &Setup) -> Result<Running, &'static str> {
        // below the desk listener and the synthesiser, so the desk gets the CPU first
        let mut child = Command::new("nice")
            .args(["-n", "10", bin, "--transcribe", &setup.model])
            .envs(&setup.env)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|e| io_kind(&e))?;
        let (tx, lines) = channel();
        let output = child.stdout.take();
        std::thread::spawn(move || {
            for line in output
                .into_iter()
                .flat_map(|o| BufReader::new(o).split(b'\n'))
            {
                let Ok(line) = line else { return };
                let line = String::from_utf8_lossy(&line).trim_end().to_string();
                if tx.send(line).is_err() {
                    return;
                }
            }
        });
        let stdin = child.stdin.take();
        let running = Running {
            child,
            stdin,
            lines,
        };
        if !running.line(READY)?.starts_with("READY") {
            return Err("no READY line"); // dropping it ends the child
        }
        log("phone: transcriber ready");
        Ok(running)
    }

    fn line(&self, wait: Duration) -> Result<String, &'static str> {
        self.lines.recv_timeout(wait).map_err(|e| match e {
            RecvTimeoutError::Timeout => "timed out",
            RecvTimeoutError::Disconnected => "child exited",
        })
    }

    /// Hand the samples over in a thread: a child that stopped reading would hold this one.
    fn give(&mut self, pcm: &[u8]) -> Result<(), &'static str> {
        let mut stdin = self.stdin.take().ok_or("child exited")?;
        let data = [format!("{}\n", pcm.len()).as_bytes(), pcm].concat();
        let (tx, given) = channel();
        std::thread::spawn(move || {
            let written = stdin.write_all(&data).and_then(|()| stdin.flush());
            let _ = tx.send(written.map(|()| stdin));
        });
        let written = given.recv_timeout(TAKE).map_err(|_| "write timed out")?;
        self.stdin = Some(written.map_err(|e| io_kind(&e))?);
        Ok(())
    }

    fn hear(&mut self, pcm: &[u8]) -> Result<String, &'static str> {
        self.give(pcm)?;
        let line = self.line(REPLY)?;
        match line.strip_prefix("TEXT") {
            Some("") => Ok(String::new()),
            Some(words) if words.starts_with(' ') => Ok(trim(words).to_string()),
            _ => Err("bad reply"),
        }
    }

    fn is_running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// The recogniser that hears, and what is known of others.
#[derive(Default)]
struct Hearing {
    running: Option<Running>,
    /// The settings `running` has or had, once a child was ready with them.
    proven: Option<Setup>,
    /// A child with other settings is loading.
    loading: bool,
    /// The last settings that did not load, and when they were tried.
    failed: Option<(Setup, Instant)>,
}

/// The recogniser.
pub struct Ear {
    phone: Phone,
    hearing: Mutex<Hearing>,
}

impl Ear {
    pub fn new(phone: Phone) -> Arc<Ear> {
        Arc::new(Ear {
            phone,
            hearing: Mutex::default(),
        })
    }

    /// Whether a model is known, so that recordings can be heard.
    pub fn is_configured(&self) -> bool {
        wanted(&self.phone).is_some()
    }

    /// Load the model now, so that the first recording does not wait for it.
    pub fn warm(self: &Arc<Self>) -> Result<(), &'static str> {
        self.with_child(|_| Ok(()))
    }

    /// The words in `pcm`, `""` for none, or what went wrong with the child.
    pub fn hear(self: &Arc<Self>, pcm: &[u8]) -> Result<String, &'static str> {
        self.with_child(|child| child.hear(pcm))
    }

    /// Use the child, started first when there is none or it died. A child that fails is ended.
    fn with_child<R>(
        self: &Arc<Self>,
        ask: impl FnOnce(&mut Running) -> Result<R, &'static str>,
    ) -> Result<R, &'static str> {
        let mut hearing = lock(&self.hearing);
        let setup = self.setup(&mut hearing).ok_or("no recogniser configured")?;
        let mut child = match hearing.running.take_if(|c| c.is_running()) {
            Some(child) => child,
            None => Running::start(&self.phone.listen_bin, &setup)?,
        };
        hearing.proven = Some(setup);
        let answer = ask(&mut child)?;
        hearing.running = Some(child);
        Ok(answer)
    }

    /// The settings to hear with now: those that worked, once any did. When the listener's are
    /// others, a child with them is loaded aside, so that no recording waits for it and settings
    /// that do not work cost nothing. A unit that is being replaced right now says nothing.
    fn setup(self: &Arc<Self>, hearing: &mut Hearing) -> Option<Setup> {
        let wanted = wanted(&self.phone);
        let Some(proven) = hearing.proven.clone() else {
            return wanted;
        };
        if let Some(other) = wanted.filter(|w| *w != proven) {
            let failed = hearing.failed.as_ref();
            let tried = failed.is_some_and(|(s, at)| *s == other && at.elapsed() < RETRY);
            if !hearing.loading && !tried {
                log("phone: the listener's recogniser settings changed");
                hearing.loading = true;
                let ear = Arc::clone(self);
                spawn("phone ear", move || ear.replace(other));
            }
        }
        Some(proven)
    }

    /// Load a child with `setup` and let it take the place of the one that hears once it is
    /// ready. One that does not get there changes nothing.
    fn replace(&self, setup: Setup) {
        let loaded = Running::start(&self.phone.listen_bin, &setup);
        let mut hearing = lock(&self.hearing);
        hearing.loading = false;
        match loaded {
            Ok(child) => {
                hearing.running = Some(child); // the old one ends here
                hearing.proven = Some(setup);
            }
            Err(why) => {
                hearing.failed = Some((setup, Instant::now()));
                drop(hearing);
                log(&format!(
                    "phone: the changed recogniser did not start, the old one stays: {why}"
                ));
            }
        }
    }
}
