//! Ducking the music while Iris listens and thinks. Soloist (the Spotify Connect daemon on this
//! box, driven with `soloist ctl`) is turned down to `DUCK_LEVEL` when a wake is heard while
//! Soloist is the active Spotify Connect device (music playing on another device is left alone), and
//! back to the volume it had when the room has been calm for `DUCK_HOLD_S`.
//!
//! The decisions are small pure functions ([`parse_now`], [`should_duck`], [`volume_unchanged`],
//! [`Calm`], [`activity`], [`duck_for_session`]) and the sequence of file and volume steps is
//! [`DuckWorker`], generic over a [`Player`] so a test drives it with a fake one. Only
//! [`SoloistCli`] and the thread in [`Ducking`] touch a process. The audio loop never waits on
//! `soloist`: it sends a [`Cmd`] down a channel and the worker thread runs the commands, each
//! with a [`CMD_TIMEOUT`].
//!
//! The original volume is written to `SPOOL_DIR/.duck` (an integer percent, through a temp file
//! and a rename) before the volume is lowered. The file is the record that this listener ducked:
//! the relay deletes it when it applies a volume command of its own (so the new volume is not
//! overwritten), and a listener that finds one at start puts the volume back. The record is
//! deleted only once the volume is known to be right: a restore the player could not take is
//! tried again ([`MAX_RESTORE_TRIES`] times, with growing pauses), and a duck whose `volume`
//! call failed is checked against the real volume before its record is dropped.
//!
//! The volume is only ever set while Soloist on this box is the active device. When the account
//! plays elsewhere at restore time (or at start, or when a wake finds a kept record), nothing
//! is set, the duck and its record stay as they are, and the player is asked again every
//! [`INACTIVE_RECHECK_S`] seconds. Those looks are not failed tries: they never count toward
//! [`MAX_RESTORE_TRIES`] and never give up, so the volume still goes back whenever this box
//! plays again (at the duck level), and the record goes when the relay applies a volume command
//! of its own or the volume then differs.

use crate::{relay_intent, OpenSession, Origin, Window};
use std::io::Read;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Arc;
use std::time::{Duration, Instant};

/// `DUCK_LEVEL` default: the volume, in percent, the music is turned down to.
pub const LEVEL: u32 = 20;
/// `DUCK_HOLD_S` default: seconds of calm before the volume is restored.
pub const HOLD_S: f64 = 1.0;
/// `DUCK_MAX_S` default: a duck older than this is restored whatever is going on.
pub const MAX_S: f64 = 90.0;
/// Longest a `soloist ctl` call may run before it is killed.
pub const CMD_TIMEOUT: Duration = Duration::from_secs(2);
/// Tries at giving the volume back before the duck is let go (the record stays).
pub const MAX_RESTORE_TRIES: u32 = 6;
/// Pause after the first failed try at giving the volume back; it doubles with each failure.
const RETRY_BASE_S: f64 = 1.0;
/// Longest pause between two tries.
const RETRY_MAX_S: f64 = 16.0;
/// Pause between two looks at the player while another device is the active one.
const INACTIVE_RECHECK_S: f64 = 5.0;
/// The record of a duck in the spool directory.
pub const DUCK_FILE: &str = ".duck";
/// `SOLOIST_BIN` default, as the relay has it.
const DEFAULT_BIN: &str = "~/.local/bin/soloist";
/// Most bytes of a command's output that are read.
const MAX_OUTPUT: u64 = 64 * 1024;

/// What a duck needs to know, from the environment.
#[derive(Clone, Debug, PartialEq)]
pub struct DuckCfg {
    /// Percent the music is turned down to (0 to 100).
    pub level: u32,
    /// Seconds the room must be calm before the volume is restored.
    pub hold_s: f64,
    /// Seconds after which the volume is restored whatever is going on.
    pub max_s: f64,
    /// The `soloist` binary.
    pub bin: String,
}

impl DuckCfg {
    /// A config with the level kept to 0 to 100 and the times to 0 or more.
    pub fn new(level: u32, hold_s: f64, max_s: f64, bin: String) -> Self {
        DuckCfg {
            level: level.min(100),
            hold_s: hold_s.max(0.0),
            max_s: max_s.max(0.0),
            bin,
        }
    }
}

/// `DUCK_LEVEL` from `raw`: a whole number from 0 to 99, [`LEVEL`] when unset. 100 would never
/// be a level the music is louder than, and a fraction or a word is a typo.
pub fn level(raw: Option<&str>) -> Result<u32, String> {
    crate::checked_num(
        "DUCK_LEVEL",
        raw,
        LEVEL,
        |v| *v <= 99,
        "a whole number from 0 to 99",
    )
}

/// The path of the Soloist binary: `SOLOIST_BIN` (`env`) when set and not empty, else
/// `~/.local/bin/soloist`, with a leading `~` taken as `home`. The relay does the same.
pub fn soloist_bin(env: Option<&str>, home: Option<&str>) -> String {
    let path = env.filter(|p| !p.is_empty()).unwrap_or(DEFAULT_BIN);
    match (path.strip_prefix("~/"), home) {
        (Some(rest), Some(h)) => format!("{}/{rest}", h.trim_end_matches('/')),
        _ => path.to_string(),
    }
}

/// What `soloist ctl now --json` says that a duck needs.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NowState {
    /// The status is `playing` (not `paused`, `idle`, `loading` or `buffering`).
    pub playing: bool,
    /// The volume in percent, when the output has one.
    pub volume: Option<u32>,
    /// Soloist on this box is the active Spotify Connect device (`is_active`). When another
    /// device plays (a laptop elsewhere), `status` and `volume` are that device's, and a
    /// volume command would turn it down. A missing key counts as active (an older Soloist).
    pub active: bool,
}

/// The state in the output of `soloist ctl now --json`: the top-level `status` and `volume`
/// and `is_active` (the track and context objects are skipped, so a title cannot be mistaken
/// for a key).
/// `None` when the text is not a JSON object with a `status`.
pub fn parse_now(json: &str) -> Option<NowState> {
    let status = top_level_value(json, "status")?;
    let volume = top_level_value(json, "volume")
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite() && *v >= 0.0)
        .map(|v| v.round().min(100.0) as u32);
    let active = top_level_value(json, "is_active").is_none_or(|v| v != "false");
    Some(NowState {
        playing: status.eq_ignore_ascii_case("playing"),
        volume,
        active,
    })
}

/// The raw value of the top-level key `key` of the JSON object `json`: the text inside the
/// quotes for a string, the literal for a number or a keyword, `None` for an object, an array,
/// a missing key or text that is not an object. Nested values are skipped, strings and escapes
/// included, so a title cannot be mistaken for a key.
fn top_level_value<'a>(json: &'a str, key: &str) -> Option<&'a str> {
    let mut c = Cursor {
        b: json.as_bytes(),
        i: 0,
    };
    if !c.eat(b'{') {
        return None;
    }
    while !c.eat(b'}') {
        c.eat(b',');
        let name = c.string()?;
        if !c.eat(b':') {
            return None;
        }
        let value = c.value()?;
        if &json[name] == key {
            return value.text(json);
        }
    }
    None
}

/// A value found by the [`Cursor`], as the byte range of its text.
enum Value {
    /// A string: the range inside the quotes.
    Str(std::ops::Range<usize>),
    /// A number or a keyword (`true`, `null`).
    Raw(std::ops::Range<usize>),
    /// An object or an array, skipped.
    Nested,
}

impl Value {
    /// The text of a string (inside its quotes) or a literal in `json`; `None` for an object
    /// or an array.
    fn text(self, json: &str) -> Option<&str> {
        match self {
            Value::Str(r) => Some(&json[r]),
            Value::Raw(r) => Some(json[r].trim()),
            Value::Nested => None,
        }
    }
}

/// A position in the bytes of a JSON text.
struct Cursor<'a> {
    b: &'a [u8],
    i: usize,
}

impl Cursor<'_> {
    /// The next byte that is not white space, left in place.
    fn peek(&mut self) -> Option<u8> {
        while self.b.get(self.i).is_some_and(u8::is_ascii_whitespace) {
            self.i += 1;
        }
        self.b.get(self.i).copied()
    }

    /// Take `c` if it is next.
    fn eat(&mut self, c: u8) -> bool {
        let found = self.peek() == Some(c);
        self.i += usize::from(found);
        found
    }

    /// Take the string that is next: the range inside its quotes.
    fn string(&mut self) -> Option<std::ops::Range<usize>> {
        if self.peek()? != b'"' {
            return None;
        }
        let start = self.i + 1;
        self.i = start;
        while let Some(&c) = self.b.get(self.i) {
            self.i += if c == b'\\' { 2 } else { 1 };
            if c == b'"' {
                return Some(start..self.i - 1);
            }
        }
        None
    }

    /// Take the object or array that is next, strings inside it included.
    fn nested(&mut self) -> Option<()> {
        let mut depth = 0usize;
        while let Some(c) = self.peek() {
            if c == b'"' {
                self.string()?;
                continue;
            }
            self.i += 1;
            depth = match c {
                b'{' | b'[' => depth + 1,
                b'}' | b']' => depth.checked_sub(1)?,
                _ => depth,
            };
            if depth == 0 {
                return Some(());
            }
        }
        None
    }

    /// Take the number or keyword that is next, up to a separator.
    fn raw(&mut self) -> Option<std::ops::Range<usize>> {
        let start = self.i;
        while self.b.get(self.i).is_some_and(|c| !b",}]".contains(c)) {
            self.i += 1;
        }
        (self.i > start).then_some(start..self.i)
    }

    /// Take the value that is next.
    fn value(&mut self) -> Option<Value> {
        match self.peek()? {
            b'"' => self.string().map(Value::Str),
            b'{' | b'[' => self.nested().map(|()| Value::Nested),
            _ => self.raw().map(Value::Raw),
        }
    }
}

