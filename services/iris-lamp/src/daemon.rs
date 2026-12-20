//! The daemon: holds one connection to the lamp and applies the commands the socket delivers.
//!
//! A command that arrives while the connection is being made waits (at most `queue_max` of
//! them, none older than `queue_age`); after `down_after` failed connects in a row a command is
//! refused at once, so a caller learns the lamp is out of reach.
//!
//! The socket protocol is one request line in, one reply line out, both JSON on a single line:
//! `{"argv": ["preset", "warm"]}` and `{"ok": true, "text": "warm"}`.

use crate::bluez::Link;
use crate::error::{log, LampError};
use crate::plan::{describe, plan, Plan};
use crate::pyfmt::{json_string, os_error_name, strerror};
use crate::state::{self, State};
use crate::tables::Timing;
use iris_pyjson::truthy;
use serde_json::Value;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

/// How a new link is made: the real one reaches BlueZ, a test's does not.
pub type LinkFactory = Arc<dyn Fn() -> Result<Box<dyn Link>, LampError> + Send + Sync>;

/// The longest request or reply line.
const LINE_MAX: u64 = 65536;

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// A flag that sleepers wake on: set by the signal handler's thread, by a test, or on shutdown.
#[derive(Default)]
pub struct Stop {
    set: Mutex<bool>,
    wake: Condvar,
}

impl Stop {
    pub fn set(&self) {
        *lock(&self.set) = true;
        self.wake.notify_all();
    }

    pub fn is_set(&self) -> bool {
        *lock(&self.set)
    }

    /// Sleep up to `d`, or until stopped.
    pub fn wait(&self, d: Duration) {
        let guard = lock(&self.set);
        drop(self.wake.wait_timeout_while(guard, d, |set| !*set));
    }
}

/// A reason a command did not run: a bad command or a lamp that does not answer, or the state
/// file that could not be written.
pub enum Failure {
    Lamp(LampError),
    Io(io::Error),
}

impl From<LampError> for Failure {
    fn from(e: LampError) -> Failure {
        Failure::Lamp(e)
    }
}

/// What the daemon remembers about the link.
struct Inner {
    link: Option<Arc<dyn Link>>,
    failures: u32,
    last_error: Option<String>,
    /// Commands held for the next connection, with the time each arrived.
    queue: Vec<(Instant, Vec<Vec<u8>>)>,
}

pub struct Daemon {
    factory: LinkFactory,
    state_file: PathBuf,
    timing: Timing,
    /// One command at a time, and the held ones sent before any later command.
    serial: Mutex<()>,
    inner: Mutex<Inner>,
    pub stop: Stop,
}

const NO_ANSWER: &str = "The lamp didn't answer";

impl Daemon {
    pub fn new(factory: LinkFactory, state_file: PathBuf, timing: Timing) -> Daemon {
        Daemon {
            factory,
            state_file,
            timing,
            serial: Mutex::new(()),
            inner: Mutex::new(Inner {
                link: None,
                failures: 0,
                last_error: None,
                queue: Vec::new(),
            }),
            stop: Stop::default(),
        }
    }

    /// Failed connects in a row.
    pub fn failures(&self) -> u32 {
        lock(&self.inner).failures
    }

    /// Set the failure count and the last error, as a run of failed connects leaves them.
    pub fn set_failures(&self, failures: u32, last_error: Option<&str>) {
        let mut inner = lock(&self.inner);
        inner.failures = failures;
        inner.last_error = last_error.map(str::to_string);
    }

    /// How many commands wait for a connection.
    pub fn queued(&self) -> usize {
        lock(&self.inner).queue.len()
    }

    /// Make the oldest held command older by `by`.
    pub fn age_oldest(&self, by: Duration) {
        if let Some(first) = lock(&self.inner).queue.first_mut() {
            first.0 -= by;
        }
    }

    fn state(&self) -> State {
        state::read(&self.state_file)
    }

