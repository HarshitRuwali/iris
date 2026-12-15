//! The settings the shadow models, read the way the Python relay reads them.
//!
//! Every value comes from the environment through [`iris_core::paths::Env`], never from
//! `std::env` directly, so a test passes the variables it wants. A variable the relay reads with
//! `env_int` (a positive whole number, else its default) is read the same way here. The
//! environment can be topped up from an env file ([`process_env`]): a name the process already
//! has is never replaced by the file, which is how the relay's unit behaves (its
//! `EnvironmentFile=` fills in what the unit itself does not set).
//!
//! | Variable | Default | Used for |
//! |---|---|---|
//! | `IRIS_DATA_DIR` | `~/.local/share/iris` | where `voice-spool/` and `voice-notes/` are |
//! | `IRIS_VOICEPRINT_SOCKET` | (a socket) | `off` turns the gate off: it is then never judged |
//! | `IRIS_VOICEPRINT_NAME` | on | `0` turns the name rule off |
//! | `IRIS_VOICEPRINT_BUSY` | `3` | a wake's `busy` count from which the room is busy |
//! | `IRIS_VOICEPRINT_HOLD_S` | `600` | how long the room stays busy |
//! | `IRIS_CALL_MAX_MIN` | `30` | minutes call mode lasts when none was said |
//! | `IRIS_FOLLOW_CHAIN` | `2` | follow-ups answered in a row before a model reply stops reopening the window |
//! | `IRIS_QUESTION_CHAIN` | `4` | replies in a row that ended in a question and still reopen the window then |
//! | `IRIS_CONTEXT_S` | `120` | seconds the focus lasts |
//! | `IRIS_MUSIC_CONTEXT_S` | `900` | seconds a music command keeps the music context open |
//! | `IRIS_LAMP_STATE` | `~/.local/share/iris/lamp-state.json` | the lamp's last commanded state |
//! | `IRIS_FAST`, `IRIS_FAST_URL` | on | whether the fast tier takes a request |
//! | `XDG_STATE_HOME` | `~/.local/state` | where the shadow keeps its own state |
//!
//! The learned aliases come from [`iris_intents::LearnedAliases::standard`], which reads
//! `aliases.learned.json` in the data directory.

use iris_core::envfile::{EnvFile, ReadError};
use iris_core::paths::{self, Env, PathError};
use iris_core::text::trim;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};

/// The folder of the shadow's own state, inside `$XDG_STATE_HOME`.
pub const STATE_FOLDER: &str = "iris-relay-shadow";

/// Every variable the settings read besides `HOME`, which the path rules of `iris-core` need. The
/// runbook names each one, and a test keeps this list and the code in step.
pub const VARIABLES: &[&str] = &[
    "IRIS_DATA_DIR",
    "XDG_STATE_HOME",
    "IRIS_LAMP_STATE",
    "IRIS_VOICEPRINT_SOCKET",
    "IRIS_VOICEPRINT_NAME",
    "IRIS_VOICEPRINT_BUSY",
    "IRIS_VOICEPRINT_HOLD_S",
    "IRIS_CALL_MAX_MIN",
    "IRIS_FOLLOW_CHAIN",
    "IRIS_QUESTION_CHAIN",
    "IRIS_CONTEXT_S",
    "IRIS_MUSIC_CONTEXT_S",
    "IRIS_FAST",
    "IRIS_FAST_URL",
];

/// What the shadow models of the relay's configuration.
#[derive(Clone, Debug, PartialEq)]
pub struct Settings {
    /// The data directory.
    pub data_dir: PathBuf,
    /// `voice-spool/` of the data directory: the control files are here.
    pub spool_dir: PathBuf,
    /// `voice-notes/` of the data directory: the sessions the relay took are kept here.
    pub notes_dir: PathBuf,
    /// The lamp daemon's state file.
    pub lamp_state: PathBuf,
    /// The shadow's own state directory, outside the data directory.
    pub state_dir: PathBuf,
    /// `IRIS_VOICEPRINT_SOCKET=off`: the gate never judges.
    pub voiceprint_off: bool,
    /// The gate's name rule is on.
    pub voiceprint_name: bool,
    /// A wake's `busy` count from which the room is busy.
    pub voiceprint_busy: u64,
    /// Seconds the room stays busy.
    pub voiceprint_hold_s: u64,
    /// Minutes call mode lasts when none was said.
    pub call_default_min: u64,
    /// Follow-ups answered in a row after which a model reply no longer reopens the window.
    pub follow_chain: u64,
    /// Replies in a row that ended in a question and still reopen the window past that limit.
    pub question_chain: u64,
    /// Seconds the focus lasts.
    pub context_s: u64,
    /// Seconds a music command of a wake or follow session keeps the music context open.
    pub music_context_s: u64,
    /// Whether the fast tier is on (it may still be off for a while after a failure, which the
    /// shadow cannot see).
    pub fast_on: bool,
}

