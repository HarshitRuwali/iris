//! Everything in `iris-tts` that does not need the speech model: argument parsing, the
//! request and response of the server's socket protocol, the per-connection handler, the
//! atomic WAV write and the private Unix socket. The model glue (loading Kokoro through
//! sherpa-onnx, the accept loop) is in `main.rs`, so all of this is unit tested with a fake
//! [`Engine`].
//!
//! # Protocol (serve mode)
//!
//! One connection carries one request line and one reply line, both JSON, then closes.
//!
//! Request (one line, at most [`MAX_REQUEST_BYTES`] including the newline):
//!
//! ```json
//! {"text": "Hello there.", "out": "/dev/shm/say.wav", "speaker": 21, "speed": 1.0}
//! ```
//!
//! | Field | Required | Rule |
//! |---|---|---|
//! | `text` | yes | A non-blank string of at most [`MAX_TEXT_CHARS`] characters with no NUL. |
//! | `out` | yes | An absolute path to a file whose directory exists. Written atomically. |
//! | `speaker` | no | An integer from 0 to the model's speaker count minus 1. Default: the server's. |
//! | `speed` | no | A number from [`MIN_SPEED`] to [`MAX_SPEED`]. Default: [`DEFAULT_SPEED`]. |
//!
//! `null` counts as absent for the optional fields and unknown fields are ignored.
//!
//! Reply: `{"ok":true,"audio_s":2.10,"synth_s":0.41}` (`audio_s` is the length of the WAV,
//! `synth_s` the time spent generating it, both in seconds) or
//! `{"ok":false,"error":"..."}`. Error messages are fixed strings and never repeat the
//! request, so they are safe to log.

use std::cell::RefCell;
use std::collections::VecDeque;
use std::fmt;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::{Path, PathBuf};
use std::time::Instant;

use serde_json::{Map, Value};

/// Most characters of `text` one request may carry.
pub const MAX_TEXT_CHARS: usize = 4000;
/// Longest request line accepted, newline included. Escaped text of the longest allowed
/// request fits with room to spare.
pub const MAX_REQUEST_BYTES: usize = 64 * 1024;
/// Speaker id when `--speaker` is not given: Iris's voice, the relay's default.
pub const DEFAULT_SPEAKER: i32 = 21;
/// Intra-op threads when `--threads` is not given.
pub const DEFAULT_THREADS: i32 = 2;
/// Most threads `--threads` accepts.
pub const MAX_THREADS: i32 = 64;
/// The environment variable that turns the reply cache on: the most replies it keeps.
pub const CACHE_ENV: &str = "IRIS_TTS_CACHE";
/// Most replies [`CACHE_ENV`] accepts.
pub const MAX_CACHE_ENTRIES: usize = 256;
/// A longer text is never cached: it is unlikely to be said again and its audio is large.
pub const MAX_CACHED_CHARS: usize = 120;
/// Speaking speed when a request gives none.
pub const DEFAULT_SPEED: f32 = 1.0;
/// Slowest speed a request may ask for.
pub const MIN_SPEED: f64 = 0.5;
/// Fastest speed a request may ask for.
pub const MAX_SPEED: f64 = 2.0;

/// The one-shot command line: the original `iris-spike-tts` interface.
#[derive(Debug, PartialEq, Eq)]
pub struct OneShot {
    pub model_dir: String,
    pub out: String,
    pub speaker: i32,
    pub threads: i32,
    pub text: String,
}

/// The serve-mode command line.
#[derive(Debug, PartialEq, Eq)]
pub struct Serve {
    pub socket: String,
    pub model_dir: String,
    pub speaker: i32,
    pub threads: i32,
}

/// What the command line asks for.
#[derive(Debug, PartialEq, Eq)]
pub enum Command {
    OneShot(OneShot),
    Serve(Serve),
    Help,
}

/// The usage text, with the name the program was started as.
pub fn usage(program: &str) -> String {
    format!(
        "usage: {program} <model-dir> <out.wav> <speaker-id> <threads> <text...>\n       \
         {program} --serve <socket-path> <model-dir> [--speaker N] [--threads N]\n       \
         {program} --help"
    )
}

/// Parse the full `argv` (program name first). Errors carry the usage text.
pub fn parse_args(argv: &[String]) -> Result<Command, String> {
    let program = argv.first().map_or("iris-tts", String::as_str);
    let rest = argv.get(1..).unwrap_or_default();
    let parsed = match rest.first().map(String::as_str) {
        Some("--serve") => parse_serve(&rest[1..]).map(Command::Serve),
        Some("--help" | "-h") => Ok(Command::Help),
        _ => parse_one_shot(rest).map(Command::OneShot),
    };
    parsed.map_err(|e| format!("{e}\n{}", usage(program)))
}

/// `<model-dir> <out.wav> <speaker-id> <threads> <text...>`: the words of the text are
/// joined with single spaces, as the spike did.
fn parse_one_shot(rest: &[String]) -> Result<OneShot, String> {
    let [model_dir, out, speaker, threads, text @ ..] = rest else {
        return Err("missing arguments".to_string());
    };
    if text.is_empty() {
        return Err("missing <text>".to_string());
    }
    Ok(OneShot {
        model_dir: model_dir.clone(),
        out: out.clone(),
        speaker: speaker
            .parse()
            .map_err(|_| format!("invalid <speaker-id> {speaker:?}"))?,
        threads: threads
            .parse()
            .map_err(|_| format!("invalid <threads> {threads:?}"))?,
        text: text.join(" "),
    })
}

/// `<socket-path> <model-dir> [--speaker N] [--threads N]`, the options in any position.
fn parse_serve(rest: &[String]) -> Result<Serve, String> {
    let mut positional = Vec::new();
    let mut speaker = DEFAULT_SPEAKER;
    let mut threads = DEFAULT_THREADS;
    let mut args = rest.iter();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--speaker" => speaker = flag_value(arg, args.next())?,
            "--threads" => threads = flag_value(arg, args.next())?,
            flag if flag.starts_with("--") => return Err(format!("unknown option {flag}")),
            _ => positional.push(arg.clone()),
        }
    }
    check_serve_numbers(speaker, threads)?;
    let Ok([socket, model_dir]) = <[String; 2]>::try_from(positional) else {
        return Err("--serve needs <socket-path> and <model-dir>".to_string());
    };
    Ok(Serve {
        socket,
        model_dir,
        speaker,
        threads,
    })
}

/// The whole number after an option such as `--speaker`.
fn flag_value(flag: &str, value: Option<&String>) -> Result<i32, String> {
    let value = value.ok_or_else(|| format!("{flag} needs a value"))?;
    value
        .parse()
        .map_err(|_| format!("{flag} needs a whole number, got {value:?}"))
}

/// Range checks for the numbers of serve mode.
fn check_serve_numbers(speaker: i32, threads: i32) -> Result<(), String> {
    if speaker < 0 {
        return Err("--speaker must be 0 or more".to_string());
    }
    if !(1..=MAX_THREADS).contains(&threads) {
        return Err(format!("--threads must be from 1 to {MAX_THREADS}"));
    }
    Ok(())
}

/// What the server was started with and what the model offers; requests are checked
/// against it and fall back to its speaker and speed.
#[derive(Debug, Clone, Copy)]
pub struct ServerSettings {
    pub speaker: i32,
    pub speed: f32,
    /// Speakers the model reports. `0` (or less) means unknown: the upper bound on a
    /// request's `speaker` is then not checked.
    pub num_speakers: i32,
}

