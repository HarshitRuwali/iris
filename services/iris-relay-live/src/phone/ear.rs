//! Speech to text for the phone: one `iris-listen --transcribe <model>` child. It prints
//! `READY ...` once loaded; then a line with the byte count and that many bytes of samples go in,
//! and one line `TEXT <words>` comes out. One recording at a time. A child that dies, hangs or
//! answers anything else is killed and costs its request; the next one starts a new child. The
//! child holds a whole speech model, so it can be ended while no recording comes (`Phone::idle`).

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
    /// When `running` was last ready or answered.
    used: Option<Instant>,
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

    /// A recording is about to come in: load the model while it does, when it was unloaded
    /// (`Phone::idle`) and no request loads it now. The request itself reports a model that does
    /// not load.
    pub fn load_ahead(self: &Arc<Self>) {
        if self.phone.idle.is_none() {
            return;
        }
        let unloaded = match self.hearing.try_lock() {
            Ok(mut hearing) => !hearing.running.as_mut().is_some_and(Running::is_running),
            Err(_) => false,
        };
        if unloaded {
            let ear = Arc::clone(self);
            spawn("phone ear", move || {
                let _ = ear.warm();
            });
        }
    }

    /// End `hearing`'s child, which has just become ready, once it was idle for long enough.
    fn watch(self: &Arc<Self>, hearing: &mut Hearing) {
        hearing.used = Some(Instant::now());
        let child = hearing.running.as_ref().map(|r| r.child.id());
        if let (Some(id), Some(idle)) = (child, self.phone.idle) {
            let ear = Arc::clone(self);
            spawn("phone ear idle", move || ear.unload_idle(id, idle));
        }
    }

    /// Wait until the child `id` had nothing to do for `idle` and end it. Another child in its
    /// place has a thread of its own.
    fn unload_idle(&self, id: u32, idle: Duration) {
        let mut left = idle;
        loop {
            std::thread::sleep(left);
            let mut hearing = lock(&self.hearing);
            if hearing.running.as_ref().is_none_or(|r| r.child.id() != id) {
                return;
            }
            left = idle.saturating_sub(hearing.used.map_or(idle, |at| at.elapsed()));
            if left.is_zero() {
                hearing.running = None;
                drop(hearing);
                return log("phone: transcriber unloaded, no recording for a while");
            }
        }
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
        let kept = hearing.running.take_if(|c| c.is_running());
        let is_new = kept.is_none();
        let mut child = match kept {
            Some(child) => child,
            None => Running::start(&self.phone.listen_bin, &setup)?,
        };
        hearing.proven = Some(setup);
        let answer = ask(&mut child)?;
        hearing.running = Some(child);
        hearing.used = Some(Instant::now());
        if is_new {
            self.watch(&mut hearing);
        }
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
    fn replace(self: &Arc<Self>, setup: Setup) {
        let loaded = Running::start(&self.phone.listen_bin, &setup);
        let mut hearing = lock(&self.hearing);
        hearing.loading = false;
        match loaded {
            Ok(child) => {
                hearing.running = Some(child); // the old one ends here
                hearing.proven = Some(setup);
                self.watch(&mut hearing);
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::PhonePort;
    use iris_core::scratch::Scratch;
    use std::path::Path;

    /// Stands in for `iris-listen`: `READY`, then the size of each recording. Every start adds a
    /// line to `starts` beside it.
    const CHILD: &str = r#"#!/bin/sh
echo x >> "$(dirname "$0")/starts"
echo READY
while read -r n; do head -c "$n" > /dev/null; echo "TEXT got $n"; done
"#;

    fn ear(dir: &Path, idle: Option<Duration>) -> Arc<Ear> {
        let bin = dir.join("listen");
        iris_core::atomic::write_mode(&bin, CHILD.as_bytes(), 0o755).expect("the child");
        Ear::new(Phone {
            port: PhonePort::Off,
            tokens: dir.join("tokens"),
            run_wait: Duration::from_secs(1),
            idle,
            listen_bin: bin.to_string_lossy().into_owned(),
            model: "model".to_string(),
            units: Vec::new(),
            given: Vec::new(),
            home: dir.to_path_buf(),
            runtime: dir.to_path_buf(),
        })
    }

    fn starts(dir: &Path) -> usize {
        std::fs::read_to_string(dir.join("starts")).map_or(0, |s| s.lines().count())
    }

    fn is_loaded(ear: &Ear) -> bool {
        lock(&ear.hearing).running.is_some()
    }

    fn wait_for(what: &str, mut met: impl FnMut() -> bool) {
        let end = Instant::now() + Duration::from_secs(10);
        while !met() {
            assert!(Instant::now() < end, "{what}");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    #[test]
    fn an_idle_child_is_ended_and_the_next_recording_starts_another() {
        let dir = Scratch::new("ear-idle").expect("scratch");
        let ear = ear(dir.path(), Some(Duration::from_millis(300)));
        assert_eq!(ear.hear(&[0; 4]).as_deref(), Ok("got 4"));
        assert!(is_loaded(&ear));
        wait_for("an idle child was kept", || !is_loaded(&ear));
        assert_eq!(starts(dir.path()), 1);
        assert_eq!(ear.hear(&[0; 6]).as_deref(), Ok("got 6"));
        assert_eq!(starts(dir.path()), 2);
        wait_for("the second child was kept", || !is_loaded(&ear));
    }

    #[test]
    fn a_child_in_use_is_kept_and_without_an_idle_time_any_is() {
        let dir = Scratch::new("ear-busy").expect("scratch");
        let busy = ear(dir.path(), Some(Duration::from_millis(500)));
        let end = Instant::now() + Duration::from_millis(1500);
        while Instant::now() < end {
            assert_eq!(busy.hear(&[0; 2]).as_deref(), Ok("got 2"));
            std::thread::sleep(Duration::from_millis(50));
        }
        assert_eq!(starts(dir.path()), 1);
        let dir = Scratch::new("ear-kept").expect("scratch");
        let kept = ear(dir.path(), None);
        kept.warm().expect("a child");
        std::thread::sleep(Duration::from_millis(300));
        assert!(is_loaded(&kept));
    }

    #[test]
    fn a_child_that_took_the_place_of_another_is_ended_when_idle() {
        let dir = Scratch::new("ear-other").expect("scratch");
        let ear = ear(dir.path(), Some(Duration::from_millis(400)));
        ear.warm().expect("a child");
        ear.replace(Setup {
            model: "other".to_string(),
            env: Default::default(),
        });
        assert_eq!(starts(dir.path()), 2);
        assert!(is_loaded(&ear));
        wait_for("the child that took over was kept", || !is_loaded(&ear));
    }

    #[test]
    fn a_recording_on_its_way_loads_an_unloaded_child_once() {
        let dir = Scratch::new("ear-ahead").expect("scratch");
        let kept = ear(dir.path(), None);
        kept.load_ahead();
        std::thread::sleep(Duration::from_millis(200));
        assert_eq!(starts(dir.path()), 0, "loaded ahead with the setting off");
        let ear = ear(dir.path(), Some(Duration::from_secs(600)));
        ear.load_ahead();
        wait_for("nothing was loaded", || is_loaded(&ear));
        ear.load_ahead();
        assert_eq!(ear.hear(&[0; 8]).as_deref(), Ok("got 8"));
        assert_eq!(starts(dir.path()), 1);
    }
}