/// Whether to turn the music down: it is playing, louder than `level`, and this listener has
/// not ducked it already.
pub fn should_duck(now: &NowState, level: u32, ducked: bool) -> bool {
    !ducked && now.active && now.playing && now.volume.is_some_and(|v| v > level)
}

/// Whether the volume is still the one the duck set: `level`, give or take one point (the
/// player stores the volume as a 16-bit number and may read it back rounded). Anything else
/// means someone changed it, and it is left alone.
pub fn volume_unchanged(current: u32, level: u32) -> bool {
    current.abs_diff(level) <= 1
}

/// The original volume in the text of a `.duck` file: an integer percent from 0 to 100.
pub fn parse_original(text: &str) -> Option<u32> {
    text.trim().parse::<u32>().ok().filter(|v| *v <= 100)
}

/// Whether a session that is about to be spooled goes to the models and so is worth a duck:
/// a `wake` or `follow` session with text the relay's matcher would not run locally. A local
/// command is over in a moment, `armed` and `heard` sessions can be the TV.
pub fn duck_for_session(origin: Origin, text: &str) -> bool {
    matches!(origin, Origin::Wake | Origin::Follow)
        && !text.trim().is_empty()
        && relay_intent(text, origin).is_none()
}

/// What keeps the music down, polled twice a second. Only what belongs to a conversation
/// counts: a capture the music itself opened (lyrics, a TV) is not activity, or the hold would
/// rarely start while the music plays and the cap would do the restoring.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Activity {
    /// A capture is open that began inside a follow or answer window (he is speaking).
    pub capture: bool,
    /// A wake or follow session is open and not yet spooled.
    pub session: bool,
    /// A follow window or answer window is open.
    pub window: bool,
    /// `.speaking` exists: Iris is talking.
    pub speaking: bool,
    /// `.pending` exists: the relay has a request in flight.
    pub pending: bool,
}

impl Activity {
    /// Nothing is going on.
    pub fn calm(&self) -> bool {
        !(self.capture || self.session || self.window || self.speaking || self.pending)
    }
}

/// The [`Activity`] at audio time `now`. `capture_start` is when the open capture began (`None`
/// with none open), `session` the open session. A capture belongs to a conversation when it
/// began inside the window (an utterance he began as the window ran out is still his); a session
/// does when a wake phrase is in it or a follow window opened it. A capture with no wake phrase
/// outside any window is background and counts for nothing. `speaking` and `pending` say whether
/// the relay's `.speaking` and `.pending` exist.
pub fn activity(
    capture_start: Option<f64>,
    session: Option<OpenSession>,
    window: &Window,
    now: f64,
    speaking: bool,
    pending: bool,
) -> Activity {
    Activity {
        capture: capture_start.is_some_and(|start| window.covers(start)),
        session: session.is_some_and(|s| s.is_conversation()),
        window: window.covers(now),
        speaking,
        pending,
    }
}

/// When to give the volume back: the room has been [`Activity::calm`] without a break for
/// `hold_s`, or the duck has lasted `max_s`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Calm {
    ducked_at: f64,
    calm_since: Option<f64>,
}

impl Calm {
    /// A duck seen at audio time `ducked_at`.
    pub fn new(ducked_at: f64) -> Self {
        Calm {
            ducked_at,
            calm_since: None,
        }
    }

    /// One poll at audio time `now`: true when the volume is due back. Any activity restarts
    /// the hold; the `max_s` limit does not care.
    pub fn restore_due(&mut self, activity: Activity, now: f64, cfg: &DuckCfg) -> bool {
        if now - self.ducked_at >= cfg.max_s {
            return true;
        }
        if !activity.calm() {
            self.calm_since = None;
            return false;
        }
        let since = *self.calm_since.get_or_insert(now);
        now - since >= cfg.hold_s
    }
}

/// The `soloist ctl` calls a duck makes, so a test can stand in for the daemon.
pub trait Player {
    /// The playback state.
    fn now(&self) -> Result<NowState, String>;
    /// Set the volume, in percent.
    fn set_volume(&self, percent: u32) -> Result<(), String>;
}

/// The real thing: `soloist ctl` run as a process, each call limited to [`CMD_TIMEOUT`].
pub struct SoloistCli {
    bin: String,
}

impl SoloistCli {
    /// A player that runs `bin`.
    pub fn new(bin: String) -> Self {
        SoloistCli { bin }
    }

    /// Run `soloist ctl <args>`; its stdout when it exits 0, else the reason.
    fn ctl(&self, args: &[&str]) -> Result<String, String> {
        run_capture(&self.bin, &[&["ctl"], args].concat(), CMD_TIMEOUT)
    }
}

impl Player for SoloistCli {
    fn now(&self) -> Result<NowState, String> {
        let out = self.ctl(&["now", "--json"])?;
        parse_now(&out).ok_or_else(|| "unreadable `now --json` output".to_string())
    }

    fn set_volume(&self, percent: u32) -> Result<(), String> {
        self.ctl(&["volume", &percent.to_string()]).map(|_| ())
    }
}

/// Run `program args` with no stdin, its stderr thrown away and its stdout returned when it
/// exits 0. Killed after `timeout`. Errors are `could not start: <e>`, `exit <code>`,
/// `killed by a signal` and `timed out after <n>s`.
fn run_capture(program: &str, args: &[&str], timeout: Duration) -> Result<String, String> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("could not start: {e}"))?;
    let mut pipe = child.stdout.take();
    // read on a thread: a child that fills the pipe must not stall the timeout loop
    let reader = std::thread::spawn(move || {
        let mut out = String::new();
        if let Some(p) = pipe.as_mut() {
            let _ = p.take(MAX_OUTPUT).read_to_string(&mut out);
        }
        out
    });
    let start = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if start.elapsed() >= timeout => {
                let _ = child.kill();
                let _ = child.wait();
                // the reader is left to end by itself: a grandchild may still hold the pipe
                return Err(format!("timed out after {}s", timeout.as_secs_f64()));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(10)),
            Err(e) => return Err(format!("could not wait: {e}")),
        }
    };
    let out = reader.join().unwrap_or_default();
    match status.code() {
        Some(0) => Ok(out),
        Some(code) => Err(format!("exit {code}")),
        None => Err("killed by a signal".to_string()),
    }
}

/// Write `original` to `path` through a temp file and a rename, so nobody reads half a number.
fn write_duck_file(path: &std::path::Path, original: u32) -> std::io::Result<()> {
    let tmp = path.with_extension("tmp");
    std::fs::write(&tmp, format!("{original}\n"))?;
    std::fs::rename(&tmp, path)
}

/// The two things that can fail, each reported once until it works again.
#[derive(Clone, Copy)]
enum Kind {
    /// Turning the volume down.
    Duck,
    /// Giving it back.
    Restore,
}

/// Seconds to wait after the `fails`-th failed try at giving the volume back: 1, 2, 4, 8, then
/// [`RETRY_MAX_S`].
fn backoff_s(fails: u32) -> f64 {
    (RETRY_BASE_S * 2f64.powi(fails.saturating_sub(1) as i32)).min(RETRY_MAX_S)
}

/// The sequence of a duck, on the worker thread: lower the volume and record the original,
/// give it back, or clean up a record left by an earlier run. Each step returns the event text
/// (`DUCK from=60 to=20`, `UNDUCK to=60`, `UNDUCK skipped (volume changed)`, `DUCK failed
/// (<why>)`, `UNDUCK failed (<why>)` or `UNDUCK gave up (<why>)`; a failure is reported once
/// until that step works again), `None` when nothing happened or there is nothing to say.
///
/// A record is only dropped once the volume is known to be right. A restore that cannot reach
/// the player keeps the record and the duck, and is tried again after a growing pause, up to
/// [`MAX_RESTORE_TRIES`] times; then the duck is let go and the record stays (the next wake that
/// finds the music still at the duck level takes it over, and a restart puts it back). While
/// another device is the active one the restore waits without counting a try (module docs).
pub struct DuckWorker<P> {
    player: P,
    cfg: DuckCfg,
    file: PathBuf,
    ducked: bool,
    warned_duck: bool,
    warned_restore: bool,
    /// Failed tries at giving the volume back since the last success.
    fails: u32,
    /// Audio time before which no new try is made.
    retry_at: f64,
    /// The last look found another device active: the duck waits for this box to play again.
    away: bool,
}