/// A validated synthesis request, with the server's defaults filled in.
#[derive(Debug, PartialEq)]
pub struct Job {
    pub text: String,
    pub out: PathBuf,
    pub speaker: i32,
    pub speed: f32,
}

/// Why a request was refused. The messages are fixed strings: they never contain request
/// content, so they can be logged and sent back as they are.
#[derive(Debug, PartialEq, Eq)]
pub enum RequestError {
    Empty,
    TooLarge,
    Unreadable,
    NotJson,
    NotObject,
    Missing(&'static str),
    WrongType(&'static str),
    TextEmpty,
    TextTooLong,
    NulByte(&'static str),
    OutNotAbsolute,
    OutNoFileName,
    OutParentMissing,
    SpeakerRange,
    SpeedRange,
}

impl RequestError {
    /// The message for problems with the request line and the shape of its fields; `None`
    /// for the others (see [`Self::value_message`]).
    fn shape_message(&self) -> Option<String> {
        Some(match self {
            Self::Empty => "empty request".to_string(),
            Self::TooLarge => format!("request is longer than {MAX_REQUEST_BYTES} bytes"),
            Self::Unreadable => "could not read the request".to_string(),
            Self::NotJson => "request is not valid JSON".to_string(),
            Self::NotObject => "request must be a JSON object".to_string(),
            Self::Missing(field) => format!("missing field \"{field}\""),
            Self::WrongType(field) => format!("field \"{field}\" has the wrong type"),
            Self::NulByte(field) => format!("\"{field}\" contains a NUL character"),
            _ => return None,
        })
    }

    /// The message for problems with the values of `text`, `out`, `speaker` and `speed`.
    /// The catch-all arm is for the variants [`Self::shape_message`] covers; a test checks
    /// that no variant reaches it.
    fn value_message(&self) -> String {
        match self {
            Self::TextEmpty => "text is empty".to_string(),
            Self::TextTooLong => format!("text is longer than {MAX_TEXT_CHARS} characters"),
            Self::OutNotAbsolute => "out must be an absolute path".to_string(),
            Self::OutNoFileName => "out must name a file".to_string(),
            Self::OutParentMissing => "the directory of out does not exist".to_string(),
            Self::SpeakerRange => "speaker is out of range".to_string(),
            Self::SpeedRange => format!("speed must be from {MIN_SPEED} to {MAX_SPEED}"),
            _ => UNDESCRIBED.to_string(),
        }
    }
}

/// What [`RequestError::value_message`] says for a variant it does not describe.
const UNDESCRIBED: &str = "invalid request";

impl fmt::Display for RequestError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let message = self.shape_message().unwrap_or_else(|| self.value_message());
        f.write_str(&message)
    }
}

/// Read the request line from `reader`: up to the first newline or the end of input,
/// never more than [`MAX_REQUEST_BYTES`] bytes.
pub fn read_request_line<R: Read>(reader: R) -> Result<String, RequestError> {
    let mut limited = BufReader::new(reader.take(MAX_REQUEST_BYTES as u64 + 1));
    let mut buf = Vec::new();
    limited
        .read_until(b'\n', &mut buf)
        .map_err(|_| RequestError::Unreadable)?;
    if buf.len() > MAX_REQUEST_BYTES {
        return Err(RequestError::TooLarge);
    }
    let line = String::from_utf8(buf).map_err(|_| RequestError::NotJson)?;
    if line.trim().is_empty() {
        return Err(RequestError::Empty);
    }
    Ok(line)
}

/// Parse and validate one request line. Pure: whether the directory of `out` exists is
/// checked separately by [`check_out_parent`].
pub fn parse_request(line: &str, settings: &ServerSettings) -> Result<Job, RequestError> {
    let value: Value = serde_json::from_str(line.trim()).map_err(|_| RequestError::NotJson)?;
    let obj = value.as_object().ok_or(RequestError::NotObject)?;
    Ok(Job {
        text: text_field(obj)?,
        out: out_field(obj)?,
        speaker: speaker_field(obj, settings)?,
        speed: speed_field(obj, settings)?,
    })
}

/// A required string field.
fn string_field<'a>(
    obj: &'a Map<String, Value>,
    key: &'static str,
) -> Result<&'a str, RequestError> {
    match obj.get(key) {
        None | Some(Value::Null) => Err(RequestError::Missing(key)),
        Some(Value::String(s)) => Ok(s),
        Some(_) => Err(RequestError::WrongType(key)),
    }
}

/// An optional field: absent and `null` are the same.
fn optional<'a>(obj: &'a Map<String, Value>, key: &str) -> Option<&'a Value> {
    obj.get(key).filter(|v| !v.is_null())
}

fn text_field(obj: &Map<String, Value>) -> Result<String, RequestError> {
    let text = string_field(obj, "text")?;
    if text.contains('\0') {
        return Err(RequestError::NulByte("text"));
    }
    if text.trim().is_empty() {
        return Err(RequestError::TextEmpty);
    }
    if text.chars().count() > MAX_TEXT_CHARS {
        return Err(RequestError::TextTooLong);
    }
    Ok(text.to_string())
}

fn out_field(obj: &Map<String, Value>) -> Result<PathBuf, RequestError> {
    let raw = string_field(obj, "out")?;
    if raw.contains('\0') {
        return Err(RequestError::NulByte("out"));
    }
    let path = Path::new(raw);
    if !path.is_absolute() {
        return Err(RequestError::OutNotAbsolute);
    }
    if raw.ends_with('/') || path.file_name().is_none() {
        return Err(RequestError::OutNoFileName);
    }
    Ok(path.to_path_buf())
}

fn speaker_field(obj: &Map<String, Value>, settings: &ServerSettings) -> Result<i32, RequestError> {
    let Some(value) = optional(obj, "speaker") else {
        return Ok(settings.speaker);
    };
    let wide = value.as_i64().ok_or(RequestError::WrongType("speaker"))?;
    let id = i32::try_from(wide).map_err(|_| RequestError::SpeakerRange)?;
    let limit = if settings.num_speakers > 0 {
        settings.num_speakers
    } else {
        i32::MAX
    };
    if (0..limit).contains(&id) {
        Ok(id)
    } else {
        Err(RequestError::SpeakerRange)
    }
}

fn speed_field(obj: &Map<String, Value>, settings: &ServerSettings) -> Result<f32, RequestError> {
    let Some(value) = optional(obj, "speed") else {
        return Ok(settings.speed);
    };
    let speed = value.as_f64().ok_or(RequestError::WrongType("speed"))?;
    if (MIN_SPEED..=MAX_SPEED).contains(&speed) {
        Ok(speed as f32)
    } else {
        Err(RequestError::SpeedRange)
    }
}

/// The directory of `out` must exist (the file name was already checked by
/// [`parse_request`]).
pub fn check_out_parent(out: &Path) -> Result<(), RequestError> {
    match out.parent() {
        Some(parent) if parent.is_dir() => Ok(()),
        _ => Err(RequestError::OutParentMissing),
    }
}

/// Seconds as a finite number for the reply (JSON has no NaN or infinity).
fn finite(x: f64) -> f64 {
    if x.is_finite() {
        x
    } else {
        0.0
    }
}

/// The success reply line (without its newline).
pub fn encode_ok(audio_s: f64, synth_s: f64) -> String {
    format!(
        "{{\"ok\":true,\"audio_s\":{:.2},\"synth_s\":{:.2}}}",
        finite(audio_s),
        finite(synth_s)
    )
}