/// Why the settings could not be made.
#[derive(Debug, PartialEq, Eq)]
pub enum SettingsError {
    /// A directory needs `HOME` or the user id and it is not known.
    Paths(PathError),
    /// The shadow's state directory is inside the data directory, where it could write among the
    /// spool and the kept sessions.
    StateInsideData(PathBuf),
}

impl fmt::Display for SettingsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SettingsError::Paths(e) => write!(f, "{e}"),
            SettingsError::StateInsideData(dir) => write!(
                f,
                "the state directory {} is inside the data directory; refusing to start \
                 (set XDG_STATE_HOME elsewhere)",
                dir.display()
            ),
        }
    }
}

impl std::error::Error for SettingsError {}

impl From<PathError> for SettingsError {
    fn from(e: PathError) -> Self {
        SettingsError::Paths(e)
    }
}

/// Python's `int(text)` for an environment value, or `None` when Python would raise: white space
/// is stripped, one sign is allowed, and an underscore between two digits is ignored. A number
/// too large for 64 bits is the largest one.
pub fn python_int(text: &str) -> Option<i64> {
    let text = trim(text);
    let (negative, digits) = match (text.strip_prefix('-'), text.strip_prefix('+')) {
        (Some(rest), _) => (true, rest),
        (None, Some(rest)) => (false, rest),
        (None, None) => (false, text),
    };
    let bytes = digits.as_bytes();
    let (Some(first), Some(last)) = (bytes.first(), bytes.last()) else {
        return None;
    };
    if !first.is_ascii_digit() || !last.is_ascii_digit() {
        return None;
    }
    let mut value: i64 = 0;
    let mut previous_underscore = false;
    for &b in bytes {
        match b {
            b'0'..=b'9' => {
                previous_underscore = false;
                value = value.saturating_mul(10).saturating_add(i64::from(b - b'0'));
            }
            b'_' if !previous_underscore => previous_underscore = true,
            _ => return None,
        }
    }
    Some(if negative { -value } else { value })
}

/// The relay's `env_int`: the positive whole number in `name`, else `default`.
fn env_int(env: &Env, name: &str, default: u64) -> u64 {
    env.get(name)
        .and_then(OsStr::to_str)
        .and_then(python_int)
        .and_then(|v| u64::try_from(v).ok())
        .filter(|v| *v > 0)
        .unwrap_or(default)
}

/// The relay's `call_default_min`: ASCII digits only (no sign, no space inside), from 1 to 1440,
/// else 30.
fn call_default_min(env: &Env) -> u64 {
    const DEFAULT: u64 = 30;
    let Some(raw) = env.get_raw("IRIS_CALL_MAX_MIN").and_then(OsStr::to_str) else {
        return DEFAULT;
    };
    let text = trim(raw);
    if !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit()) {
        if let Ok(minutes) = text.parse::<u64>() {
            if (1..=1440).contains(&minutes) {
                return minutes;
            }
        }
    }
    DEFAULT
}

/// `path` with a leading `~` or `~/` replaced by the home directory, as `Path.expanduser()`.
fn expand(raw: &OsStr, env: &Env) -> Result<PathBuf, PathError> {
    let bytes = raw.as_bytes();
    if bytes == b"~" {
        return paths::home_dir(env);
    }
    match bytes.strip_prefix(b"~/") {
        Some(rest) => Ok(paths::home_dir(env)?.join(OsString::from_vec(rest.to_vec()))),
        None => Ok(PathBuf::from(raw)),
    }
}