    /// Run one command line; returns (ok, text). An error is a state file that could not be
    /// written.
    pub fn handle(&self, argv: &[String]) -> Result<(bool, String), io::Error> {
        let _one = lock(&self.serial);
        match self.apply(argv) {
            Ok(text) => Ok((true, text)),
            Err(Failure::Lamp(e)) => Ok((false, e.text)),
            Err(Failure::Io(e)) => Err(e),
        }
    }

    fn apply(&self, argv: &[String]) -> Result<String, Failure> {
        let result = plan(argv, &self.state())?;
        if argv[0].to_lowercase() == "status" {
            return Ok(self.status_text());
        }
        if result.packets.is_empty() {
            return Ok(result.message);
        }
        if self.failures() >= self.timing.down_after && !self.connected() {
            let why = lock(&self.inner).last_error.clone();
            return Err(LampError::lamp(why.unwrap_or_else(|| NO_ANSWER.into())).into());
        }
        let Plan {
            packets,
            state,
            message,
        } = result;
        state::write(&state, &self.state_file).map_err(Failure::Io)?;
        self.deliver(packets);
        Ok(message)
    }

    /// The state line, the link line and, when the link is down, why: the state line then says
    /// the lamp is not reachable, since it is what gets repeated.
    fn status_text(&self) -> String {
        let link = self.link_text();
        let mut lines = vec![
            describe(&self.state(), link != "down"),
            format!("lamp link: {link}"),
        ];
        if link == "down" {
            let inner = lock(&self.inner);
            let why = inner.last_error.clone().unwrap_or_else(|| NO_ANSWER.into());
            lines.push(format!(
                "not reachable: {why} ({} tries in a row)",
                inner.failures
            ));
        }
        lines.join("\n")
    }