/// The failure reply line (without its newline); `message` is JSON-escaped.
pub fn encode_err(message: &str) -> String {
    format!(
        "{{\"ok\":false,\"error\":{}}}",
        Value::String(message.to_string())
    )
}

/// The result of one synthesis.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Synthesized {
    /// Length of the WAV in seconds.
    pub audio_s: f64,
    /// Seconds spent generating it.
    pub synth_s: f64,
}

/// The speech engine behind the server.
pub trait Engine {
    /// Synthesise `job.text` and write the WAV to `job.out` (see [`write_atomic`]). The
    /// error text goes back to the client and into the log: it must not repeat the text.
    fn synthesize(&self, job: &Job) -> Result<Synthesized, String>;
}

/// The environment variable naming a file of replies to make ready after the start.
pub const WARM_ENV: &str = "IRIS_TTS_WARM";

/// The texts of a warm list: one per line, blank lines and `#` comments skipped, lines too
/// long to be cached skipped, at most [`MAX_CACHE_ENTRIES`].
pub fn warm_texts(list: &str) -> VecDeque<String> {
    list.lines()
        .map(str::trim)
        .filter(|l| !l.is_empty() && !l.starts_with('#'))
        .filter(|l| l.chars().count() <= MAX_CACHED_CHARS)
        .take(MAX_CACHE_ENTRIES)
        .map(String::from)
        .collect()
}

/// The next connection on `listener`. While none is waiting, `idle` is called to do one
/// piece of background work at a time, until it returns `false`; a client therefore waits
/// for at most one piece.
pub fn accept_or_idle(
    listener: &UnixListener,
    idle: &mut dyn FnMut() -> bool,
) -> io::Result<UnixStream> {
    listener.set_nonblocking(true)?;
    let waiting = loop {
        match listener.accept() {
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                if !idle() {
                    break None;
                }
            }
            other => break Some(other),
        }
    };
    listener.set_nonblocking(false)?;
    let (stream, _) = match waiting {
        Some(accepted) => accepted?,
        None => listener.accept()?,
    };
    Ok(stream)
}

/// The value of [`CACHE_ENV`]: unset or empty is `0` (no cache), else a whole number from
/// 0 to [`MAX_CACHE_ENTRIES`].
pub fn parse_cache_entries(value: Option<&str>) -> Result<usize, String> {
    match value.map(str::trim) {
        None | Some("") => Ok(0),
        Some(v) => v
            .parse()
            .ok()
            .filter(|n| *n <= MAX_CACHE_ENTRIES)
            .ok_or_else(|| {
                format!("{CACHE_ENV} must be a whole number from 0 to {MAX_CACHE_ENTRIES}")
            }),
    }
}

/// One reply kept by [`Cached`]: what was asked and the WAV the engine wrote for it.
struct Kept {
    text: String,
    speaker: i32,
    speed: u32,
    wav: Vec<u8>,
    audio_s: f64,
    /// From the warm list: never dropped and not counted against the room.
    pinned: bool,
}

impl Kept {
    fn answers(&self, job: &Job) -> bool {
        self.text == job.text && self.speaker == job.speaker && self.speed == job.speed.to_bits()
    }
}

/// An [`Engine`] that keeps the audio of the last few short texts, so that a sentence said
/// again (the same text, speaker and speed) is written out without synthesising it. In
/// memory only: nothing is stored on disk and a restart forgets everything. With room for
/// `0` replies every request goes to the engine.
pub struct Cached<E> {
    engine: E,
    room: usize,
    /// Least recently used first.
    kept: RefCell<VecDeque<Kept>>,
}

impl<E: Engine> Cached<E> {
    pub fn new(engine: E, room: usize) -> Self {
        Self {
            engine,
            room,
            kept: RefCell::new(VecDeque::new()),
        }
    }

    /// Write the kept audio for `job` to its `out`; `None` when there is none, or when it
    /// could not be written (the engine then has its turn and reports why).
    fn replay(&self, job: &Job) -> Option<Synthesized> {
        let started = Instant::now();
        let mut kept = self.kept.borrow_mut();
        let at = kept.iter().position(|k| k.answers(job))?;
        let hit = kept.remove(at)?;
        let written = write_atomic(&job.out, |tmp| std::fs::write(tmp, &hit.wav).is_ok());
        let audio_s = hit.audio_s;
        kept.push_back(hit);
        written.ok()?;
        Some(Synthesized {
            audio_s,
            synth_s: started.elapsed().as_secs_f64(),
        })
    }

    /// Keep the reply to `job` for good (the warm list). One already kept because a client
    /// asked for it is pinned as it is; else it is made now, writing `out` as
    /// [`Engine::synthesize`] does. Does nothing when there is no cache.
    pub fn pin(&self, job: &Job) -> Result<(), String> {
        if self.room == 0 {
            return Ok(());
        }
        if let Some(kept) = self.kept.borrow_mut().iter_mut().find(|k| k.answers(job)) {
            kept.pinned = true;
            return Ok(());
        }
        let made = guarded(&self.engine, job)?;
        self.keep(job, made.audio_s, true);
        Ok(())
    }

    /// Keep the audio the engine has just written for `job`, dropping the oldest.
    fn keep(&self, job: &Job, audio_s: f64, pinned: bool) {
        let Ok(wav) = std::fs::read(&job.out) else {
            return;
        };
        let mut kept = self.kept.borrow_mut();
        if !pinned && kept.iter().filter(|k| !k.pinned).count() >= self.room {
            if let Some(oldest) = kept.iter().position(|k| !k.pinned) {
                kept.remove(oldest);
            }
        }
        kept.push_back(Kept {
            text: job.text.clone(),
            speaker: job.speaker,
            speed: job.speed.to_bits(),
            wav,
            audio_s,
            pinned,
        });
    }
}

impl<E: Engine> Engine for Cached<E> {
    fn synthesize(&self, job: &Job) -> Result<Synthesized, String> {
        if self.room == 0 || job.text.chars().count() > MAX_CACHED_CHARS {
            return self.engine.synthesize(job);
        }
        if let Some(hit) = self.replay(job) {
            return Ok(hit);
        }
        let made = self.engine.synthesize(job)?;
        self.keep(job, made.audio_s, false);
        Ok(made)
    }
}

/// [`Engine::synthesize`] with a panic turned into an error, so that neither a request nor
/// the warm list can end the server.
fn guarded<E: Engine>(engine: &E, job: &Job) -> Result<Synthesized, String> {
    catch_unwind(AssertUnwindSafe(|| engine.synthesize(job)))
        .unwrap_or_else(|_| Err("internal error while synthesising".to_string()))
}

/// A request that finished.
struct Done {
    text_chars: usize,
    speaker: i32,
    audio_s: f64,
    synth_s: f64,
}

/// A request that failed; `text_chars` is known once the request parsed.
struct Failure {
    message: String,
    text_chars: Option<usize>,
}

impl Failure {
    fn early(error: RequestError) -> Self {
        Self {
            message: error.to_string(),
            text_chars: None,
        }
    }

    fn after_parse(message: String, text_chars: usize) -> Self {
        Self {
            message,
            text_chars: Some(text_chars),
        }
    }
}