/// The fast tier is on unless `IRIS_FAST=0`, or `IRIS_FAST_URL` is set to nothing.
fn fast_on(env: &Env) -> bool {
    if env.get("IRIS_FAST") == Some(OsStr::new("0")) {
        return false;
    }
    env.get_raw("IRIS_FAST_URL")
        .is_none_or(|url| !url.is_empty())
}

/// The shadow's state directory: `$XDG_STATE_HOME/iris-relay-shadow`, or
/// `~/.local/state/iris-relay-shadow` when that variable is unset or not an absolute path.
fn state_dir(env: &Env) -> Result<PathBuf, PathError> {
    let base = match env.get("XDG_STATE_HOME").map(Path::new) {
        Some(dir) if dir.is_absolute() => dir.to_path_buf(),
        _ => paths::home_dir(env)?.join(".local").join("state"),
    };
    Ok(base.join(STATE_FOLDER))
}

/// `path` with its links resolved, read from the file system; `None` when it does not exist.
fn read_canonical(path: &Path) -> Option<PathBuf> {
    path.canonicalize().ok()
}

/// Whether `inner` is `outer` or below it, by name, and again after resolving links when both
/// exist.
fn is_inside(inner: &Path, outer: &Path) -> bool {
    if inner.starts_with(outer) {
        return true;
    }
    match (read_canonical(inner), read_canonical(outer)) {
        (Some(a), Some(b)) => a.starts_with(b),
        _ => false,
    }
}

impl Settings {
    /// The settings of `env`.
    pub fn from_env(env: &Env) -> Result<Settings, SettingsError> {
        let data_dir = paths::data_dir(env)?;
        let state_dir = state_dir(env)?;
        if is_inside(&state_dir, &data_dir) {
            return Err(SettingsError::StateInsideData(state_dir));
        }
        let lamp_state = match env.get("IRIS_LAMP_STATE") {
            Some(raw) => expand(raw, env)?,
            None => paths::home_dir(env)?
                .join(".local")
                .join("share")
                .join("iris")
                .join("lamp-state.json"),
        };
        Ok(Settings {
            spool_dir: data_dir.join("voice-spool"),
            notes_dir: data_dir.join("voice-notes"),
            data_dir,
            lamp_state,
            state_dir,
            voiceprint_off: env.get("IRIS_VOICEPRINT_SOCKET") == Some(OsStr::new("off")),
            voiceprint_name: env.get("IRIS_VOICEPRINT_NAME") != Some(OsStr::new("0")),
            voiceprint_busy: env_int(env, "IRIS_VOICEPRINT_BUSY", 3),
            voiceprint_hold_s: env_int(env, "IRIS_VOICEPRINT_HOLD_S", 600),
            call_default_min: call_default_min(env),
            follow_chain: env_int(env, "IRIS_FOLLOW_CHAIN", 2),
            question_chain: env_int(env, "IRIS_QUESTION_CHAIN", 4),
            context_s: env_int(env, "IRIS_CONTEXT_S", 120),
            music_context_s: env_int(env, "IRIS_MUSIC_CONTEXT_S", 900),
            fast_on: fast_on(env),
        })
    }
}

