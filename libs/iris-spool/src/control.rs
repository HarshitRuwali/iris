//! The control files of the spool directory, read the way the Python relay reads them.
//!
//! Every function here only reads: it never creates, renames or deletes a file. The Python relay
//! deletes a control file it finds stale or bad (`remove_control_file`); that step is left out
//! on purpose, and the result says what the relay would have found ([`Call::Off`] with the
//! reason, [`Duck::Ignored`]).
//!
//! | File | Written by | Read as |
//! |---|---|---|
//! | `.arm`, `.follow`, `.pending`, `.call-wake` | relay or listener | present or not ([`present`]) |
//! | `.duck` | listener | a whole number from 0 to 100 ([`read_duck`]) |
//! | `.call` | relay | the unix time at which call mode ends ([`read_call`]) |
//! | `.mic-silent` | listener | one word, `unmuted` or `silent` ([`read_mic_silent`]) |
//! | `.mic-state` | listener | json, the microphone's state and since when ([`read_mic_state`]); kept, never deleted |

use iris_core::text::{is_space, trim};
use std::io;
use std::path::Path;

/// Whether the control file `path` exists, following a symbolic link as Python's `exists()`
/// does. The relay and the listener only ever look for these files, never at what is in them.
pub fn present(path: &Path) -> bool {
    path.exists()
}

/// What reading a small control file came to.
enum Text {
    /// There is no such file.
    Missing,
    /// The file exists and cannot be read as UTF-8 text (an I/O error, a directory, bad bytes).
    Unreadable,
    /// The content.
    Content(String),
}

/// `Path.read_text()`: a missing file and a file that cannot be read are told apart, the way
/// the relay's `except FileNotFoundError` / `except (OSError, ValueError)` do.
fn read_text(path: &Path) -> Text {
    match std::fs::read(path) {
        Ok(bytes) => String::from_utf8(bytes).map_or(Text::Unreadable, Text::Content),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Text::Missing,
        Err(_) => Text::Unreadable,
    }
}

/// Python's `float(text.strip())` for the text of a control file (the relay's `call_until` reads
/// `.call` so), or `None` when Python would raise.
///
/// `strip()` takes off the white space of `str.isspace()`, U+001C to U+001F included, which
/// `float()` alone would refuse. Python accepts an underscore between two digits (`1_000`), and
/// the words `inf`, `infinity` and `nan` in any case with an optional sign. Digits outside ASCII
/// (Python reads Arabic-Indic digits too) are not accepted here.
pub fn python_float(text: &str) -> Option<f64> {
    let text = trim(text);
    if text.is_empty() {
        return None;
    }
    let cleaned: String = if text.contains('_') {
        let chars: Vec<char> = text.chars().collect();
        for (i, c) in chars.iter().enumerate() {
            let digit = |at: Option<usize>| {
                at.and_then(|j| chars.get(j))
                    .is_some_and(|d| d.is_ascii_digit())
            };
            if *c == '_' && !(digit(i.checked_sub(1)) && digit(Some(i + 1))) {
                return None;
            }
        }
        chars.into_iter().filter(|c| *c != '_').collect()
    } else {
        text.to_string()
    };
    // Rust also takes "+inf" and "-nan" and the like; Python's float() takes the same words.
    cleaned.parse::<f64>().ok()
}

/// The end of call mode from the content of `.call`, or `None` when call mode is off: no
/// content, no finite number on it, or a time that is not after `now` (the relay's `call_until`).
pub fn call_until(raw: &str, now: f64) -> Option<f64> {
    python_float(raw).filter(|until| until.is_finite() && *until > now)
}

/// Why call mode is off, when `.call` is there and says so.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CallOff {
    /// The file holds a time that is not in the future. The relay deletes it.
    Stale,
    /// The file holds no finite number. The relay deletes it.
    Bad,
    /// The file cannot be read at all. The relay counts that as off and deletes it.
    Unreadable,
}

/// The state of `.call` at one moment.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Call {
    /// No `.call`: call mode is off.
    Absent,
    /// Call mode is on until this unix time (seconds).
    On(f64),
    /// The file is there and call mode is off.
    Off(CallOff),
}