/// Run one request through the engine. A panic in the engine becomes an error reply.
fn process<R: Read, E: Engine>(
    reader: R,
    engine: &E,
    settings: &ServerSettings,
) -> Result<Done, Failure> {
    let line = read_request_line(reader).map_err(Failure::early)?;
    let job = parse_request(&line, settings).map_err(Failure::early)?;
    let text_chars = job.text.chars().count();
    check_out_parent(&job.out).map_err(|e| Failure::after_parse(e.to_string(), text_chars))?;
    let made =
        guarded(engine, &job).map_err(|message| Failure::after_parse(message, text_chars))?;
    Ok(Done {
        text_chars,
        speaker: job.speaker,
        audio_s: made.audio_s,
        synth_s: made.synth_s,
    })
}

/// The log line for one request: lengths and timings only, never the text.
fn log_line(result: &Result<Done, Failure>, reply_sent: bool) -> String {
    let mut line = match result {
        Ok(d) => format!(
            "ok text_chars={} speaker={} audio_s={:.2} synth_s={:.2}",
            d.text_chars,
            d.speaker,
            finite(d.audio_s),
            finite(d.synth_s)
        ),
        Err(f) => match f.text_chars {
            Some(n) => format!("error text_chars={n} reason={:?}", f.message),
            None => format!("error reason={:?}", f.message),
        },
    };
    if !reply_sent {
        line.push_str(" reply_unsent");
    }
    line
}

/// Serve one connection: read the request line, synthesise, write the reply line. Never
/// fails and never panics on a bad request or a client that went away. Returns the line
/// for the server's log.
pub fn handle_connection<S: Read + Write, E: Engine>(
    mut stream: S,
    engine: &E,
    settings: &ServerSettings,
) -> String {
    let result = process(&mut stream, engine, settings);
    let reply = match &result {
        Ok(d) => encode_ok(d.audio_s, d.synth_s),
        Err(f) => encode_err(&f.message),
    };
    let sent = stream
        .write_all(reply.as_bytes())
        .and_then(|()| stream.write_all(b"\n"))
        .and_then(|()| stream.flush());
    log_line(&result, sent.is_ok())
}

/// The hidden sibling of `out` that is written first and renamed over it.
pub fn temp_path_for(out: &Path, pid: u32) -> PathBuf {
    let name = out
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    out.with_file_name(format!(".{name}.{pid}.tmp"))
}

/// Write a file so that a reader sees either nothing (or the previous file) or all of it:
/// `write` fills a hidden temporary file beside `out` (and returns whether it worked), then
/// it is renamed over `out`. The temporary file is removed on any failure.
pub fn write_atomic<F: FnOnce(&Path) -> bool>(out: &Path, write: F) -> io::Result<()> {
    let tmp = temp_path_for(out, std::process::id());
    if !write(&tmp) {
        let _ = std::fs::remove_file(&tmp);
        return Err(io::Error::other("the audio file could not be written"));
    }
    std::fs::rename(&tmp, out).inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

/// Remove a socket file nobody listens on. Refuses a path that is not a socket (it is
/// never deleted) and a socket another server still answers on.
pub fn clear_stale_socket(path: &Path) -> io::Result<()> {
    let meta = match std::fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e),
    };
    if !meta.file_type().is_socket() {
        let msg = format!("{} exists and is not a socket", path.display());
        return Err(io::Error::new(io::ErrorKind::AlreadyExists, msg));
    }
    if UnixStream::connect(path).is_ok() {
        let msg = format!("another server is already listening on {}", path.display());
        return Err(io::Error::new(io::ErrorKind::AddrInUse, msg));
    }
    std::fs::remove_file(path)
}

/// Listen on a Unix stream socket at `path` that is never reachable with looser
/// permissions than 0600: a stale socket file is removed first, the socket is bound to a
/// hidden name, made 0600, and only then renamed to `path`.
pub fn bind_private_socket(path: &Path) -> io::Result<UnixListener> {
    clear_stale_socket(path)?;
    let staging = temp_path_for(path, std::process::id());
    let _ = std::fs::remove_file(&staging);
    let listener = UnixListener::bind(&staging)?;
    std::fs::set_permissions(&staging, std::fs::Permissions::from_mode(0o600))
        .and_then(|()| std::fs::rename(&staging, path))
        .inspect_err(|_| {
            let _ = std::fs::remove_file(&staging);
        })?;
    Ok(listener)
}

#[cfg(test)]
mod args_tests {
    use super::{parse_args, usage, Command, OneShot, Serve};

    fn argv(parts: &[&str]) -> Vec<String> {
        std::iter::once("iris-tts")
            .chain(parts.iter().copied())
            .map(String::from)
            .collect()
    }

    #[test]
    fn one_shot_is_the_old_cli() {
        let got = parse_args(&argv(&["/m", "/o.wav", "21", "2", "hello", "big", "world"]));
        assert_eq!(
            got,
            Ok(Command::OneShot(OneShot {
                model_dir: "/m".into(),
                out: "/o.wav".into(),
                speaker: 21,
                threads: 2,
                text: "hello big world".into(),
            }))
        );
    }

    #[test]
    fn one_shot_keeps_the_old_leniency() {
        // The spike did not range check the numbers; neither does the one-shot mode.
        let got = parse_args(&argv(&["/m", "o.wav", "-1", "0", "x"]));
        assert!(matches!(got, Ok(Command::OneShot(_))));
    }

    #[test]
    fn one_shot_needs_five_arguments_and_gives_usage() {
        for parts in [&[][..], &["/m", "o.wav", "21", "2"][..], &["/m"][..]] {
            let err = parse_args(&argv(parts)).unwrap_err();
            assert!(err.contains(&usage("iris-tts")), "{err}");
        }
    }

    #[test]
    fn one_shot_rejects_non_numbers() {
        assert!(parse_args(&argv(&["/m", "o.wav", "x", "2", "hi"])).is_err());
        assert!(parse_args(&argv(&["/m", "o.wav", "21", "y", "hi"])).is_err());
    }

    #[test]
    fn serve_defaults() {
        let got = parse_args(&argv(&["--serve", "/run/s.sock", "/models/k"]));
        assert_eq!(
            got,
            Ok(Command::Serve(Serve {
                socket: "/run/s.sock".into(),
                model_dir: "/models/k".into(),
                speaker: 21,
                threads: 2,
            }))
        );
    }

    #[test]
    fn serve_options_go_anywhere() {
        let got = parse_args(&argv(&[
            "--serve",
            "--threads",
            "3",
            "/s",
            "/m",
            "--speaker",
            "5",
        ]));
        assert_eq!(
            got,
            Ok(Command::Serve(Serve {
                socket: "/s".into(),
                model_dir: "/m".into(),
                speaker: 5,
                threads: 3,
            }))
        );
    }

    #[test]
    fn serve_rejects_bad_command_lines() {
        let bad: [&[&str]; 10] = [
            &["--serve"],
            &["--serve", "/s"],
            &["--serve", "/s", "/m", "/extra"],
            &["--serve", "/s", "/m", "--speaker"],
            &["--serve", "/s", "/m", "--speaker", "x"],
            &["--serve", "/s", "/m", "--speaker", "-1"],
            &["--serve", "/s", "/m", "--threads", "0"],
            &["--serve", "/s", "/m", "--threads", "65"],
            &["--serve", "/s", "/m", "--speed", "1"],
            &["--serve", "/s", "/m", "--threads", "2.5"],
        ];
        for parts in bad {
            let err = parse_args(&argv(parts)).unwrap_err();
            assert!(err.contains("usage:"), "{parts:?}: {err}");
        }
    }