/// What a try at giving the volume back found.
enum Put {
    /// The duck is over; the line to log, if any.
    Done(Option<String>),
    /// Another device is the active one: nothing was set.
    Away,
}

impl<P: Player> DuckWorker<P> {
    /// A worker that keeps its record in `file`.
    pub fn new(player: P, cfg: DuckCfg, file: PathBuf) -> Self {
        DuckWorker {
            player,
            cfg,
            file,
            ducked: false,
            warned_duck: false,
            warned_restore: false,
            fails: 0,
            retry_at: 0.0,
            away: false,
        }
    }

    /// Whether this worker has ducked the volume and not yet given it back.
    pub fn ducked(&self) -> bool {
        self.ducked
    }

    /// Whether a restore failed or waits for this box to be the active device, and will be
    /// tried again.
    pub fn retrying(&self) -> bool {
        self.ducked && (self.fails > 0 || self.away)
    }

    /// A failure of `kind` is reported once; its next success arms the report again.
    fn report(&mut self, kind: Kind, why: &str) -> Option<String> {
        let (warned, label) = match kind {
            Kind::Duck => (&mut self.warned_duck, "DUCK"),
            Kind::Restore => (&mut self.warned_restore, "UNDUCK"),
        };
        let first = !*warned;
        *warned = true;
        first.then(|| format!("{label} failed ({why})"))
    }

    /// Whether `now` reports the volume at the duck level.
    fn at_level(&self, now: &NowState) -> bool {
        now.volume
            .is_some_and(|v| volume_unchanged(v, self.cfg.level))
    }

    /// The original volume in the record, when it is there and readable.
    fn recorded(&self) -> Option<u32> {
        std::fs::read_to_string(&self.file)
            .ok()
            .and_then(|t| parse_original(&t))
    }

    /// Turn the music down when it is playing louder than the level.
    pub fn duck(&mut self) -> Option<String> {
        if self.ducked {
            return None;
        }
        let now = match self.player.now() {
            Ok(n) => n,
            Err(e) => return self.report(Kind::Duck, &e),
        };
        if self.adopt(&now) || !should_duck(&now, self.cfg.level, self.ducked) {
            return None;
        }
        self.lower(now.volume?)
    }

    /// Record `from` in `.duck`, then set the volume to the level (see [`Self::duck`]).
    fn lower(&mut self, from: u32) -> Option<String> {
        if let Err(e) = write_duck_file(&self.file, from) {
            return self.report(Kind::Duck, &format!("cannot write {DUCK_FILE}: {e}"));
        }
        match self.set_if_recorded(self.cfg.level) {
            Ok(false) => None,
            Ok(true) => Some(self.ducked_from(from)),
            Err(e) => self.duck_unconfirmed(from, &e),
        }
    }

    /// Set the volume to `percent` unless the record is gone: the relay deletes it when it
    /// applies a volume command of his own, and a volume set after that would overwrite his.
    /// `Ok(false)` when it was gone and nothing was set. The look is right before the call;
    /// what is left is the time from it to the player taking the volume (up to
    /// [`CMD_TIMEOUT`]) and the relay's gap between applying a command and deleting the record.
    fn set_if_recorded(&self, percent: u32) -> Result<bool, String> {
        if !self.file.exists() {
            return Ok(false);
        }
        self.player.set_volume(percent).map(|()| true)
    }

    /// The volume was set (or is known to be set): remember the duck.
    fn ducked_from(&mut self, from: u32) -> String {
        self.ducked = true;
        self.warned_duck = false;
        self.fails = 0;
        self.retry_at = 0.0;
        format!("DUCK from={from} to={}", self.cfg.level)
    }

    /// The call that lowers the volume failed. A timeout can come after the daemon applied it,
    /// so the real volume decides: at the duck level the record is kept and the duck stands;
    /// elsewhere the record goes; when that cannot be read either the record is kept too,
    /// because the restore only acts on a volume that is at the duck level.
    fn duck_unconfirmed(&mut self, from: u32, why: &str) -> Option<String> {
        match self.player.now() {
            Ok(n) if self.at_level(&n) => Some(self.ducked_from(from)),
            Ok(_) => {
                let _ = std::fs::remove_file(&self.file);
                self.report(Kind::Duck, why)
            }
            Err(_) => {
                self.ducked = true;
                self.report(Kind::Duck, why)
            }
        }
    }

    /// A record left by a restore that gave up (see [`DuckWorker`]) while the music still is at
    /// the duck level: the duck is this worker's again, so the next calm restores it.
    /// Never against another device that happens to be at that volume.
    fn adopt(&mut self, now: &NowState) -> bool {
        self.ducked = now.active && self.at_level(now) && self.recorded().is_some();
        self.ducked
    }

    /// Give the volume back at audio time `at`: the original in the record, but only when the
    /// volume is still the duck level. A record that is gone (the relay applied a volume command
    /// of its own and deleted it) just ends the duck. After a failed try nothing is done before
    /// the pause is over. While another device is the active one nothing is set and the record
    /// stays (see the module docs). The record is removed once the duck is over, never before.
    pub fn restore(&mut self, at: f64) -> Option<String> {
        if !self.ducked || at < self.retry_at {
            return None;
        }
        let Some(original) = self.recorded() else {
            return self.finish(None);
        };
        let tried = self.put_back(original);
        self.away = matches!(tried, Ok(Put::Away));
        match tried {
            Ok(Put::Done(line)) => self.finish(line),
            Ok(Put::Away) => {
                self.retry_at = at + INACTIVE_RECHECK_S;
                None
            }
            Err(why) => self.restore_failed(at, &why),
        }
    }

    /// The duck is over: forget it and delete the record.
    fn finish(&mut self, line: Option<String>) -> Option<String> {
        self.ducked = false;
        self.warned_restore = false;
        self.fails = 0;
        self.retry_at = 0.0;
        self.away = false;
        let _ = std::fs::remove_file(&self.file);
        line
    }

    /// The restore could not reach the player: try again after a pause, or after
    /// [`MAX_RESTORE_TRIES`] tries let the duck go and keep the record.
    fn restore_failed(&mut self, at: f64, why: &str) -> Option<String> {
        self.fails += 1;
        if self.fails >= MAX_RESTORE_TRIES {
            self.ducked = false;
            self.warned_restore = false;
            self.fails = 0;
            self.retry_at = 0.0;
            self.away = false;
            return Some(format!("UNDUCK gave up ({why}), {DUCK_FILE} kept"));
        }
        self.retry_at = at + backoff_s(self.fails);
        self.report(Kind::Restore, why)
    }

    /// At start: a record left by an earlier run (a crash, a restart mid-duck) is acted on like
    /// a duck of this run, so the volume is not stuck low. A garbled record is deleted.
    pub fn recover(&mut self) -> Option<String> {
        let text = std::fs::read_to_string(&self.file).ok()?;
        if parse_original(&text).is_none() {
            let _ = std::fs::remove_file(&self.file);
            return None;
        }
        self.ducked = true;
        self.restore(0.0)
    }

    /// Set the volume to `original` if this box is the active device and the volume still is
    /// the duck level. `Done(None)` when the record went while the player was asked (the relay
    /// took the volume over); `Away` when another device is active (that device's volume is not
    /// this duck's to judge or set); `Err` when the player could not be reached or did not take
    /// the volume.
    fn put_back(&mut self, original: u32) -> Result<Put, String> {
        // the volume is read right before it is written
        let now = self.player.now()?;
        if !now.active {
            return Ok(Put::Away);
        }
        if !self.at_level(&now) {
            return Ok(Put::Done(Some(
                "UNDUCK skipped (volume changed)".to_string(),
            )));
        }
        let set = self.set_if_recorded(original)?;
        Ok(Put::Done(set.then(|| format!("UNDUCK to={original}"))))
    }
}

/// What the listener does about the music, from `DUCK` and whether there is a `SPOOL_DIR`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    /// No `SPOOL_DIR`: there is nowhere to keep the record, so the music is never touched.
    Off,
    /// `DUCK` off: no new duck, but a record left by an earlier run is still put back (it
    /// would leave the music low, and the relay would take it for a live duck).
    RecoverOnly,
    /// `DUCK` on.
    On,
}

impl Mode {
    /// The mode for `DUCK` on or off (`on`) and a spool directory set or not.
    pub fn of(on: bool, has_spool: bool) -> Mode {
        match (has_spool, on) {
            (false, _) => Mode::Off,
            (true, false) => Mode::RecoverOnly,
            (true, true) => Mode::On,
        }
    }
}

/// What the audio loop asks of the worker thread, with the audio time for the event line.
enum Cmd {
    Duck(f64),
    Restore(f64),
    /// The listener is ending: give the volume back now, then say so on the channel.
    Final(f64, Sender<()>),
}

/// What the worker thread tells the audio loop.
#[derive(Clone, Default)]
struct Shared {
    /// The worker has ducked and not yet given it back.
    active: Arc<AtomicBool>,
    /// A restore failed and the worker will try again.
    retrying: Arc<AtomicBool>,
    /// Restores the worker has finished.
    served: Arc<AtomicU64>,
}