impl Call {
    /// When call mode ends, `None` when it is off.
    pub fn until(self) -> Option<f64> {
        match self {
            Call::On(until) => Some(until),
            Call::Absent | Call::Off(_) => None,
        }
    }
}

/// Read `.call` as of `now` (unix seconds).
pub fn read_call(path: &Path, now: f64) -> Call {
    match read_text(path) {
        Text::Missing => Call::Absent,
        Text::Unreadable => Call::Off(CallOff::Unreadable),
        Text::Content(raw) => match call_until(&raw, now) {
            Some(until) => Call::On(until),
            None => match python_float(&raw) {
                Some(until) if until.is_finite() => Call::Off(CallOff::Stale),
                _ => Call::Off(CallOff::Bad),
            },
        },
    }
}

/// Why a `.duck` is not used.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DuckProblem {
    /// The file cannot be read.
    Unreadable,
    /// It holds anything but a whole number from 0 to 100.
    NotAPercent,
}

/// The state of `.duck`: the volume, in percent, the listener ducked the music from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Duck {
    /// No file.
    Absent,
    /// The volume to restore.
    Percent(u8),
    /// The relay ignores the file (and deletes it).
    Ignored(DuckProblem),
}

/// Read `.duck` (`read_duck` of the relay): the whole content, white space aside, is one to
/// three digits and not above 100. A non-ASCII digit counts as not a percent here.
pub fn read_duck(path: &Path) -> Duck {
    match read_text(path) {
        Text::Missing => Duck::Absent,
        Text::Unreadable => Duck::Ignored(DuckProblem::Unreadable),
        Text::Content(raw) => {
            let digits = raw.trim_matches(is_space);
            let ok = (1..=3).contains(&digits.len()) && digits.bytes().all(|b| b.is_ascii_digit());
            match digits.parse::<u8>() {
                Ok(percent) if ok && percent <= 100 => Duck::Percent(percent),
                _ => Duck::Ignored(DuckProblem::NotAPercent),
            }
        }
    }
}

/// The state of `.mic-silent`: one word the listener wrote when the microphone went quiet.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MicSilent {
    /// No file.
    Absent,
    /// `unmuted`: the listener ran its unmute command and it worked.
    Unmuted,
    /// `silent`: it did not, or was not told to.
    Silent,
    /// Any other word. The relay logs it and ignores it.
    Unknown,
    /// The file cannot be read (a directory of that name, bad bytes).
    Unreadable,
}

/// Read `.mic-silent`: the word, stripped and lower-cased, as `check_mic` reads it.
pub fn read_mic_silent(path: &Path) -> MicSilent {
    match read_text(path) {
        Text::Missing => MicSilent::Absent,
        Text::Unreadable => MicSilent::Unreadable,
        Text::Content(raw) => match trim(&raw).to_lowercase().as_str() {
            "unmuted" => MicSilent::Unmuted,
            "silent" => MicSilent::Silent,
            _ => MicSilent::Unknown,
        },
    }
}

/// Whether the microphone delivers sound, as `.mic-state` says.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MicLevel {
    /// Digital silence for `MIC_SILENT_S`: muted or dead.
    Silent,
    /// Sound has been heard.
    Ok,
}

/// What the listener's unmute command did about a silent microphone.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unmute {
    /// `MIC_UNMUTE_CMD` ran and exited 0.
    Ran,
    /// `MIC_UNMUTE_CMD` ran and failed, timed out or could not start.
    Failed,
    /// No command is set, or it has not ended yet.
    None,
}

/// The durable state of the microphone, `.mic-state`: written by the listener on each change
/// (never per audio chunk), so any program can tell that the microphone has been silent and
/// since when. Unlike `.mic-silent` nothing consumes it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MicState {
    /// Silent or ok.
    pub level: MicLevel,
    /// Unix seconds at which this state began: for `Silent` the start of the digital silence,
    /// for `Ok` the moment sound came back (or was first heard after the listener started).
    pub since: u64,
    /// For `Silent` only: what the unmute command did. Always `None` for `Ok`.
    pub unmute: Option<Unmute>,
}