/// The environment of this process, topped up from the env file `file` for every name the process
/// does not set. The file's values are used and never printed.
pub fn process_env(file: Option<&Path>) -> Result<Env, ReadError> {
    let base = Env::process();
    let Some(path) = file else {
        return Ok(base);
    };
    let filled = EnvFile::read(path)?;
    let mut pairs: Vec<(OsString, OsString)> = std::env::vars_os().collect();
    for key in filled.keys() {
        if base.get_raw(key).is_some() || pairs.iter().any(|(k, _)| k == OsStr::new(key)) {
            continue;
        }
        if let Some(value) = filled.get(key) {
            pairs.push((OsString::from(key), OsString::from(value.expose())));
        }
    }
    Ok(Env::from_pairs(pairs, base.uid()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env(pairs: &[(&str, &str)]) -> Env {
        let mut all = vec![("HOME", "/home/u")];
        all.extend_from_slice(pairs);
        Env::from_pairs(all, Some(1000))
    }

    fn settings(pairs: &[(&str, &str)]) -> Settings {
        Settings::from_env(&env(pairs)).expect("settings")
    }

    #[test]
    fn the_list_of_variables_is_what_the_code_reads() {
        let source = include_str!("settings.rs");
        let code = source.split("#[cfg(test)]").next().unwrap_or_default();
        // every IRIS_ or XDG_ name quoted in the code is in the list, outside the list itself
        let body = code.split("pub const VARIABLES").nth(1).unwrap_or_default();
        let after_list = body.split("];").nth(1).unwrap_or_default();
        let mut quoted: Vec<&str> = after_list
            .split('"')
            .skip(1)
            .step_by(2)
            .filter(|w| w.starts_with("IRIS_") || w.starts_with("XDG_"))
            .collect();
        quoted.sort_unstable();
        quoted.dedup();
        for name in &quoted {
            assert!(VARIABLES.contains(name), "{name} is read but not listed");
        }
        // the data directory is read by the path rules of iris-core, which hold the name
        for name in VARIABLES.iter().filter(|name| **name != "IRIS_DATA_DIR") {
            assert!(quoted.contains(name), "{name} is listed but never read");
        }
    }

    #[test]
    fn the_defaults_are_the_relays() {
        let s = settings(&[]);
        assert_eq!(s.data_dir, Path::new("/home/u/.local/share/iris"));
        assert_eq!(
            s.spool_dir,
            Path::new("/home/u/.local/share/iris/voice-spool")
        );
        assert_eq!(
            s.notes_dir,
            Path::new("/home/u/.local/share/iris/voice-notes")
        );
        assert_eq!(
            s.lamp_state,
            Path::new("/home/u/.local/share/iris/lamp-state.json")
        );
        assert_eq!(
            s.state_dir,
            Path::new("/home/u/.local/state/iris-relay-shadow")
        );
        assert!(!s.voiceprint_off && s.voiceprint_name && s.fast_on);
        assert_eq!(
            (
                s.voiceprint_busy,
                s.voiceprint_hold_s,
                s.call_default_min,
                s.follow_chain,
                s.question_chain,
                s.context_s
            ),
            (3, 600, 30, 2, 4, 120)
        );
        assert_eq!(s.music_context_s, 900);
    }

    #[test]
    fn python_int_reads_what_int_reads() {
        for (text, want) in [
            ("5", Some(5)),
            (" 5 ", Some(5)),
            ("+5", Some(5)),
            ("-5", Some(-5)),
            ("1_0", Some(10)),
            ("007", Some(7)),
            ("99999999999999999999999", Some(i64::MAX)),
            ("", None),
            ("-", None),
            ("5.0", None),
            ("1__0", None),
            ("_1", None),
            ("1_", None),
            ("five", None),
            ("0x10", None),
            ("1 0", None),
        ] {
            assert_eq!(python_int(text), want, "{text:?}");
        }
    }

    #[test]
    fn a_positive_number_wins_and_anything_else_is_the_default() {
        for (value, want) in [
            ("5", 5),
            ("1_0", 10),
            ("0", 3),
            ("-4", 3),
            ("many", 3),
            ("", 3),
            ("2.5", 3),
        ] {
            assert_eq!(
                settings(&[("IRIS_VOICEPRINT_BUSY", value)]).voiceprint_busy,
                want,
                "{value:?}"
            );
        }
    }

    #[test]
    fn call_minutes_are_ascii_digits_from_one_to_a_day() {
        for (value, want) in [
            ("45", 45),
            ("045", 45),
            (" 45 ", 45),
            ("1440", 1440),
            ("1441", 30),
            ("0", 30),
            ("-5", 30),
            ("+5", 30),
            ("4_5", 30),
            ("", 30),
            ("soon", 30),
        ] {
            assert_eq!(
                settings(&[("IRIS_CALL_MAX_MIN", value)]).call_default_min,
                want,
                "{value:?}"
            );
        }
    }

    #[test]
    fn the_gate_switches() {
        assert!(settings(&[("IRIS_VOICEPRINT_SOCKET", "off")]).voiceprint_off);
        assert!(!settings(&[("IRIS_VOICEPRINT_SOCKET", "/run/x.sock")]).voiceprint_off);
        assert!(!settings(&[("IRIS_VOICEPRINT_SOCKET", "")]).voiceprint_off);
        assert!(!settings(&[("IRIS_VOICEPRINT_NAME", "0")]).voiceprint_name);
        assert!(settings(&[("IRIS_VOICEPRINT_NAME", "1")]).voiceprint_name);
        assert!(settings(&[("IRIS_VOICEPRINT_NAME", "")]).voiceprint_name);
        assert!(settings(&[("IRIS_VOICEPRINT_NAME", "off")]).voiceprint_name);
    }

    #[test]
    fn the_fast_tier_is_off_for_iris_fast_zero_or_an_empty_url() {
        assert!(settings(&[]).fast_on);
        assert!(!settings(&[("IRIS_FAST", "0")]).fast_on);
        assert!(settings(&[("IRIS_FAST", "1")]).fast_on);
        assert!(!settings(&[("IRIS_FAST_URL", "")]).fast_on);
        assert!(settings(&[("IRIS_FAST_URL", "http://x/v1")]).fast_on);
    }

    #[test]
    fn the_data_dir_moves_the_spool_and_the_notes_and_the_lamp_state_stays_in_home() {
        let s = settings(&[("IRIS_DATA_DIR", "/srv/iris")]);
        assert_eq!(s.spool_dir, Path::new("/srv/iris/voice-spool"));
        assert_eq!(s.notes_dir, Path::new("/srv/iris/voice-notes"));
        assert_eq!(
            s.lamp_state,
            Path::new("/home/u/.local/share/iris/lamp-state.json")
        );
        let s = settings(&[("IRIS_LAMP_STATE", "~/lamp.json")]);
        assert_eq!(s.lamp_state, Path::new("/home/u/lamp.json"));
    }

    #[test]
    fn the_state_directory_is_outside_the_data_directory() {
        let s = settings(&[("XDG_STATE_HOME", "/srv/state")]);
        assert_eq!(s.state_dir, Path::new("/srv/state/iris-relay-shadow"));
        // a relative XDG_STATE_HOME is no state home
        let s = settings(&[("XDG_STATE_HOME", "relative")]);
        assert_eq!(
            s.state_dir,
            Path::new("/home/u/.local/state/iris-relay-shadow")
        );
        let inside = Settings::from_env(&env(&[
            ("IRIS_DATA_DIR", "/srv/iris"),
            ("XDG_STATE_HOME", "/srv/iris/voice-spool"),
        ]));
        assert!(matches!(inside, Err(SettingsError::StateInsideData(_))));
        let same = Settings::from_env(&env(&[(
            "IRIS_DATA_DIR",
            "/home/u/.local/state/iris-relay-shadow",
        )]));
        assert!(matches!(same, Err(SettingsError::StateInsideData(_))));
    }

    #[test]
    fn without_home_the_defaults_cannot_be_named() {
        let bare = Env::from_pairs([("X", "y")], None);
        assert!(matches!(
            Settings::from_env(&bare),
            Err(SettingsError::Paths(PathError::NoHome))
        ));
    }

    #[test]
    fn an_env_file_fills_only_what_the_process_lacks() {
        let dir = iris_core::scratch::Scratch::new("relay-env").expect("scratch");
        let file = dir.join("env");
        std::fs::write(
            &file,
            "IRIS_CALL_MAX_MIN=45\nPATH=/from/the/file\nexport IRIS_FOLLOW_CHAIN='4'\n",
        )
        .expect("write");
        let env = process_env(Some(&file)).expect("read");
        assert_eq!(env.get("IRIS_CALL_MAX_MIN"), Some(OsStr::new("45")));
        assert_eq!(env.get("IRIS_FOLLOW_CHAIN"), Some(OsStr::new("4")));
        // PATH is set in every test process, so the file's value is not used
        assert_ne!(env.get("PATH"), Some(OsStr::new("/from/the/file")));
        assert!(process_env(Some(&dir.join("missing"))).is_err());
        assert!(process_env(None).is_ok());
    }
}