impl Shared {
    /// State the worker is in after a command.
    fn publish(&self, w: &DuckWorker<SoloistCli>) {
        self.active.store(w.ducked(), Ordering::SeqCst);
        self.retrying.store(w.retrying(), Ordering::SeqCst);
    }
}

/// The worker thread: put back a stale record, then run the commands until the channel closes,
/// logging each event line with the audio time it was asked at.
fn serve(mut worker: DuckWorker<SoloistCli>, rx: Receiver<Cmd>, shared: Shared, log: fn(&str)) {
    if let Some(line) = worker.recover() {
        log(&format!("t=0.0 {line}"));
    }
    shared.publish(&worker);
    for cmd in rx {
        let (t, line) = match &cmd {
            Cmd::Duck(t) => (*t, worker.duck()),
            Cmd::Restore(t) => (*t, worker.restore(*t)),
            // the process is ending: no pause is waited for
            Cmd::Final(t, _) => (*t, worker.restore(f64::INFINITY)),
        };
        shared.publish(&worker);
        if !matches!(cmd, Cmd::Duck(_)) {
            shared.served.fetch_add(1, Ordering::SeqCst);
        }
        if let Some(line) = line {
            log(&format!("t={t:.1} {line}"));
        }
        if let Cmd::Final(_, done) = cmd {
            let _ = done.send(());
        }
    }
}

/// The duck as the listener uses it: the worker thread, the record file and the timing of the
/// restore. Nothing here blocks except [`Ducking::finish`], once, at the end.
pub struct Ducking {
    tx: Sender<Cmd>,
    /// New ducks are made (`DUCK` on); off, only a stale record is put back.
    enabled: bool,
    shared: Shared,
    file: PathBuf,
    cfg: DuckCfg,
    calm: Option<Calm>,
    /// Restores finished when the last [`Cmd::Restore`] was sent, while it is in flight.
    restoring: Option<u64>,
}

impl Ducking {
    /// Start the worker thread. `file` is `SPOOL_DIR/.duck`; `log` prints an event line;
    /// `enabled` is `DUCK` (off, the thread only puts back what a stale record says).
    /// The thread first puts back the volume of a stale record.
    pub fn start(cfg: DuckCfg, file: PathBuf, log: fn(&str), enabled: bool) -> Self {
        let (tx, rx) = channel::<Cmd>();
        let shared = Shared::default();
        let worker = DuckWorker::new(SoloistCli::new(cfg.bin.clone()), cfg.clone(), file.clone());
        let thread_shared = shared.clone();
        std::thread::spawn(move || serve(worker, rx, thread_shared, log));
        Ducking {
            tx,
            enabled,
            shared,
            file,
            cfg,
            calm: None,
            restoring: None,
        }
    }

    /// Turn the music down (when it is playing and loud enough); the worker decides. Nothing
    /// with `DUCK` off.
    pub fn duck(&self, now: f64) {
        if self.enabled {
            let _ = self.tx.send(Cmd::Duck(now));
        }
    }

    /// The twice-a-second check at audio time `now`: ask for the restore when it is due
    /// ([`Calm`]), or at once when the record is gone (the relay set a volume of its own and
    /// deleted it, so the duck is only forgotten). A restore in flight is waited for, so a
    /// duck begun right after it is not restored by a second request. After a restore that
    /// failed the calm is kept, so the request is repeated at every check; the worker holds
    /// the pauses between tries and gives up in the end (it only waits, with no end, while
    /// another device is the active one).
    pub fn poll(&mut self, now: f64, activity: Activity) {
        let served = self.shared.served.load(Ordering::SeqCst);
        if let Some(sent_at) = self.restoring {
            if served == sent_at {
                return;
            }
            self.restoring = None;
            if !self.shared.retrying.load(Ordering::SeqCst) {
                self.calm = None;
            }
        }
        if !self.shared.active.load(Ordering::SeqCst) {
            self.calm = None;
            return;
        }
        let due = !self.file.exists()
            || self
                .calm
                .get_or_insert(Calm::new(now))
                .restore_due(activity, now, &self.cfg);
        if due {
            self.restoring = Some(served);
            let _ = self.tx.send(Cmd::Restore(now));
        }
    }