impl MicState {
    /// The json the listener writes: `{"state": "silent", "since": 1, "unmute": "none"}` or
    /// `{"state": "ok", "since": 1}`.
    pub fn to_json(&self) -> String {
        let since = self.since;
        match self.level {
            MicLevel::Ok => format!("{{\"state\": \"ok\", \"since\": {since}}}\n"),
            MicLevel::Silent => {
                let word = match self.unmute.unwrap_or(Unmute::None) {
                    Unmute::Ran => "ran",
                    Unmute::Failed => "failed",
                    Unmute::None => "none",
                };
                format!("{{\"state\": \"silent\", \"since\": {since}, \"unmute\": \"{word}\"}}\n")
            }
        }
    }
}

/// Read `.mic-state`. `None` for a missing file, an unreadable one, text that is not a json
/// object, an unknown `state` or a `since` that is not a non-negative number. An unknown or
/// absent `unmute` is left out (`None` inside the state).
pub fn read_mic_state(path: &Path) -> Option<MicState> {
    let Text::Content(raw) = read_text(path) else {
        return None;
    };
    let value: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let level = match value.get("state")?.as_str()? {
        "silent" => MicLevel::Silent,
        "ok" => MicLevel::Ok,
        _ => return None,
    };
    let since = value.get("since")?;
    let since = since
        .as_u64()
        .or_else(|| since.as_f64().filter(|f| *f >= 0.0).map(|f| f as u64))?;
    let unmute = match (level, value.get("unmute").and_then(|u| u.as_str())) {
        (MicLevel::Silent, Some("ran")) => Some(Unmute::Ran),
        (MicLevel::Silent, Some("failed")) => Some(Unmute::Failed),
        (MicLevel::Silent, Some("none")) => Some(Unmute::None),
        _ => None,
    };
    Some(MicState {
        level,
        since,
        unmute,
    })
}

/// The control files of one spool directory at one moment.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Controls {
    /// `.arm`: the relay put a yes/no question and the listener has not taken the file yet.
    pub arm: bool,
    /// `.follow`: a reply was spoken to the end and the listener has not taken the file yet.
    pub follow: bool,
    /// `.pending`: a wake or follow request is in flight.
    pub pending: bool,
    /// `.duck`.
    pub duck: Duck,
    /// `.call`, as of the moment the files were read.
    pub call: Call,
    /// `.call-wake`: the listener dropped a wake that said her name during call mode.
    pub call_wake: bool,
    /// `.mic-silent`.
    pub mic_silent: MicSilent,
}