    fn link_text(&self) -> &'static str {
        if self.connected() {
            "connected"
        } else if self.failures() >= self.timing.down_after {
            "down"
        } else {
            "connecting"
        }
    }

    fn current(&self) -> Option<Arc<dyn Link>> {
        lock(&self.inner).link.clone()
    }

    fn connected(&self) -> bool {
        self.current().is_some_and(|link| link.alive())
    }

    /// Write now when connected, else hold the packets for the next connection.
    fn deliver(&self, packets: Vec<Vec<u8>>) {
        if self.connected() && self.try_write(&packets) {
            return;
        }
        let mut inner = lock(&self.inner);
        inner.queue.push((Instant::now(), packets));
        let extra = inner.queue.len().saturating_sub(self.timing.queue_max);
        inner.queue.drain(..extra);
    }

    /// Write them all; false when the link dropped (the caller holds them).
    fn try_write(&self, packets: &[Vec<u8>]) -> bool {
        let Some(link) = self.current() else {
            return false;
        };
        for packet in packets {
            if let Err(e) = link.write(packet) {
                log(&format!("write failed, holding the command: {e}"));
                return false;
            }
        }
        true
    }

    /// Use the new connection and send what was held, before any later command.
    pub fn adopt(&self, link: Arc<dyn Link>) {
        let _one = lock(&self.serial);
        let held = {
            let mut inner = lock(&self.inner);
            inner.link = Some(link);
            std::mem::take(&mut inner.queue)
        };
        let now = Instant::now();
        let fresh: Vec<_> = held
            .into_iter()
            .filter(|(at, _)| now.duration_since(*at) <= self.timing.queue_age)
            .collect();
        for (_, packets) in fresh {
            self.try_write(&packets);
        }
    }

    /// One connection attempt; the link, or none after the backoff wait.
    fn try_connect(&self, step: usize) -> Option<Arc<dyn Link>> {
        let attempt = (self.factory)().and_then(|mut link| link.connect().map(|()| link));
        let link = match attempt {
            Ok(link) => return Some(Arc::from(link)),
            Err(e) => e,
        };
        let failures = {
            let mut inner = lock(&self.inner);
            inner.failures += 1;
            inner.last_error = Some(link.text.clone());
            inner.failures
        };
        log(&format!("connect failed ({failures} in a row): {link}"));
        let last = self.timing.backoff.len() - 1;
        self.stop.wait(self.timing.backoff[step.min(last)]);
        None
    }

    /// The connection loop: connect, serve until it drops, wait, repeat.
    pub fn keep_connected(&self) {
        let mut step = 0;
        while !self.stop.is_set() {
            let link = self.try_connect(step);
            step += 1;
            let Some(link) = link else {
                continue;
            };
            log("connected");
            self.set_failures(0, None);
            step = 0;
            self.adopt(link.clone());
            self.hold(&link);
        }
    }

    /// Stay while the link is up; then close it, forget it and wait a moment.
    fn hold(&self, link: &Arc<dyn Link>) {
        while link.alive() && !self.stop.is_set() {
            self.stop.wait(self.timing.hold_poll);
        }
        link.close();
        lock(&self.inner).link = None;
        log("connection dropped");
        self.stop.wait(self.timing.backoff[0]);
    }

    /// Stop everything and close the link on the way out.
    pub fn shutdown(&self) {
        self.stop.set();
        if let Some(link) = self.current() {
            link.close();
        }
    }

    /// The command line of a request, or the name of what was wrong with it.
    fn read_request(conn: &UnixStream) -> Result<Vec<String>, &'static str> {
        let mut raw = Vec::new();
        if let Err(e) = BufReader::new(conn)
            .take(LINE_MAX)
            .read_until(b'\n', &mut raw)
        {
            return Err(os_error_name(&e));
        }
        let text = String::from_utf8(raw).map_err(|_| "UnicodeDecodeError")?;
        let request: Value = serde_json::from_str(&text).map_err(|_| "JSONDecodeError")?;
        let argv = match &request {
            Value::Object(map) => map.get("argv").ok_or("KeyError")?,
            _ => return Err("TypeError"),
        };
        let words = argv.as_array().map(|items| {
            items
                .iter()
                .map(|v| v.as_str().map(str::to_string))
                .collect::<Option<Vec<_>>>()
        });
        words.flatten().ok_or("ValueError")
    }

    /// One request line in, one reply line out.
    fn serve_client(&self, mut conn: UnixStream) {
        let _ = conn.set_read_timeout(Some(self.timing.client));
        let _ = conn.set_write_timeout(Some(self.timing.client));
        let done = Self::read_request(&conn)
            .and_then(|argv| self.handle(&argv).map_err(|e| os_error_name(&e)));
        let (ok, text) = done.unwrap_or_else(|name| {
            log(&format!("bad request ({name})"));
            (false, "bad request".to_string())
        });
        let reply = format!("{{\"ok\": {ok}, \"text\": {}}}\n", json_string(&text));
        if let Err(e) = conn.write_all(reply.as_bytes()) {
            log(&format!("client went away ({})", os_error_name(&e)));
        }
    }

    /// The listening socket at `path`, mode 0600; an error when a daemon has it.
    ///
    /// The socket is made in a temporary directory beside `path` (mode 0700, so it is never
    /// reachable by anyone else, even before its own mode is set) and renamed to `path` once it
    /// listens, so `path` never names a socket that refuses a client (a file that exists is a
    /// daemon that accepts). The rename also replaces a stale file left by a daemon that died.
    pub fn bind(&self, path: &Path) -> Result<UnixListener, LampError> {
        let fail = |e: io::Error| {
            LampError::lamp(format!("cannot serve {}: {}", path.display(), strerror(&e)))
        };
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(fail)?;
        }
        let status = ["status".to_string()];
        if path.exists() && ask_daemon(&status, path, self.timing.probe) != Call::NoDaemon {
            return Err(LampError::lamp("another iris-lamp daemon is running"));
        }
        // The socket is made in a directory only this user can enter, so it is never reachable
        // by anyone else, even before its mode is set.
        let holder = path.with_file_name(format!(".{}.sock.d", std::process::id()));
        let _ = std::fs::remove_dir_all(&holder);
        let made = std::fs::DirBuilder::new().mode(0o700).create(&holder);
        let listener = made.map_err(fail).and_then(|()| {
            let temp = holder.join("s");
            let listener = UnixListener::bind(&temp).map_err(fail)?;
            std::fs::set_permissions(&temp, std::fs::Permissions::from_mode(0o600))
                .map_err(fail)?;
            std::fs::rename(&temp, path).map_err(fail)?;
            Ok(listener)
        });
        let _ = std::fs::remove_dir_all(&holder);
        listener
    }

    /// Serve clients on the socket until stopped.
    pub fn listen(self: &Arc<Self>, path: &Path) -> Result<(), LampError> {
        let listener = self.bind(path)?;
        self.serve(listener, path);
        Ok(())
    }

    /// Serve clients on a bound socket until stopped, then remove the socket file.
    pub fn serve(self: &Arc<Self>, listener: UnixListener, path: &Path) {
        while !self.stop.is_set() {
            self.accept(&listener);
        }
        drop(listener);
        let _ = std::fs::remove_file(path);
    }

    /// Wait up to `accept_poll` for a client and serve it on its own thread.
    fn accept(self: &Arc<Self>, listener: &UnixListener) {
        let mut ready = libc::pollfd {
            fd: listener.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let wait = i32::try_from(self.timing.accept_poll.as_millis()).unwrap_or(i32::MAX);
        // SAFETY: one valid pollfd for the listening socket this function borrows.
        if unsafe { libc::poll(&mut ready, 1, wait) } <= 0 {
            return;
        }
        if let Ok((conn, _)) = listener.accept() {
            let me = Arc::clone(self);
            std::thread::spawn(move || me.serve_client(conn));
        }
    }
}