    /// The input has ended: give the music back before the process exits, waiting at most
    /// [`CMD_TIMEOUT`]. The restore is tried once whatever the pauses say; a duck still
    /// queued is made first and undone with the rest.
    pub fn finish(&self, now: f64) {
        let (done, wait) = channel();
        if self.tx.send(Cmd::Final(now, done)).is_ok() {
            let _ = wait.recv_timeout(CMD_TIMEOUT);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use std::rc::Rc;

    const NOW_PLAYING: &str = r#"{"type":"playback_state","status":"playing","item":{"uri":"spotify:track:1","entity_type":"track","decorations":{"status":"idle","volume":3}},"context":{"uri":"","entity_type":"","decorations":{}},"position":{"position_ms":8615,"timestamp_ms":1793258464760,"speed":1},"volume":60,"is_active":true,"options":{"shuffle":false}}"#;
    const NOW_IDLE: &str = r#"{"type":"playback_state","status":"idle","item":{"uri":"","entity_type":"","decorations":{}},"context":{"uri":"","entity_type":"","decorations":{}},"position":{"position_ms":8615,"timestamp_ms":1793258464760,"speed":0},"volume":60,"is_active":false,"options":{"shuffle":false,"repeat":"off","playback_speed":1,"modes":{"context_enhancement":"NONE"}},"available_actions":{"add_to_queue":{},"set_repeat":{},"shuffle":{}}}"#;

    fn cfg() -> DuckCfg {
        DuckCfg::new(20, 1.0, 90.0, "soloist".into())
    }

    #[test]
    fn the_state_is_read_from_the_top_level_keys_only() {
        // the live idle output, as `soloist ctl now --json` prints it
        assert_eq!(
            parse_now(NOW_IDLE),
            Some(NowState {
                playing: false,
                volume: Some(60),
                active: false
            })
        );
        // the nested decorations hold a status and a volume of their own: not those
        assert_eq!(
            parse_now(NOW_PLAYING),
            Some(NowState {
                playing: true,
                volume: Some(60),
                active: true
            })
        );
        // another device plays: the state is its own, and not this box's
        let elsewhere = NOW_PLAYING.replace(r#""is_active":true"#, r#""is_active":false"#);
        assert!(!parse_now(&elsewhere).unwrap().active);
        // an older Soloist without the key counts as active
        assert!(
            parse_now(r#"{"status":"playing","volume":50}"#)
                .unwrap()
                .active
        );
    }

    #[test]
    fn the_status_and_volume_are_found_wherever_they_sit_and_in_any_case() {
        let s = parse_now(r#"{ "volume" : 35 , "status" : "Playing" }"#).unwrap();
        assert_eq!((s.playing, s.volume), (true, Some(35)));
        for status in ["paused", "idle", "loading", "buffering"] {
            let s = parse_now(&format!(r#"{{"status":"{status}","volume":50}}"#)).unwrap();
            assert!(!s.playing, "{status}");
        }
        // a float volume rounds, one past 100 is held to 100, no volume is None
        assert_eq!(
            parse_now(r#"{"status":"playing","volume":19.6}"#)
                .unwrap()
                .volume,
            Some(20)
        );
        assert_eq!(
            parse_now(r#"{"status":"playing","volume":150}"#)
                .unwrap()
                .volume,
            Some(100)
        );
        assert_eq!(parse_now(r#"{"status":"playing"}"#).unwrap().volume, None);
        assert_eq!(
            parse_now(r#"{"status":"playing","volume":null}"#)
                .unwrap()
                .volume,
            None
        );
        assert_eq!(
            parse_now(r#"{"status":"playing","volume":-5}"#)
                .unwrap()
                .volume,
            None
        );
    }

    #[test]
    fn a_title_with_quotes_and_braces_does_not_confuse_the_reader() {
        let json = r#"{"item":{"name":"he said \"status\":\"playing\" } {"},"status":"paused","volume":42}"#;
        let s = parse_now(json).unwrap();
        assert_eq!((s.playing, s.volume), (false, Some(42)));
    }

    #[test]
    fn text_that_is_not_a_state_is_not_read() {
        for bad in [
            "",
            "not json",
            "[]",
            "{}",
            r#"{"volume":5}"#,
            r#"{"status":"#,
            r#"{"status":{"a":1}}"#,
            "{\"status\" \"playing\"}",
        ] {
            assert_eq!(parse_now(bad), None, "{bad:?}");
        }
    }

    fn state(playing: bool, volume: Option<u32>) -> NowState {
        NowState {
            playing,
            volume,
            active: true,
        }
    }

    #[test]
    fn the_music_is_ducked_only_when_it_is_playing_and_louder_than_the_level() {
        assert!(should_duck(&state(true, Some(60)), 20, false));
        assert!(should_duck(&state(true, Some(21)), 20, false));
        // not louder than the level
        assert!(!should_duck(&state(true, Some(20)), 20, false));
        assert!(!should_duck(&state(true, Some(5)), 20, false));
        // not playing
        assert!(!should_duck(&state(false, Some(60)), 20, false));
        // volume unknown
        assert!(!should_duck(&state(true, None), 20, false));
        // the music plays on another Spotify Connect device: its volume is not touched
        let elsewhere = NowState {
            active: false,
            ..state(true, Some(60))
        };
        assert!(!should_duck(&elsewhere, 20, false));
        // already ducked by this listener
        assert!(!should_duck(&state(true, Some(60)), 20, true));
    }

    #[test]
    fn a_volume_one_point_off_the_level_still_counts_as_the_level() {
        assert!(volume_unchanged(20, 20));
        assert!(volume_unchanged(19, 20));
        assert!(volume_unchanged(21, 20));
        assert!(!volume_unchanged(22, 20));
        assert!(!volume_unchanged(18, 20));
        assert!(!volume_unchanged(60, 20));
        assert!(volume_unchanged(0, 0));
    }

    #[test]
    fn the_original_volume_is_a_whole_percent() {
        assert_eq!(parse_original("60\n"), Some(60));
        assert_eq!(parse_original(" 0 "), Some(0));
        assert_eq!(parse_original("100"), Some(100));
        for bad in ["", "101", "-3", "6.5", "sixty", "60 70"] {
            assert_eq!(parse_original(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn the_binary_is_the_env_override_or_the_default_under_home() {
        assert_eq!(
            soloist_bin(None, Some("/home/u")),
            "/home/u/.local/bin/soloist"
        );
        assert_eq!(
            soloist_bin(Some(""), Some("/home/u/")),
            "/home/u/.local/bin/soloist"
        );
        assert_eq!(
            soloist_bin(Some("/opt/soloist"), Some("/home/u")),
            "/opt/soloist"
        );
        assert_eq!(
            soloist_bin(Some("~/bin/s"), Some("/home/u")),
            "/home/u/bin/s"
        );
        // no home: the path is left as it is
        assert_eq!(soloist_bin(None, None), "~/.local/bin/soloist");
    }

    #[test]
    fn the_config_is_kept_in_range() {
        let c = DuckCfg::new(500, -1.0, -5.0, "s".into());
        assert_eq!((c.level, c.hold_s, c.max_s), (100, 0.0, 0.0));
    }

    #[test]
    fn only_a_wake_or_follow_session_for_the_models_is_ducked() {
        let model = "what do you think about the new album";
        assert!(duck_for_session(Origin::Wake, model));
        assert!(duck_for_session(Origin::Follow, model));
        // a local command is over in a moment
        assert!(!duck_for_session(Origin::Wake, "what time is it"));
        assert!(!duck_for_session(Origin::Follow, "pause the music"));
        // background audio and the relay's own question
        assert!(!duck_for_session(Origin::Armed, model));
        assert!(!duck_for_session(Origin::Heard, model));
        // nothing said
        assert!(!duck_for_session(Origin::Wake, "  "));
    }

    fn busy() -> Activity {
        Activity::default()
    }

    #[test]
    fn each_kind_of_activity_keeps_the_music_down() {
        assert!(busy().calm());
        for a in [
            Activity {
                capture: true,
                ..busy()
            },
            Activity {
                session: true,
                ..busy()
            },
            Activity {
                window: true,
                ..busy()
            },
            Activity {
                speaking: true,
                ..busy()
            },
            Activity {
                pending: true,
                ..busy()
            },
        ] {
            assert!(!a.calm(), "{a:?}");
            let mut calm = Calm::new(0.0);
            // calm for ever would restore; this activity never lets the hold start
            for i in 1..40 {
                assert!(!calm.restore_due(a, i as f64 * 0.5, &cfg()), "{a:?}");
            }
        }
    }

    #[test]
    fn the_volume_is_due_after_the_hold_of_calm() {
        let mut calm = Calm::new(0.0);
        let c = cfg();
        // active until t=3, calm from 3.5 on: the hold runs from the first calm poll
        assert!(!calm.restore_due(
            Activity {
                window: true,
                ..busy()
            },
            3.0,
            &c
        ));
        assert!(!calm.restore_due(busy(), 3.5, &c));
        assert!(!calm.restore_due(busy(), 4.0, &c));
        assert!(calm.restore_due(busy(), 4.5, &c));
    }

    #[test]
    fn activity_during_the_hold_starts_it_again() {
        let mut calm = Calm::new(0.0);
        let c = cfg();
        assert!(!calm.restore_due(busy(), 5.0, &c));
        assert!(!calm.restore_due(busy(), 5.5, &c));
        // he speaks again just before the hold is up
        assert!(!calm.restore_due(
            Activity {
                capture: true,
                ..busy()
            },
            5.9,
            &c
        ));
        assert!(!calm.restore_due(busy(), 6.0, &c));
        assert!(!calm.restore_due(busy(), 6.5, &c));
        assert!(calm.restore_due(busy(), 7.0, &c));
    }

    #[test]
    fn a_duck_older_than_the_limit_is_restored_whatever_is_going_on() {
        let c = cfg();
        let mut calm = Calm::new(10.0);
        let talking = Activity {
            speaking: true,
            pending: true,
            ..busy()
        };
        assert!(!calm.restore_due(talking, 99.5, &c));
        assert!(calm.restore_due(talking, 100.0, &c));
        assert!(calm.restore_due(talking, 120.0, &c));
    }

    /// A stand-in for the daemon: what it plays, and every volume set on it.
    #[derive(Clone)]
    struct Fake {
        state: Rc<RefCell<Result<NowState, String>>>,
        sets: Rc<RefCell<Vec<u32>>>,
        refuse_set: Rc<RefCell<bool>>,
        /// The daemon takes a volume but the call reports a failure (a timeout after it applied).
        applies_then_fails: Rc<RefCell<bool>>,
        /// How many times the state was asked for.
        reads: Rc<RefCell<u32>>,
    }

    impl Fake {
        fn playing(volume: u32) -> Self {
            Fake {
                state: Rc::new(RefCell::new(Ok(state(true, Some(volume))))),
                sets: Rc::default(),
                refuse_set: Rc::default(),
                applies_then_fails: Rc::default(),
                reads: Rc::default(),
            }
        }

        /// Spotify moves to another device that plays at `volume` (or back to this box).
        fn elsewhere(&self, volume: u32) {
            *self.state.borrow_mut() = Ok(NowState {
                active: false,
                ..state(true, Some(volume))
            });
        }

        /// Someone else sets the volume: the daemon now reports it.
        fn user_sets(&self, volume: u32) {
            *self.state.borrow_mut() = Ok(state(true, Some(volume)));
        }
    }

    impl Player for Fake {
        fn now(&self) -> Result<NowState, String> {
            *self.reads.borrow_mut() += 1;
            self.state.borrow().clone()
        }

        fn set_volume(&self, percent: u32) -> Result<(), String> {
            if *self.refuse_set.borrow() {
                return Err("exit 1".to_string());
            }
            self.sets.borrow_mut().push(percent);
            *self.state.borrow_mut() = Ok(state(true, Some(percent)));
            if *self.applies_then_fails.borrow() {
                return Err("timed out after 2s".to_string());
            }
            Ok(())
        }
    }

    /// An audio time for the restores that do not care about the pauses.
    const T: f64 = 10.0;

    fn scratch(name: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("iris-listen-duck-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// The duck worked from 60: its line, the flag and the record.
    fn assert_ducked_from_60(w: &mut DuckWorker<Fake>, dir: &std::path::Path) {
        assert_eq!(w.duck().as_deref(), Some("DUCK from=60 to=20"));
        assert!(w.ducked());
        assert_eq!(
            std::fs::read_to_string(dir.join(DUCK_FILE)).unwrap(),
            "60\n"
        );
    }

    /// The duck stands, waiting to be put back, and its record still holds 60.
    fn assert_pending_from_60(w: &DuckWorker<Fake>, dir: &std::path::Path) {
        assert!(w.ducked() && w.retrying());
        assert_eq!(
            std::fs::read_to_string(dir.join(DUCK_FILE)).unwrap(),
            "60\n"
        );
    }

    /// No record is left, and the scratch directory goes.
    fn assert_no_record_and_clean(dir: &std::path::Path) {
        assert!(!dir.join(DUCK_FILE).exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn worker(name: &str, fake: &Fake) -> (DuckWorker<Fake>, PathBuf) {
        let dir = scratch(name);
        let file = dir.join(DUCK_FILE);
        (DuckWorker::new(fake.clone(), cfg(), file), dir)
    }

    #[test]
    fn a_duck_records_the_original_then_lowers_the_volume_and_a_restore_undoes_it() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("cycle", &fake);
        assert_ducked_from_60(&mut w, &dir);
        assert!(!dir.join(".tmp").exists() && !dir.join(".duck.tmp").exists());
        assert_eq!(*fake.sets.borrow(), [20]);
        // a second wake while ducked does nothing, does not even ask the player, and does
        // not record 20 as the original
        let reads = *fake.reads.borrow();
        assert_eq!(w.duck(), None);
        assert_eq!(*fake.reads.borrow(), reads);
        assert_eq!(
            std::fs::read_to_string(dir.join(DUCK_FILE)).unwrap(),
            "60\n"
        );
        assert_eq!(*fake.sets.borrow(), [20]);

        assert_eq!(w.restore(T).as_deref(), Some("UNDUCK to=60"));
        assert!(!w.ducked());
        assert!(!dir.join(DUCK_FILE).exists());
        assert_eq!(*fake.sets.borrow(), [20, 60]);
        // nothing to restore twice
        assert_eq!(w.restore(T), None);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn music_that_is_paused_quiet_or_not_readable_is_not_ducked() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("skip", &fake);
        *fake.state.borrow_mut() = Ok(state(false, Some(60)));
        assert_eq!(w.duck(), None);
        *fake.state.borrow_mut() = Ok(state(true, Some(15)));
        assert_eq!(w.duck(), None);
        assert!(!w.ducked());
        assert!(!dir.join(DUCK_FILE).exists());
        assert!(fake.sets.borrow().is_empty());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_volume_changed_by_someone_else_is_left_alone() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("changed", &fake);
        w.duck();
        fake.user_sets(45);
        assert_eq!(
            w.restore(T).as_deref(),
            Some("UNDUCK skipped (volume changed)")
        );
        assert_eq!(
            *fake.sets.borrow(),
            [20],
            "no volume command after the user's"
        );
        assert!(!dir.join(DUCK_FILE).exists());
        assert!(!w.ducked());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_record_the_relay_deleted_just_ends_the_duck() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("vanished", &fake);
        w.duck();
        // the relay applied his own volume command and removed the record
        std::fs::remove_file(dir.join(DUCK_FILE)).unwrap();
        fake.user_sets(35);
        assert_eq!(w.restore(T), None);
        assert!(!w.ducked());
        assert_eq!(*fake.sets.borrow(), [20], "his volume is not overwritten");
        // and the next wake can duck again, from the new volume
        assert_eq!(w.duck().as_deref(), Some("DUCK from=35 to=20"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_failing_player_is_reported_once_and_never_leaves_a_record() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("fails", &fake);
        *fake.refuse_set.borrow_mut() = true;
        assert_eq!(w.duck().as_deref(), Some("DUCK failed (exit 1)"));
        assert_eq!(w.duck(), None, "the second failure is quiet");
        assert!(!w.ducked());
        assert!(!dir.join(DUCK_FILE).exists(), "no record without a duck");
        // the daemon is down altogether
        *fake.state.borrow_mut() = Err("could not start: no such file".into());
        assert_eq!(w.duck(), None);
        // a success arms the report again
        *fake.refuse_set.borrow_mut() = false;
        fake.user_sets(60);
        assert_eq!(w.duck().as_deref(), Some("DUCK from=60 to=20"));
        w.restore(T);
        *fake.refuse_set.borrow_mut() = true;
        fake.user_sets(60);
        assert!(w.duck().unwrap().starts_with("DUCK failed"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_restore_that_cannot_reach_the_player_keeps_the_record_and_tries_again() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("restore-fails", &fake);
        w.duck();
        *fake.state.borrow_mut() = Err("timed out after 2s".into());
        // the first failure is reported, the duck and its record stand
        assert_eq!(
            w.restore(10.0).as_deref(),
            Some("UNDUCK failed (timed out after 2s)")
        );
        assert_pending_from_60(&w, &dir);
        // within the pause nothing is asked of the player
        let reads = *fake.reads.borrow();
        assert_eq!(w.restore(10.5), None);
        assert_eq!(*fake.reads.borrow(), reads);
        // after it the try is made again; the same failure is not reported twice
        assert_eq!(w.restore(11.0), None);
        assert_eq!(*fake.reads.borrow(), reads + 1);
        assert!(w.ducked() && dir.join(DUCK_FILE).exists());
        // the pause doubled: 11 + 2
        assert_eq!(w.restore(12.9), None);
        assert_eq!(*fake.reads.borrow(), reads + 1);
        // the daemon is back, still at the duck level: the volume goes back, the record goes
        *fake.state.borrow_mut() = Ok(state(true, Some(20)));
        assert_eq!(w.restore(13.0).as_deref(), Some("UNDUCK to=60"));
        assert!(!w.ducked() && !w.retrying());
        assert!(!dir.join(DUCK_FILE).exists());
        assert_eq!(*fake.sets.borrow(), [20, 60]);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_volume_call_that_fails_on_restore_is_tried_again_too() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("restore-set-fails", &fake);
        w.duck();
        *fake.refuse_set.borrow_mut() = true;
        assert_eq!(w.restore(10.0).as_deref(), Some("UNDUCK failed (exit 1)"));
        assert!(w.ducked() && dir.join(DUCK_FILE).exists());
        *fake.refuse_set.borrow_mut() = false;
        assert_eq!(w.restore(11.0).as_deref(), Some("UNDUCK to=60"));
        assert!(!dir.join(DUCK_FILE).exists());
        // a failure after a success is reported again
        w.duck();
        *fake.refuse_set.borrow_mut() = true;
        assert!(w.restore(20.0).unwrap().starts_with("UNDUCK failed"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_restore_never_sets_the_volume_of_another_device() {
        // the laptop plays at the duck level: the record does not make it 60
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("away-level", &fake);
        assert_ducked_from_60(&mut w, &dir);
        fake.elsewhere(20);
        assert_eq!(w.restore(T), None);
        assert_eq!(*fake.sets.borrow(), [20], "only the duck set a volume");
        assert!(w.ducked() && dir.join(DUCK_FILE).exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn another_device_playing_keeps_the_record_and_is_not_a_changed_volume() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("away-changed", &fake);
        assert_ducked_from_60(&mut w, &dir);
        fake.elsewhere(45);
        assert_eq!(w.restore(T), None, "no skipped line");
        assert_pending_from_60(&w, &dir);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_desk_is_restored_once_it_is_the_active_device_again() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("away-back", &fake);
        assert_ducked_from_60(&mut w, &dir);
        fake.elsewhere(45);
        // far more looks than there are tries: none of them is a failure
        let mut at = T;
        for _ in 0..(MAX_RESTORE_TRIES * 3) {
            assert_eq!(w.restore(at), None);
            at += INACTIVE_RECHECK_S;
        }
        assert!(w.ducked() && dir.join(DUCK_FILE).exists());
        // the pause between looks holds: no `soloist` call inside it
        let reads = *fake.reads.borrow();
        assert_eq!(w.restore(at - 0.5), None);
        assert_eq!(*fake.reads.borrow(), reads);
        // playback comes back to the desk at the duck level
        *fake.state.borrow_mut() = Ok(state(true, Some(20)));
        assert_eq!(w.restore(at).as_deref(), Some("UNDUCK to=60"));
        assert_eq!(*fake.sets.borrow(), [20, 60]);
        assert!(!w.ducked() && !w.retrying());
        assert_no_record_and_clean(&dir);
    }

    #[test]
    fn a_kept_record_is_not_adopted_while_another_device_plays() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("away-adopt", &fake);
        std::fs::write(dir.join(DUCK_FILE), "70\n").unwrap();
        fake.elsewhere(20);
        assert_eq!(w.duck(), None);
        assert!(!w.ducked());
        assert!(fake.sets.borrow().is_empty());
        assert!(dir.join(DUCK_FILE).exists());
        // the desk plays at the duck level: now it is adopted, and the restore uses the record
        *fake.state.borrow_mut() = Ok(state(true, Some(20)));
        assert_eq!(w.duck(), None);
        assert!(w.ducked());
        assert_eq!(w.restore(T).as_deref(), Some("UNDUCK to=70"));
        assert_no_record_and_clean(&dir);
    }

    #[test]
    fn a_stale_record_at_start_waits_while_another_device_plays() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("away-recover", &fake);
        std::fs::write(dir.join(DUCK_FILE), "70\n").unwrap();
        fake.elsewhere(20);
        assert_eq!(w.recover(), None);
        assert!(fake.sets.borrow().is_empty());
        assert!(w.ducked() && dir.join(DUCK_FILE).exists());
        *fake.state.borrow_mut() = Ok(state(true, Some(20)));
        assert_eq!(
            w.restore(T + INACTIVE_RECHECK_S).as_deref(),
            Some("UNDUCK to=70")
        );
        assert_no_record_and_clean(&dir);
    }

    #[test]
    fn the_pauses_between_tries_double_up_to_a_limit() {
        let pauses: Vec<f64> = (1..=8).map(backoff_s).collect();
        assert_eq!(pauses, [1.0, 2.0, 4.0, 8.0, 16.0, 16.0, 16.0, 16.0]);
    }

    #[test]
    fn a_restore_that_never_works_gives_up_but_keeps_the_record_for_the_next_wake() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("restore-gives-up", &fake);
        w.duck();
        *fake.state.borrow_mut() = Err("timed out after 2s".into());
        let mut lines = Vec::new();
        let mut at = 10.0;
        for _ in 0..MAX_RESTORE_TRIES {
            lines.extend(w.restore(at));
            at += 100.0;
        }
        // reported once, then the end of it
        assert_eq!(
            lines,
            [
                "UNDUCK failed (timed out after 2s)",
                "UNDUCK gave up (timed out after 2s), .duck kept"
            ]
        );
        assert!(!w.ducked() && !w.retrying());
        assert!(dir.join(DUCK_FILE).exists(), "the record stays");
        // nothing more is asked of the player
        let reads = *fake.reads.borrow();
        assert_eq!(w.restore(at), None);
        assert_eq!(*fake.reads.borrow(), reads);
        // the music is still at the duck level when the next wake finds it: the duck is taken
        // over, not repeated, and the next calm gives the volume back
        *fake.state.borrow_mut() = Ok(state(true, Some(20)));
        assert_eq!(w.duck(), None);
        assert!(w.ducked());
        assert_eq!(*fake.sets.borrow(), [20], "no second duck");
        assert_eq!(w.restore(at + 1.0).as_deref(), Some("UNDUCK to=60"));
        assert_no_record_and_clean(&dir);
    }

    #[test]
    fn music_at_the_level_without_a_record_is_not_taken_over_and_a_louder_one_is_a_new_duck() {
        let fake = Fake::playing(20);
        let (mut w, dir) = worker("no-adopt", &fake);
        assert_eq!(w.duck(), None);
        assert!(!w.ducked());
        // a record with the music somewhere else is not taken over: it is a new duck, from
        // the volume the music has now
        std::fs::write(dir.join(DUCK_FILE), "60\n").unwrap();
        fake.user_sets(45);
        assert_eq!(w.duck().as_deref(), Some("DUCK from=45 to=20"));
        assert_eq!(
            std::fs::read_to_string(dir.join(DUCK_FILE)).unwrap(),
            "45\n"
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_duck_whose_call_failed_after_the_daemon_applied_it_keeps_its_record() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("duck-timeout", &fake);
        *fake.applies_then_fails.borrow_mut() = true;
        assert_ducked_from_60(&mut w, &dir);
        // and it is given back as any duck
        *fake.applies_then_fails.borrow_mut() = false;
        assert_eq!(w.restore(T).as_deref(), Some("UNDUCK to=60"));
        assert_no_record_and_clean(&dir);
    }

    /// A player that reports 60 once, then cannot be reached at all.
    struct Blind(std::cell::Cell<u32>);

    impl Player for Blind {
        fn now(&self) -> Result<NowState, String> {
            self.0.set(self.0.get() + 1);
            match self.0.get() {
                1 => Ok(state(true, Some(60))),
                _ => Err("timed out after 2s".into()),
            }
        }

        fn set_volume(&self, _: u32) -> Result<(), String> {
            Err("timed out after 2s".into())
        }
    }

    #[test]
    fn a_duck_whose_volume_cannot_be_read_back_keeps_its_record_and_says_so_once() {
        let dir = scratch("duck-blind");
        let file = dir.join(DUCK_FILE);
        let mut w = DuckWorker::new(Blind(Default::default()), cfg(), file.clone());
        assert_eq!(
            w.duck().as_deref(),
            Some("DUCK failed (timed out after 2s)")
        );
        // it may have been applied: the duck stands and the restore will look
        assert!(w.ducked());
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "60\n");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_duck_whose_call_failed_and_changed_nothing_leaves_no_record() {
        let fake = Fake::playing(60);
        let (mut w, dir) = worker("duck-refused", &fake);
        *fake.refuse_set.borrow_mut() = true;
        assert!(w.duck().unwrap().starts_with("DUCK failed"));
        assert!(!w.ducked());
        assert_no_record_and_clean(&dir);
    }

    #[test]
    fn the_volume_is_not_set_once_the_record_is_gone() {
        let fake = Fake::playing(60);
        let (w, dir) = worker("recorded", &fake);
        // the relay applied his volume command and deleted the record before the call
        assert_eq!(w.set_if_recorded(20), Ok(false));
        assert!(fake.sets.borrow().is_empty());
        std::fs::write(dir.join(DUCK_FILE), "60\n").unwrap();
        assert_eq!(w.set_if_recorded(20), Ok(true));
        assert_eq!(*fake.sets.borrow(), [20]);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A player that reads 20 and, as it does, the relay deletes the record.
    struct Takeover(Fake, PathBuf);

    impl Player for Takeover {
        fn now(&self) -> Result<NowState, String> {
            let state = self.0.now();
            let _ = std::fs::remove_file(&self.1);
            state
        }

        fn set_volume(&self, percent: u32) -> Result<(), String> {
            self.0.set_volume(percent)
        }
    }

    #[test]
    fn a_restore_does_not_overwrite_a_volume_the_relay_took_over_while_it_looked() {
        let fake = Fake::playing(20);
        let dir = scratch("restore-race");
        let file = dir.join(DUCK_FILE);
        let mut w = DuckWorker::new(Takeover(fake.clone(), file.clone()), cfg(), file.clone());
        std::fs::write(&file, "60\n").unwrap();
        w.ducked = true;
        assert_eq!(w.restore(T), None, "the record went: his volume stands");
        assert!(fake.sets.borrow().is_empty());
        assert!(!w.ducked());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_stale_record_at_start_is_restored_when_the_volume_is_still_ducked() {
        let fake = Fake::playing(20);
        let (mut w, dir) = worker("stale", &fake);
        std::fs::write(dir.join(DUCK_FILE), "55\n").unwrap();
        assert_eq!(w.recover().as_deref(), Some("UNDUCK to=55"));
        assert_eq!(*fake.sets.borrow(), [55]);
        assert!(!dir.join(DUCK_FILE).exists());

        // the volume was changed since: only the record goes
        let fake = Fake::playing(40);
        let (mut w, dir2) = worker("stale-changed", &fake);
        std::fs::write(dir2.join(DUCK_FILE), "55\n").unwrap();
        assert_eq!(
            w.recover().as_deref(),
            Some("UNDUCK skipped (volume changed)")
        );
        assert!(fake.sets.borrow().is_empty());
        assert!(!dir2.join(DUCK_FILE).exists());

        // a garbled record is removed without touching the volume
        let (mut w, dir3) = worker("stale-garbled", &fake);
        std::fs::write(dir3.join(DUCK_FILE), "loud\n").unwrap();
        assert_eq!(w.recover(), None);
        assert!(!dir3.join(DUCK_FILE).exists());
        assert!(fake.sets.borrow().is_empty());
        // no record: nothing to do
        assert_eq!(w.recover(), None);
        for d in [dir, dir2, dir3] {
            std::fs::remove_dir_all(d).unwrap();
        }
    }

    #[test]
    fn a_command_is_captured_and_limited_in_time() {
        let t = Duration::from_secs(2);
        assert_eq!(
            run_capture("sh", &["-c", "echo hi"], t).as_deref(),
            Ok("hi\n")
        );
        assert_eq!(
            run_capture("sh", &["-c", "exit 3"], t),
            Err("exit 3".to_string())
        );
        assert_eq!(
            run_capture("sh", &["-c", "kill -9 $$"], t),
            Err("killed by a signal".to_string())
        );
        let started = Instant::now();
        assert_eq!(
            run_capture("sh", &["-c", "sleep 5"], Duration::from_millis(200)),
            Err("timed out after 0.2s".to_string())
        );
        assert!(started.elapsed() < Duration::from_secs(2));
        assert!(run_capture("/nonexistent/soloist", &[], t)
            .unwrap_err()
            .starts_with("could not start"));
    }

    #[test]
    fn the_real_player_reads_a_state_and_sets_a_volume_through_the_binary() {
        // a stand-in binary: `now --json` prints a state, `volume N` records N
        let dir = scratch("cli");
        let bin = dir.join("soloist");
        let log = dir.join("volume");
        let script = format!(
            "#!/bin/sh\n[ \"$1\" = ctl ] || exit 9\ncase \"$2\" in\n now) echo '{}';;\n volume) echo \"$3\" > {};;\n *) exit 2;;\nesac\n",
            NOW_PLAYING,
            log.display()
        );
        std::fs::write(&bin, script).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
        let player = SoloistCli::new(bin.to_str().unwrap().to_string());
        assert_eq!(player.now(), Ok(state(true, Some(60))));
        assert_eq!(player.set_volume(20), Ok(()));
        assert_eq!(std::fs::read_to_string(&log).unwrap(), "20\n");
        // a binary that is not there is an error, not a panic
        let missing = SoloistCli::new("/nonexistent/soloist".into());
        assert!(missing.now().is_err());
        assert!(missing.set_volume(20).is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    static EVENTS: std::sync::Mutex<Vec<String>> = std::sync::Mutex::new(Vec::new());

    fn record_event(line: &str) {
        EVENTS.lock().unwrap().push(line.to_string());
    }

    fn events() -> Vec<String> {
        EVENTS.lock().unwrap().clone()
    }

    /// Wait up to five seconds for `cond`.
    fn wait_until(what: &str, cond: impl Fn() -> bool) {
        let start = Instant::now();
        while !cond() {
            assert!(
                start.elapsed() < Duration::from_secs(5),
                "timed out: {what}"
            );
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// A stand-in `soloist` in a fresh directory: `now --json` reports a playing track at the
    /// volume in the file `vol` (60 to begin with), `volume N` writes N to it. Returns the
    /// directory, the volume file and a config that calls the script.
    fn stand_in(name: &str) -> (PathBuf, PathBuf, DuckCfg) {
        use std::os::unix::fs::PermissionsExt;
        let dir = scratch(name);
        let vol = dir.join("vol");
        std::fs::write(&vol, "60\n").unwrap();
        let bin = dir.join("soloist");
        let script = format!(
            "#!/bin/sh\ncase \"$2\" in\n now) printf '{{\"status\":\"playing\",\"volume\":%s}}' \"$(cat {v})\";;\n volume) echo \"$3\" > {v};;\nesac\n",
            v = vol.display()
        );
        std::fs::write(&bin, script).unwrap();
        std::fs::set_permissions(&bin, std::fs::Permissions::from_mode(0o755)).unwrap();
        let cfg = DuckCfg::new(20, 1.0, 90.0, bin.to_str().unwrap().to_string());
        (dir, vol, cfg)
    }

    fn volume_of(vol: &std::path::Path) -> String {
        std::fs::read_to_string(vol).unwrap().trim().to_string()
    }

    fn has_event(text: &str) -> bool {
        events().iter().any(|e| e.contains(text))
    }

    #[test]
    fn the_worker_thread_ducks_and_restores_through_a_stand_in_binary() {
        let (dir, vol, cfg) = stand_in("thread");
        let file = dir.join(DUCK_FILE);
        let mut d = Ducking::start(cfg, file.clone(), record_event, true);
        // a poll with nothing ducked asks for nothing
        d.poll(0.5, busy());

        d.duck(1.0);
        wait_until("the duck", || volume_of(&vol) == "20");
        wait_until("the DUCK event", || has_event("t=1.0 DUCK from=60 to=20"));
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "60\n");

        // the room is calm from 2.0: not yet due at 2.0 or 2.5
        d.poll(2.0, busy());
        d.poll(2.5, busy());
        assert_eq!(volume_of(&vol), "20");
        // he speaks again at 2.8: the hold starts over, from 3.0
        let talking = Activity {
            capture: true,
            ..busy()
        };
        d.poll(2.8, talking);
        d.poll(3.0, busy());
        d.poll(3.5, busy());
        std::thread::sleep(Duration::from_millis(100));
        assert_eq!(volume_of(&vol), "20", "the hold restarted at 3.0");
        d.poll(4.0, busy());
        wait_until("the restore", || volume_of(&vol) == "60");
        wait_until("the UNDUCK event", || has_event("t=4.0 UNDUCK to=60"));
        assert!(!file.exists());
        wait_until("the worker to finish", || {
            !d.shared.active.load(Ordering::SeqCst)
        });
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_worker_thread_forgets_a_duck_the_relay_cancelled_and_ducks_again_later() {
        let (dir, vol, cfg) = stand_in("thread-cancel");
        let file = dir.join(DUCK_FILE);
        let mut d = Ducking::start(cfg, file.clone(), record_event, true);
        d.duck(20.0);
        wait_until("the duck", || volume_of(&vol) == "20");
        wait_until("the worker to note it", || {
            d.shared.active.load(Ordering::SeqCst)
        });
        // the relay applies a volume command of its own and deletes the record
        std::fs::write(&vol, "45\n").unwrap();
        std::fs::remove_file(&file).unwrap();
        let speaking = Activity {
            speaking: true,
            ..busy()
        };
        d.poll(20.5, speaking);
        wait_until("the duck to be forgotten", || {
            !d.shared.active.load(Ordering::SeqCst)
        });
        assert_eq!(volume_of(&vol), "45", "his volume is not overwritten");
        // the next poll sees the restore served and starts clean; a new wake ducks from 45
        d.poll(21.0, speaking);
        d.duck(30.0);
        wait_until("the second duck", || volume_of(&vol) == "20");
        wait_until("its event", || has_event("t=30.0 DUCK from=45 to=20"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_music_is_touched_only_with_a_spool_and_a_stale_record_is_put_back_even_with_duck_off() {
        assert_eq!(Mode::of(true, true), Mode::On);
        assert_eq!(Mode::of(false, true), Mode::RecoverOnly);
        assert_eq!(Mode::of(true, false), Mode::Off);
        assert_eq!(Mode::of(false, false), Mode::Off);
    }

    #[test]
    fn a_stale_record_is_put_back_at_start_and_nothing_is_ducked_when_duck_is_off() {
        let (dir, vol, cfg) = stand_in("thread-off");
        let file = dir.join(DUCK_FILE);
        std::fs::write(&vol, "20\n").unwrap();
        std::fs::write(&file, "55\n").unwrap();
        let d = Ducking::start(cfg, file.clone(), record_event, false);
        wait_until("the stale record to be put back", || {
            volume_of(&vol) == "55"
        });
        wait_until("the record to go", || !file.exists());
        // a wake does not duck
        d.duck(1.0);
        std::thread::sleep(Duration::from_millis(150));
        assert_eq!(volume_of(&vol), "55");
        assert!(!file.exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_worker_thread_puts_the_music_back_when_the_input_ends() {
        let (dir, vol, cfg) = stand_in("thread-final");
        let file = dir.join(DUCK_FILE);
        let d = Ducking::start(cfg, file.clone(), record_event, true);
        d.duck(7.0);
        wait_until("the duck", || volume_of(&vol) == "20");
        // no calm was seen: the end of input restores at once
        let started = Instant::now();
        d.finish(8.0);
        assert!(started.elapsed() < CMD_TIMEOUT);
        assert_eq!(volume_of(&vol), "60");
        assert!(!file.exists());
        assert!(has_event("t=8.0 UNDUCK to=60"));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn nothing_ducked_means_nothing_to_do_when_the_input_ends() {
        let (dir, vol, cfg) = stand_in("thread-final-idle");
        let d = Ducking::start(cfg, dir.join(DUCK_FILE), record_event, true);
        d.finish(1.0);
        assert_eq!(volume_of(&vol), "60");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn the_worker_thread_tries_a_failed_restore_again_until_the_player_answers() {
        let (dir, vol, cfg) = stand_in("thread-retry");
        let file = dir.join(DUCK_FILE);
        let mut d = Ducking::start(cfg, file.clone(), record_event, true);
        d.duck(100.0);
        wait_until("the duck", || volume_of(&vol) == "20");
        wait_until("the worker to note it", || {
            d.shared.active.load(Ordering::SeqCst)
        });
        // the player stops answering: `now` fails, as a stand-in binary that cannot be run
        let bin = std::path::PathBuf::from(&d.cfg.bin);
        let good = std::fs::read(&bin).unwrap();
        std::fs::write(&bin, "#!/bin/sh\nexit 1\n").unwrap();
        d.poll(101.0, busy());
        d.poll(102.5, busy());
        wait_until("the failure", || {
            has_event("t=102.5 UNDUCK failed (exit 1)")
        });
        assert!(file.exists(), "the record is kept");
        assert!(d.shared.active.load(Ordering::SeqCst));
        // it works again: the next poll after the pause restores
        std::fs::write(&bin, good).unwrap();
        for i in 0..8 {
            if volume_of(&vol) == "60" {
                break;
            }
            d.poll(103.0 + i as f64, busy());
            std::thread::sleep(Duration::from_millis(100));
        }
        wait_until("the restore", || volume_of(&vol) == "60");
        wait_until("the record to go", || !file.exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_capture_the_music_opened_does_not_hold_the_music_down() {
        let closed = Window::closed();
        let mut window = Window::closed();
        window.wake(10.0, 8.0);
        let conversation = OpenSession {
            woke: true,
            opened_in_follow: false,
            audio_s: 2.0,
        };
        // lyrics: a capture begun long after the window ended, no session
        let bg = activity(Some(40.0), None, &window, 41.0, false, false);
        assert!(bg.calm(), "{bg:?}");
        assert!(activity(Some(1.0), None, &closed, 2.0, false, false).calm());
        // an utterance he began inside the window and is still saying as it runs out
        let mine = activity(Some(17.5), None, &window, 19.0, false, false);
        assert!(mine.capture && !mine.calm(), "{mine:?}");
        // his open session, a window still open, and the relay's files
        assert!(!activity(None, Some(conversation), &closed, 41.0, false, false).calm());
        assert!(!activity(None, None, &window, 15.0, false, false).calm());
        assert!(!activity(None, None, &closed, 41.0, true, false).calm());
        assert!(!activity(None, None, &closed, 41.0, false, true).calm());
        // a session that only the relay's answer window opened may hold background speech
        let armed = OpenSession {
            woke: false,
            opened_in_follow: false,
            audio_s: 1.0,
        };
        assert!(activity(None, Some(armed), &closed, 41.0, false, false).calm());
    }

    #[test]
    fn lyrics_opening_captures_do_not_stop_the_hold_from_starting() {
        let window = Window::closed();
        let c = cfg();
        let mut calm = Calm::new(0.0);
        // a capture is open at every poll from t=2 on, none of them his
        let mut due_at = None;
        for i in 4..40 {
            let now = i as f64 * 0.5;
            let a = activity(Some(now - 0.3), None, &window, now, false, false);
            if calm.restore_due(a, now, &c) {
                due_at = Some(now);
                break;
            }
        }
        assert_eq!(due_at, Some(3.0), "the hold ran from the first poll");
    }
}