impl Controls {
    /// Read every control file of the spool directory `spool`, with `now` (unix seconds) for
    /// call mode.
    pub fn read(spool: &Path, now: f64) -> Controls {
        Controls {
            arm: present(&spool.join(".arm")),
            follow: present(&spool.join(".follow")),
            pending: present(&spool.join(".pending")),
            duck: read_duck(&spool.join(".duck")),
            call: read_call(&spool.join(".call"), now),
            call_wake: present(&spool.join(".call-wake")),
            mic_silent: read_mic_silent(&spool.join(".mic-silent")),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    fn file(dir: &Scratch, name: &str, content: &[u8]) -> std::path::PathBuf {
        let path = dir.join(name);
        std::fs::write(&path, content).unwrap();
        path
    }

    #[test]
    fn python_float_reads_what_float_reads() {
        for (text, want) in [
            ("1700000000", Some(1_700_000_000.0)),
            ("  1700000000\n", Some(1_700_000_000.0)),
            ("1700000000.5", Some(1_700_000_000.5)),
            ("1e3", Some(1000.0)),
            ("+5", Some(5.0)),
            (".5", Some(0.5)),
            ("5.", Some(5.0)),
            ("1_000", Some(1000.0)),
            ("1_0.5_5", Some(10.55)),
            ("\u{a0}7\u{2003}", Some(7.0)),
            ("", None),
            ("   ", None),
            ("abc", None),
            ("1__0", None),
            ("_1", None),
            ("1_", None),
            ("1_.5", None),
            ("1_e5", None),
            ("0x10", None),
            ("1 2", None),
            ("1,5", None),
        ] {
            assert_eq!(python_float(text), want, "{text:?}");
        }
        assert!(python_float("inf").is_some_and(f64::is_infinite));
        assert!(python_float("-Infinity").is_some_and(f64::is_infinite));
        assert!(python_float("NaN").is_some_and(f64::is_nan));
    }

    #[test]
    fn call_mode_is_on_only_for_a_finite_time_in_the_future() {
        let now = 1_000.0;
        for (raw, want) in [
            ("1500", Some(1500.0)),
            ("1500\n", Some(1500.0)),
            ("1500.25", Some(1500.25)),
            ("1000", None),
            ("999", None),
            ("-5", None),
            ("inf", None),
            ("nan", None),
            ("", None),
            ("soon", None),
        ] {
            assert_eq!(call_until(raw, now), want, "{raw:?}");
        }
    }

    #[test]
    fn a_call_file_is_on_stale_bad_unreadable_or_absent() {
        let dir = Scratch::new("spool-call").unwrap();
        let call = dir.join(".call");
        assert_eq!(read_call(&call, 1000.0), Call::Absent);
        file(&dir, ".call", b"1500\n");
        assert_eq!(read_call(&call, 1000.0), Call::On(1500.0));
        assert_eq!(read_call(&call, 1000.0).until(), Some(1500.0));
        assert_eq!(read_call(&call, 1600.0), Call::Off(CallOff::Stale));
        assert_eq!(read_call(&call, 1600.0).until(), None);
        file(&dir, ".call", b"soon");
        assert_eq!(read_call(&call, 1000.0), Call::Off(CallOff::Bad));
        file(&dir, ".call", b"inf");
        assert_eq!(read_call(&call, 1000.0), Call::Off(CallOff::Bad));
        file(&dir, ".call", b"");
        assert_eq!(read_call(&call, 1000.0), Call::Off(CallOff::Bad));
        file(&dir, ".call", b"\xff\xfe");
        assert_eq!(read_call(&call, 1000.0), Call::Off(CallOff::Unreadable));
        std::fs::remove_file(&call).unwrap();
        std::fs::create_dir(&call).unwrap();
        assert_eq!(read_call(&call, 1000.0), Call::Off(CallOff::Unreadable));
    }

    #[test]
    fn a_duck_file_is_a_percent_or_ignored() {
        let dir = Scratch::new("spool-duck").unwrap();
        let duck = dir.join(".duck");
        assert_eq!(read_duck(&duck), Duck::Absent);
        for (content, want) in [
            ("40", Duck::Percent(40)),
            (" 40\n", Duck::Percent(40)),
            ("0", Duck::Percent(0)),
            ("100", Duck::Percent(100)),
            ("007", Duck::Percent(7)),
            ("101", Duck::Ignored(DuckProblem::NotAPercent)),
            ("1000", Duck::Ignored(DuckProblem::NotAPercent)),
            ("-5", Duck::Ignored(DuckProblem::NotAPercent)),
            ("4.5", Duck::Ignored(DuckProblem::NotAPercent)),
            ("forty", Duck::Ignored(DuckProblem::NotAPercent)),
            ("", Duck::Ignored(DuckProblem::NotAPercent)),
            ("4 0", Duck::Ignored(DuckProblem::NotAPercent)),
        ] {
            file(&dir, ".duck", content.as_bytes());
            assert_eq!(read_duck(&duck), want, "{content:?}");
        }
        file(&dir, ".duck", b"\xff");
        assert_eq!(read_duck(&duck), Duck::Ignored(DuckProblem::Unreadable));
    }

    #[test]
    fn the_mic_notice_is_one_known_word() {
        let dir = Scratch::new("spool-mic").unwrap();
        let mic = dir.join(".mic-silent");
        assert_eq!(read_mic_silent(&mic), MicSilent::Absent);
        for (content, want) in [
            ("unmuted\n", MicSilent::Unmuted),
            ("  SILENT ", MicSilent::Silent),
            ("Unmuted", MicSilent::Unmuted),
            ("quiet", MicSilent::Unknown),
            ("", MicSilent::Unknown),
        ] {
            file(&dir, ".mic-silent", content.as_bytes());
            assert_eq!(read_mic_silent(&mic), want, "{content:?}");
        }
        file(&dir, ".mic-silent", b"\xff");
        assert_eq!(read_mic_silent(&mic), MicSilent::Unreadable);
        std::fs::remove_file(&mic).unwrap();
        std::fs::create_dir(&mic).unwrap();
        assert_eq!(read_mic_silent(&mic), MicSilent::Unreadable);
    }

    #[test]
    fn the_mic_state_is_read_tolerantly() {
        let dir = Scratch::new("spool-mic-state").unwrap();
        let path = dir.join(".mic-state");
        assert_eq!(read_mic_state(&path), None, "missing file");
        let silent = |unmute| {
            Some(MicState {
                level: MicLevel::Silent,
                since: 1700000000,
                unmute,
            })
        };
        let ok = Some(MicState {
            level: MicLevel::Ok,
            since: 5,
            unmute: None,
        });
        for (content, want) in [
            (
                r#"{"state": "silent", "since": 1700000000, "unmute": "ran"}"#,
                silent(Some(Unmute::Ran)),
            ),
            (
                r#"{"state":"silent","since":1700000000,"unmute":"failed"}"#,
                silent(Some(Unmute::Failed)),
            ),
            (
                r#"{"state": "silent", "since": 1700000000.9, "unmute": "none"}"#,
                silent(Some(Unmute::None)),
            ),
            (r#"{"state": "silent", "since": 1700000000}"#, silent(None)),
            (
                r#"{"state": "silent", "since": 1700000000, "unmute": "bogus"}"#,
                silent(None),
            ),
            (r#"{"state": "ok", "since": 5, "extra": true}"#, ok),
            (r#"{"state": "muted", "since": 5}"#, None),
            (r#"{"state": "ok"}"#, None),
            (r#"{"state": "ok", "since": -3}"#, None),
            (r#"{"state": "ok", "since": "5"}"#, None),
            (r#"{"state": 1, "since": 5}"#, None),
            (r#"["ok"]"#, None),
            (r#"{"state": "ok", "since": 5"#, None),
            ("", None),
            ("silent\n", None),
        ] {
            file(&dir, ".mic-state", content.as_bytes());
            assert_eq!(read_mic_state(&path), want, "{content:?}");
        }
        file(&dir, ".mic-state", b"\xff");
        assert_eq!(read_mic_state(&path), None);
        std::fs::remove_file(&path).unwrap();
        std::fs::create_dir(&path).unwrap();
        assert_eq!(read_mic_state(&path), None);
    }

    #[test]
    fn what_the_listener_writes_is_what_the_reader_reads() {
        let dir = Scratch::new("spool-mic-roundtrip").unwrap();
        let path = dir.join(".mic-state");
        let state = |level, since, unmute| MicState {
            level,
            since,
            unmute,
        };
        for s in [
            state(MicLevel::Ok, 1700000123, None),
            state(MicLevel::Silent, 42, Some(Unmute::None)),
            state(MicLevel::Silent, 42, Some(Unmute::Ran)),
            state(MicLevel::Silent, 0, Some(Unmute::Failed)),
        ] {
            file(&dir, ".mic-state", s.to_json().as_bytes());
            assert_eq!(read_mic_state(&path), Some(s), "{}", s.to_json());
        }
        assert_eq!(
            state(MicLevel::Ok, 7, Some(Unmute::Ran)).to_json(),
            "{\"state\": \"ok\", \"since\": 7}\n",
            "an ok state carries no unmute"
        );
    }

    #[test]
    fn the_snapshot_reads_every_file_and_changes_nothing() {
        let dir = Scratch::new("spool-controls").unwrap();
        let empty = Controls::read(dir.path(), 1000.0);
        assert_eq!(
            empty,
            Controls {
                arm: false,
                follow: false,
                pending: false,
                duck: Duck::Absent,
                call: Call::Absent,
                call_wake: false,
                mic_silent: MicSilent::Absent,
            }
        );
        for name in [".arm", ".follow", ".pending", ".call-wake"] {
            file(&dir, name, b"");
        }
        file(&dir, ".duck", b"55");
        file(&dir, ".call", b"2000");
        file(&dir, ".mic-silent", b"silent");
        let before = dir.names();
        let seen = Controls::read(dir.path(), 1000.0);
        assert!(seen.arm && seen.follow && seen.pending && seen.call_wake);
        assert_eq!(seen.duck, Duck::Percent(55));
        assert_eq!(seen.call, Call::On(2000.0));
        assert_eq!(seen.mic_silent, MicSilent::Silent);
        assert_eq!(dir.names(), before, "reading deleted or made a file");
        assert_eq!(std::fs::read(dir.join(".call")).unwrap(), b"2000");
    }
}