/// Python's `str()` of the `text` a reply holds.
fn reply_text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        other => other.to_string(),
    }
}

/// The (ok, text) a reply line holds, or none when it is not a reply.
fn parse_reply(raw: Vec<u8>) -> Option<(bool, String)> {
    let reply: Value = serde_json::from_str(&String::from_utf8(raw).ok()?).ok()?;
    let object = reply.as_object()?;
    Some((truthy(object.get("ok")?), reply_text(object.get("text")?)))
}

/// What asking the daemon came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Call {
    /// Nothing listens at the socket: the command may run directly.
    NoDaemon,
    /// A daemon took the command and the answer did not come, or was not a reply. It may have
    /// run the command, so it is never sent again.
    Unanswered,
    Answered(bool, String),
}

/// Send a command line to the daemon at `path`. `wait` is how long the answer may take.
pub fn ask_daemon(argv: &[String], path: &Path, wait: Duration) -> Call {
    let Ok(mut conn) = UnixStream::connect(path) else {
        return Call::NoDaemon;
    };
    let items: Vec<String> = argv.iter().map(|a| json_string(a)).collect();
    let request = format!("{{\"argv\": [{}]}}\n", items.join(", "));
    let mut raw = Vec::new();
    let sent = conn
        .set_read_timeout(Some(wait))
        .and_then(|()| conn.set_write_timeout(Some(wait)))
        .and_then(|()| conn.write_all(request.as_bytes()))
        .and_then(|()| {
            BufReader::new(&conn)
                .take(LINE_MAX)
                .read_until(b'\n', &mut raw)
        });
    match sent.ok().and_then(|_| parse_reply(raw)) {
        Some((ok, text)) => Call::Answered(ok, text),
        None => Call::Unanswered,
    }
}

/// The (ok, text) a daemon answered with; none when none is listening or it did not answer.
pub fn client_call(argv: &[String], path: &Path, wait: Duration) -> Option<(bool, String)> {
    match ask_daemon(argv, path, wait) {
        Call::Answered(ok, text) => Some((ok, text)),
        _ => None,
    }
}
