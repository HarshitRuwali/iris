//! Speech to text for the phone: one warm `iris-listen --transcribe <model>` child. It prints
//! `READY ...` once loaded; then a line with the byte count and that many bytes of samples go in,
//! and one line `TEXT <words>` comes out. One recording at a time. A child that dies, hangs or
//! answers anything else is killed and costs its request; the next one starts a new child.

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError};
use std::sync::Mutex;
use std::time::Duration;

use iris_core::text::trim;

use super::unit::{wanted, Setup};
use crate::clock::{lock, log};
use crate::config::Phone;
use crate::fault::io_kind;

/// How long the child may take to load, to take a recording and to answer one.
const READY: Duration = Duration::from_secs(120);
const TAKE: Duration = Duration::from_secs(30);
const REPLY: Duration = Duration::from_secs(60);

/// A child that runs.
struct Running {
    child: Child,
    /// Away while a recording is written.
    stdin: Option<ChildStdin>,
    lines: Receiver<String>,
    setup: Setup,
}

impl Running {
    /// Start a child with `setup` and wait until it is ready.
    fn start(bin: &str, setup: Setup) -> Result<Running, &'static str> {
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
            setup,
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

/// The recogniser.
pub struct Ear {
    phone: Phone,
    running: Mutex<Option<Running>>,
}

impl Ear {
    pub fn new(phone: Phone) -> Ear {
        Ear {
            phone,
            running: Mutex::new(None),
        }
    }

    /// Whether a model is known, so that recordings can be heard.
    pub fn is_configured(&self) -> bool {
        wanted(&self.phone).is_some()
    }

    /// Load the model now, so that the first recording does not wait for it.
    pub fn warm(&self) -> Result<(), &'static str> {
        self.with_child(|_| Ok(()))
    }

    /// The words in `pcm`, `""` for none, or what went wrong with the child.
    pub fn hear(&self, pcm: &[u8]) -> Result<String, &'static str> {
        self.with_child(|child| child.hear(pcm))
    }

    /// Use the child, started first when there is none, when it died, or when the listener's
    /// settings are others now. A child that fails is ended.
    fn with_child<R>(
        &self,
        ask: impl FnOnce(&mut Running) -> Result<R, &'static str>,
    ) -> Result<R, &'static str> {
        let mut slot = lock(&self.running);
        // a unit that is being replaced right now says nothing: go on with what runs
        let setup = wanted(&self.phone).or_else(|| slot.as_ref().map(|c| c.setup.clone()));
        let setup = setup.ok_or("no recogniser configured")?;
        if slot.take_if(|c| c.setup != setup).is_some() {
            log("phone: the listener's recogniser settings changed");
        }
        let mut child = match slot.take_if(|c| c.is_running()) {
            Some(child) => child,
            None => Running::start(&self.phone.listen_bin, setup)?,
        };
        let answer = ask(&mut child)?;
        *slot = Some(child);
        Ok(answer)
    }
}