    #[test]
    fn help_is_not_an_error() {
        assert_eq!(parse_args(&argv(&["--help"])), Ok(Command::Help));
        assert_eq!(parse_args(&argv(&["-h"])), Ok(Command::Help));
    }
}

#[cfg(test)]
mod request_tests {
    use super::{
        check_out_parent, encode_err, encode_ok, parse_request, read_request_line, Job,
        RequestError, ServerSettings, MAX_REQUEST_BYTES,
    };
    use std::path::{Path, PathBuf};

    const SETTINGS: ServerSettings = ServerSettings {
        speaker: 21,
        speed: 1.0,
        num_speakers: 53,
    };

    fn parse(line: &str) -> Result<Job, RequestError> {
        parse_request(line, &SETTINGS)
    }

    #[test]
    fn minimal_request_gets_the_server_defaults() {
        let job = parse(r#"{"text": "Hello there.", "out": "/dev/shm/a.wav"}"#).unwrap();
        assert_eq!(
            job,
            Job {
                text: "Hello there.".into(),
                out: PathBuf::from("/dev/shm/a.wav"),
                speaker: 21,
                speed: 1.0,
            }
        );
    }

    #[test]
    fn overrides_null_and_unknown_fields() {
        let job = parse(r#"{"text":"x","out":"/a.wav","speaker":3,"speed":1.5,"extra":[1]}"#);
        let job = job.unwrap();
        assert_eq!((job.speaker, job.speed), (3, 1.5));
        let job = parse(r#"{"text":"x","out":"/a.wav","speaker":null,"speed":null}"#).unwrap();
        assert_eq!((job.speaker, job.speed), (21, 1.0));
        let job = parse(r#"{"text":"x","out":"/a.wav","speed":2}"#).unwrap();
        assert_eq!(job.speed, 2.0);
    }

    #[test]
    fn text_is_capped_in_characters_not_bytes() {
        let wide = "é".repeat(4000);
        let ok = format!(r#"{{"text":"{wide}","out":"/a.wav"}}"#);
        assert_eq!(parse(&ok).unwrap().text.chars().count(), 4000);
        let long = format!(r#"{{"text":"{wide}x","out":"/a.wav"}}"#);
        assert_eq!(parse(&long), Err(RequestError::TextTooLong));
    }

    #[test]
    fn bad_text_is_refused() {
        let cases = [
            (r#"{"out":"/a.wav"}"#, RequestError::Missing("text")),
            (
                r#"{"text":null,"out":"/a.wav"}"#,
                RequestError::Missing("text"),
            ),
            (
                r#"{"text":5,"out":"/a.wav"}"#,
                RequestError::WrongType("text"),
            ),
            (r#"{"text":"","out":"/a.wav"}"#, RequestError::TextEmpty),
            (
                r#"{"text":" \n\t ","out":"/a.wav"}"#,
                RequestError::TextEmpty,
            ),
            (
                r#"{"text":"a\u0000b","out":"/a.wav"}"#,
                RequestError::NulByte("text"),
            ),
        ];
        for (line, want) in cases {
            assert_eq!(parse(line), Err(want), "{line}");
        }
    }

    #[test]
    fn bad_out_is_refused() {
        let cases = [
            (r#"{"text":"x"}"#, RequestError::Missing("out")),
            (
                r#"{"text":"x","out":["/a.wav"]}"#,
                RequestError::WrongType("out"),
            ),
            (
                r#"{"text":"x","out":"a.wav"}"#,
                RequestError::OutNotAbsolute,
            ),
            (
                r#"{"text":"x","out":"./a.wav"}"#,
                RequestError::OutNotAbsolute,
            ),
            (r#"{"text":"x","out":""}"#, RequestError::OutNotAbsolute),
            (r#"{"text":"x","out":"/"}"#, RequestError::OutNoFileName),
            (r#"{"text":"x","out":"/tmp/"}"#, RequestError::OutNoFileName),
            (
                r#"{"text":"x","out":"/tmp/.."}"#,
                RequestError::OutNoFileName,
            ),
            (
                r#"{"text":"x","out":"/tmp/a\u0000.wav"}"#,
                RequestError::NulByte("out"),
            ),
        ];
        for (line, want) in cases {
            assert_eq!(parse(line), Err(want), "{line}");
        }
    }

    #[test]
    fn speaker_and_speed_are_range_checked() {
        let cases = [
            (r#""speaker":-1"#, RequestError::SpeakerRange),
            (r#""speaker":53"#, RequestError::SpeakerRange),
            (r#""speaker":1099511627776"#, RequestError::SpeakerRange),
            (r#""speaker":1.5"#, RequestError::WrongType("speaker")),
            (r#""speaker":"21""#, RequestError::WrongType("speaker")),
            (r#""speed":0"#, RequestError::SpeedRange),
            (r#""speed":0.49"#, RequestError::SpeedRange),
            (r#""speed":2.01"#, RequestError::SpeedRange),
            (r#""speed":"fast""#, RequestError::WrongType("speed")),
        ];
        for (field, want) in cases {
            let line = format!(r#"{{"text":"x","out":"/a.wav",{field}}}"#);
            assert_eq!(parse(&line), Err(want), "{line}");
        }
        assert!(parse(r#"{"text":"x","out":"/a.wav","speaker":52,"speed":0.5}"#).is_ok());
    }

    #[test]
    fn unknown_speaker_count_skips_the_upper_bound_only() {
        let unknown = ServerSettings {
            num_speakers: 0,
            ..SETTINGS
        };
        let high = r#"{"text":"x","out":"/a.wav","speaker":500}"#;
        assert!(parse_request(high, &unknown).is_ok());
        let negative = r#"{"text":"x","out":"/a.wav","speaker":-1}"#;
        assert!(parse_request(negative, &unknown).is_err());
    }

    #[test]
    fn not_a_request_is_refused() {
        assert_eq!(parse("not json"), Err(RequestError::NotJson));
        assert_eq!(parse(r#"{"text":"x""#), Err(RequestError::NotJson));
        assert_eq!(
            parse(r#"{"text":"x","out":"/a.wav"} trailing"#),
            Err(RequestError::NotJson)
        );
        assert_eq!(parse(r#"["text"]"#), Err(RequestError::NotObject));
        assert_eq!(parse("42"), Err(RequestError::NotObject));
    }

    #[test]
    fn every_error_has_its_own_message() {
        let all = [
            RequestError::Empty,
            RequestError::TooLarge,
            RequestError::Unreadable,
            RequestError::NotJson,
            RequestError::NotObject,
            RequestError::Missing("text"),
            RequestError::WrongType("out"),
            RequestError::TextEmpty,
            RequestError::TextTooLong,
            RequestError::NulByte("text"),
            RequestError::OutNotAbsolute,
            RequestError::OutNoFileName,
            RequestError::OutParentMissing,
            RequestError::SpeakerRange,
            RequestError::SpeedRange,
        ];
        let messages: Vec<String> = all.iter().map(ToString::to_string).collect();
        for message in &messages {
            assert_ne!(message, super::UNDESCRIBED);
            assert!(!message.is_empty());
        }
        let mut unique = messages.clone();
        unique.sort();
        unique.dedup();
        assert_eq!(unique.len(), messages.len(), "{messages:?}");
    }

    #[test]
    fn errors_never_repeat_the_request() {
        let line = r#"{"text":"top secret words","out":"/a.wav","speaker":"top secret words"}"#;
        let message = parse(line).unwrap_err().to_string();
        assert!(!message.contains("secret"), "{message}");
    }

    #[test]
    fn out_directory_must_exist() {
        assert!(check_out_parent(Path::new("/tmp/anything.wav")).is_ok());
        let missing = Path::new("/nonexistent-iris-tts-dir/a.wav");
        assert_eq!(
            check_out_parent(missing),
            Err(RequestError::OutParentMissing)
        );
        // A file is not a directory.
        let file_parent = Path::new("/etc/hostname/a.wav");
        assert!(check_out_parent(file_parent).is_err());
    }

    #[test]
    fn request_line_reading() {
        assert_eq!(
            read_request_line(&b"{\"a\":1}\n"[..]).unwrap(),
            "{\"a\":1}\n"
        );
        assert_eq!(read_request_line(&b"{\"a\":1}"[..]).unwrap(), "{\"a\":1}");
        // Only the first line is the request.
        assert_eq!(read_request_line(&b"one\ntwo\n"[..]).unwrap(), "one\n");
        assert_eq!(read_request_line(&b""[..]), Err(RequestError::Empty));
        assert_eq!(read_request_line(&b"  \n"[..]), Err(RequestError::Empty));
        assert_eq!(
            read_request_line(&b"\xff\xfe\n"[..]),
            Err(RequestError::NotJson)
        );
    }

    #[test]
    fn request_line_is_capped() {
        let mut ok = vec![b'a'; MAX_REQUEST_BYTES - 1];
        ok.push(b'\n');
        assert!(read_request_line(&ok[..]).is_ok());
        let mut over = vec![b'a'; MAX_REQUEST_BYTES];
        over.push(b'\n');
        assert_eq!(read_request_line(&over[..]), Err(RequestError::TooLarge));
        // No newline and endless input: stops at the cap instead of reading it all.
        let endless = std::io::repeat(b'a');
        assert_eq!(read_request_line(endless), Err(RequestError::TooLarge));
    }

    #[test]
    fn request_line_read_errors_are_reported() {
        struct Broken;
        impl std::io::Read for Broken {
            fn read(&mut self, _: &mut [u8]) -> std::io::Result<usize> {
                Err(std::io::ErrorKind::TimedOut.into())
            }
        }
        assert_eq!(read_request_line(Broken), Err(RequestError::Unreadable));
    }

    #[test]
    fn replies_are_json_lines() {
        assert_eq!(
            encode_ok(2.1, 0.412),
            r#"{"ok":true,"audio_s":2.10,"synth_s":0.41}"#
        );
        assert_eq!(
            encode_ok(f64::NAN, f64::INFINITY),
            r#"{"ok":true,"audio_s":0.00,"synth_s":0.00}"#
        );
        let err = encode_err("bad \"quote\"\nnewline");
        let parsed: serde_json::Value = serde_json::from_str(&err).unwrap();
        assert_eq!(parsed["ok"], false);
        assert_eq!(parsed["error"], "bad \"quote\"\nnewline");
        assert!(!err.contains('\n'));
    }
}

#[cfg(test)]
mod file_tests {
    use super::{bind_private_socket, temp_path_for, write_atomic};
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::UnixStream;
    use std::path::{Path, PathBuf};

    /// A fresh empty directory under the system temp dir, removed on drop.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let dir = std::env::temp_dir().join(format!("iris-tts-{tag}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&dir);
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }

        fn path(&self) -> &Path {
            &self.0
        }

        fn names(&self) -> Vec<String> {
            let mut names: Vec<String> = std::fs::read_dir(&self.0)
                .unwrap()
                .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
                .collect();
            names.sort();
            names
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn temp_file_sits_beside_the_target() {
        assert_eq!(
            temp_path_for(Path::new("/dev/shm/say.wav"), 7),
            PathBuf::from("/dev/shm/.say.wav.7.tmp")
        );
        assert_eq!(
            temp_path_for(Path::new("say.wav"), 7),
            PathBuf::from(".say.wav.7.tmp")
        );
    }

    #[test]
    fn atomic_write_shows_the_file_only_when_complete() {
        let dir = TempDir::new("atomic");
        let out = dir.path().join("a.wav");
        write_atomic(&out, |tmp| {
            // Half of the data is on disk, but only in a hidden file beside the target:
            // a reader of the target sees nothing yet.
            assert_ne!(tmp, out);
            assert_eq!(tmp.parent(), out.parent());
            std::fs::write(tmp, b"RIFF").unwrap();
            assert!(!out.exists(), "a reader must not see a partial file");
            std::fs::write(tmp, b"RIFFdata").is_ok()
        })
        .unwrap();
        assert_eq!(std::fs::read(&out).unwrap(), b"RIFFdata");
        assert_eq!(dir.names(), ["a.wav"]);
    }

    #[test]
    fn atomic_write_replaces_a_previous_file_whole() {
        let dir = TempDir::new("replace");
        let out = dir.path().join("a.wav");
        std::fs::write(&out, b"old old old old").unwrap();
        write_atomic(&out, |tmp| {
            // Half of the new data is on disk; the old file is still whole.
            std::fs::write(tmp, b"ne").unwrap();
            assert_eq!(std::fs::read(&out).unwrap(), b"old old old old");
            std::fs::write(tmp, b"new").is_ok()
        })
        .unwrap();
        assert_eq!(std::fs::read(&out).unwrap(), b"new");
    }

    #[test]
    fn failed_atomic_write_leaves_nothing_behind() {
        let dir = TempDir::new("failed");
        let out = dir.path().join("a.wav");
        let res = write_atomic(&out, |tmp| {
            std::fs::write(tmp, b"partial").unwrap();
            false
        });
        assert!(res.is_err());
        assert!(dir.names().is_empty(), "{:?}", dir.names());
        // A target that cannot be replaced (a directory) fails and cleans up too.
        std::fs::create_dir(&out).unwrap();
        let res = write_atomic(&out, |tmp| std::fs::write(tmp, b"x").is_ok());
        assert!(res.is_err());
        assert_eq!(dir.names(), ["a.wav"]);
    }

    #[test]
    fn socket_is_private_and_reachable() {
        let dir = TempDir::new("sock");
        let path = dir.path().join("s.sock");
        let listener = bind_private_socket(&path).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
        // Renaming the bound socket kept it connectable.
        let client = UnixStream::connect(&path).unwrap();
        let (server_side, _) = listener.accept().unwrap();
        drop((client, server_side));
        // Only the socket is left in the directory.
        assert_eq!(dir.names(), ["s.sock"]);
    }

    #[test]
    fn stale_socket_file_is_replaced() {
        let dir = TempDir::new("stale");
        let path = dir.path().join("s.sock");
        drop(bind_private_socket(&path).unwrap());
        assert!(path.exists(), "the dead socket file stays behind");
        let listener = bind_private_socket(&path).unwrap();
        assert!(UnixStream::connect(&path).is_ok());
        drop(listener);
    }

    #[test]
    fn live_socket_and_plain_files_are_not_clobbered() {
        let dir = TempDir::new("live");
        let path = dir.path().join("s.sock");
        let _first = bind_private_socket(&path).unwrap();
        let err = bind_private_socket(&path).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::AddrInUse);
        let plain = dir.path().join("precious.txt");
        std::fs::write(&plain, b"keep me").unwrap();
        let err = bind_private_socket(&plain).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::AlreadyExists);
        assert_eq!(std::fs::read(&plain).unwrap(), b"keep me");
    }
}

#[cfg(test)]
mod handler_tests {
    use super::{handle_connection, Engine, Job, ServerSettings, Synthesized};
    use serde_json::Value;
    use std::cell::RefCell;
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::UnixStream;

    const SETTINGS: ServerSettings = ServerSettings {
        speaker: 21,
        speed: 1.0,
        num_speakers: 53,
    };

    enum Mode {
        Fine,
        Fails,
        Panics,
    }

    /// Records the jobs it was given and either succeeds, fails or panics.
    struct Fake {
        mode: Mode,
        jobs: RefCell<Vec<Job>>,
    }

    impl Fake {
        fn new(mode: Mode) -> Self {
            Self {
                mode,
                jobs: RefCell::new(Vec::new()),
            }
        }
    }

    impl Engine for Fake {
        fn synthesize(&self, job: &Job) -> Result<Synthesized, String> {
            self.jobs.borrow_mut().push(Job {
                text: job.text.clone(),
                out: job.out.clone(),
                speaker: job.speaker,
                speed: job.speed,
            });
            match self.mode {
                Mode::Fine => Ok(Synthesized {
                    audio_s: 2.1,
                    synth_s: 0.41,
                }),
                Mode::Fails => Err("synthesis failed".to_string()),
                Mode::Panics => panic!("the engine blew up"),
            }
        }
    }

    /// Send `request` over a socket pair, run the handler, and return the parsed reply and
    /// the log line.
    fn exchange(engine: &Fake, request: &[u8]) -> (Value, String) {
        let (mut client, server) = UnixStream::pair().unwrap();
        client.write_all(request).unwrap();
        let log = handle_connection(server, engine, &SETTINGS);
        let mut reply = String::new();
        BufReader::new(client).read_line(&mut reply).unwrap();
        (serde_json::from_str(&reply).unwrap(), log)
    }

    #[test]
    fn good_request_is_answered_and_logged_without_its_text() {
        let engine = Fake::new(Mode::Fine);
        let req = br#"{"text":"Open the pod bay doors.","out":"/tmp/a.wav","speaker":4}"#;
        let (reply, log) = exchange(&engine, &[&req[..], b"\n"].concat());
        assert_eq!(reply["ok"], true);
        assert_eq!(reply["audio_s"], 2.1);
        assert_eq!(reply["synth_s"], 0.41);
        let jobs = engine.jobs.borrow();
        assert_eq!(jobs.len(), 1);
        assert_eq!((jobs[0].speaker, jobs[0].speed), (4, 1.0));
        assert_eq!(log, "ok text_chars=23 speaker=4 audio_s=2.10 synth_s=0.41");
        assert!(!log.contains("pod") && !reply.to_string().contains("pod"));
    }

    #[test]
    fn request_without_a_newline_is_read_to_the_end() {
        let engine = Fake::new(Mode::Fine);
        let (client, server) = UnixStream::pair().unwrap();
        (&client)
            .write_all(br#"{"text":"hi","out":"/tmp/a.wav"}"#)
            .unwrap();
        client.shutdown(std::net::Shutdown::Write).unwrap();
        let log = handle_connection(server, &engine, &SETTINGS);
        assert!(log.starts_with("ok "), "{log}");
    }

    #[test]
    fn bad_requests_get_an_error_and_never_reach_the_engine() {
        let engine = Fake::new(Mode::Fine);
        let cases: [&[u8]; 6] = [
            b"garbage\n",
            b"\n",
            br#"{"text":"secret","out":"relative.wav"}"#,
            br#"{"text":"secret","out":"/nonexistent-iris-tts-dir/a.wav"}"#,
            br#"{"text":"secret","out":"/tmp/a.wav","speaker":99}"#,
            br#"{"out":"/tmp/a.wav"}"#,
        ];
        for case in cases {
            let (reply, log) = exchange(&engine, &[case, b"\n"].concat());
            assert_eq!(reply["ok"], false, "{reply}");
            assert!(reply["error"].as_str().is_some_and(|e| !e.is_empty()));
            assert!(log.starts_with("error "), "{log}");
            assert!(!log.contains("secret") && !reply.to_string().contains("secret"));
        }
        assert!(engine.jobs.borrow().is_empty());
    }

    #[test]
    fn oversized_request_is_refused() {
        let engine = Fake::new(Mode::Fine);
        let big = vec![b'a'; 200_000];
        let (client, server) = UnixStream::pair().unwrap();
        // The socket buffer is smaller than the request: write from another thread.
        let writer = std::thread::spawn(move || {
            let _ = (&client).write_all(&big);
            client
        });
        let log = handle_connection(&server, &engine, &SETTINGS);
        drop(server);
        let _ = writer.join();
        assert!(log.contains("longer than"), "{log}");
        assert!(engine.jobs.borrow().is_empty());
    }

    #[test]
    fn engine_failure_is_reported_with_the_text_length() {
        let engine = Fake::new(Mode::Fails);
        let req = b"{\"text\":\"hello\",\"out\":\"/tmp/a.wav\"}\n";
        let (reply, log) = exchange(&engine, req);
        assert_eq!(reply["ok"], false);
        assert_eq!(reply["error"], "synthesis failed");
        assert_eq!(log, "error text_chars=5 reason=\"synthesis failed\"");
    }

    #[test]
    fn engine_panic_does_not_end_the_server() {
        let engine = Fake::new(Mode::Panics);
        let req = b"{\"text\":\"hello\",\"out\":\"/tmp/a.wav\"}\n";
        let (reply, _) = exchange(&engine, req);
        assert_eq!(reply["ok"], false);
        // The same engine takes the next connection.
        let (again, _) = exchange(&engine, req);
        assert_eq!(again["ok"], false);
        assert_eq!(engine.jobs.borrow().len(), 2);
    }

    #[test]
    fn client_that_left_does_not_break_the_handler() {
        let engine = Fake::new(Mode::Fine);
        let (client, server) = UnixStream::pair().unwrap();
        (&client)
            .write_all(b"{\"text\":\"hi\",\"out\":\"/tmp/a.wav\"}\n")
            .unwrap();
        drop(client);
        let log = handle_connection(server, &engine, &SETTINGS);
        assert!(log.ends_with(" reply_unsent"), "{log}");
    }
}

#[cfg(test)]
mod cache_tests {
    use super::{
        accept_or_idle, parse_cache_entries, warm_texts, write_atomic, Cached, Engine, Job,
        Synthesized, MAX_CACHED_CHARS,
    };
    use std::cell::Cell;
    use std::os::unix::net::{UnixListener, UnixStream};
    use std::path::PathBuf;

    /// Writes "<call number>:<text>" as the audio, or fails when told to.
    #[derive(Default)]
    struct Counting {
        calls: Cell<u32>,
        fail: Cell<bool>,
        panics: Cell<bool>,
    }

    impl Engine for &Counting {
        fn synthesize(&self, job: &Job) -> Result<Synthesized, String> {
            self.calls.set(self.calls.get() + 1);
            assert!(!self.panics.get(), "told to panic");
            if self.fail.get() {
                return Err("synthesis failed".to_string());
            }
            let audio = format!("{}:{}", self.calls.get(), job.text);
            write_atomic(&job.out, |tmp| std::fs::write(tmp, &audio).is_ok())
                .map_err(|e| e.to_string())?;
            Ok(Synthesized {
                audio_s: f64::from(self.calls.get()),
                synth_s: 9.0,
            })
        }
    }

    struct Dir(PathBuf);

    impl Dir {
        fn new(name: &str) -> Self {
            let dir =
                std::env::temp_dir().join(format!("iris-tts-cache-{name}-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }

        fn job(&self, text: &str, speaker: i32, speed: f32) -> Job {
            Job {
                text: text.to_string(),
                out: self.0.join("out.wav"),
                speaker,
                speed,
            }
        }
    }

    impl Drop for Dir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// Ask for `text` and return the audio written for it, leaving no file behind.
    fn say<E: Engine>(cache: &Cached<E>, job: &Job) -> (String, Synthesized) {
        let made = cache.synthesize(job).unwrap();
        let audio = std::fs::read_to_string(&job.out).unwrap();
        std::fs::remove_file(&job.out).unwrap();
        (audio, made)
    }

    #[test]
    fn a_repeated_text_is_written_without_the_engine() {
        let (dir, engine) = (Dir::new("repeat"), Counting::default());
        let cache = Cached::new(&engine, 4);
        let job = dir.job("Paused.", 21, 1.0);
        assert_eq!(say(&cache, &job).0, "1:Paused.");
        let (audio, made) = say(&cache, &job);
        assert_eq!(audio, "1:Paused.");
        assert_eq!(engine.calls.get(), 1);
        assert_eq!(made.audio_s, 1.0);
        assert!(made.synth_s < 9.0, "the hit reports its own time");
    }

    #[test]
    fn text_speaker_and_speed_all_tell_replies_apart() {
        let (dir, engine) = (Dir::new("key"), Counting::default());
        let cache = Cached::new(&engine, 8);
        say(&cache, &dir.job("Paused.", 21, 1.0));
        say(&cache, &dir.job("Playing.", 21, 1.0));
        say(&cache, &dir.job("Paused.", 4, 1.0));
        say(&cache, &dir.job("Paused.", 21, 1.5));
        assert_eq!(engine.calls.get(), 4);
    }

    #[test]
    fn the_least_recently_used_reply_goes_first() {
        let (dir, engine) = (Dir::new("lru"), Counting::default());
        let cache = Cached::new(&engine, 2);
        for text in ["a", "b", "a", "c"] {
            say(&cache, &dir.job(text, 21, 1.0));
        }
        assert_eq!(say(&cache, &dir.job("a", 21, 1.0)).0, "1:a");
        assert_eq!(say(&cache, &dir.job("b", 21, 1.0)).0, "4:b");
    }

    #[test]
    fn off_and_long_texts_always_go_to_the_engine() {
        let (dir, engine) = (Dir::new("off"), Counting::default());
        let off = Cached::new(&engine, 0);
        say(&off, &dir.job("Paused.", 21, 1.0));
        say(&off, &dir.job("Paused.", 21, 1.0));
        assert_eq!(engine.calls.get(), 2);
        let on = Cached::new(&engine, 4);
        let long = "x".repeat(MAX_CACHED_CHARS + 1);
        say(&on, &dir.job(&long, 21, 1.0));
        say(&on, &dir.job(&long, 21, 1.0));
        assert_eq!(engine.calls.get(), 4);
    }

    #[test]
    fn a_failure_is_not_kept() {
        let (dir, engine) = (Dir::new("fail"), Counting::default());
        let cache = Cached::new(&engine, 4);
        let job = dir.job("Paused.", 21, 1.0);
        engine.fail.set(true);
        assert!(cache.synthesize(&job).is_err());
        engine.fail.set(false);
        assert_eq!(say(&cache, &job).0, "2:Paused.");
    }

    #[test]
    fn the_switch_is_off_unless_set_to_a_number_in_range() {
        assert_eq!(parse_cache_entries(None), Ok(0));
        assert_eq!(parse_cache_entries(Some("")), Ok(0));
        assert_eq!(parse_cache_entries(Some("64")), Ok(64));
        assert_eq!(parse_cache_entries(Some("256")), Ok(256));
        assert!(parse_cache_entries(Some("257")).is_err());
        assert!(parse_cache_entries(Some("on")).is_err());
    }

    /// Say two other sentences, then check that the first "Paused." is still the kept one.
    fn assert_outlives_two_others(cache: &Cached<&Counting>, dir: &Dir) {
        for text in ["a", "b"] {
            say(cache, &dir.job(text, 21, 1.0));
        }
        assert_eq!(say(cache, &dir.job("Paused.", 21, 1.0)).0, "1:Paused.");
    }

    #[test]
    fn a_warmed_reply_is_ready_and_outlives_the_others() {
        let (dir, engine) = (Dir::new("warm"), Counting::default());
        let cache = Cached::new(&engine, 1);
        cache.pin(&dir.job("Paused.", 21, 1.0)).unwrap();
        cache.pin(&dir.job("Paused.", 21, 1.0)).unwrap();
        assert_outlives_two_others(&cache, &dir);
        assert_eq!(say(&cache, &dir.job("b", 21, 1.0)).0, "3:b");
        let off = Cached::new(&engine, 0);
        off.pin(&dir.job("Muted.", 21, 1.0)).unwrap();
        assert_eq!(engine.calls.get(), 3);
    }

    #[test]
    fn a_reply_asked_for_before_its_warm_turn_is_still_pinned() {
        let (dir, engine) = (Dir::new("asked"), Counting::default());
        let cache = Cached::new(&engine, 1);
        say(&cache, &dir.job("Paused.", 21, 1.0));
        cache.pin(&dir.job("Paused.", 21, 1.0)).unwrap();
        assert_outlives_two_others(&cache, &dir);
        assert_eq!(engine.calls.get(), 3);
    }

    #[test]
    fn a_panic_while_warming_is_an_error() {
        let (dir, engine) = (Dir::new("panic"), Counting::default());
        let cache = Cached::new(&engine, 1);
        engine.panics.set(true);
        assert!(cache.pin(&dir.job("Paused.", 21, 1.0)).is_err());
        engine.panics.set(false);
        cache.pin(&dir.job("Paused.", 21, 1.0)).unwrap();
        assert_eq!(say(&cache, &dir.job("Paused.", 21, 1.0)).0, "2:Paused.");
    }

    #[test]
    fn warm_lists_skip_comments_blanks_and_long_lines() {
        let long = "x".repeat(MAX_CACHED_CHARS + 1);
        let list = format!("# fixed\n\n  Paused.  \n{long}\nMuted.\n");
        assert_eq!(warm_texts(&list), ["Paused.", "Muted."]);
    }

    #[test]
    fn a_waiting_client_is_served_before_more_background_work() {
        let dir = Dir::new("idle");
        let path = dir.0.join("s");
        let _ = std::fs::remove_file(&path);
        let listener = UnixListener::bind(&path).unwrap();
        let mut done = 0;
        let mut client = None;
        accept_or_idle(&listener, &mut || {
            done += 1;
            if done == 2 {
                client = Some(UnixStream::connect(&path).unwrap());
            }
            done < 100
        })
        .unwrap();
        assert_eq!(done, 2);
    }

    #[test]
    fn with_no_work_left_it_waits_for_a_client() {
        let dir = Dir::new("block");
        let path = dir.0.join("s");
        let _ = std::fs::remove_file(&path);
        let listener = UnixListener::bind(&path).unwrap();
        let late = path.clone();
        let client = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(50));
            UnixStream::connect(late).unwrap()
        });
        accept_or_idle(&listener, &mut || false).unwrap();
        client.join().unwrap();
    }
}
