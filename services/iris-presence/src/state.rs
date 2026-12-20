//! `presence.json`: the decision and the bookkeeping the rules need, kept as a JSON object so a
//! key this version does not know is carried through untouched, and the lock that keeps a
//! timer tick and a command from interleaving.

use crate::config::Config;
use iris_core::atomic::write_private;
use serde_json::{Map, Value};
use std::fs::{DirBuilder, File, OpenOptions};
use std::io;
use std::os::unix::fs::DirBuilderExt;
use std::path::Path;

/// The stored state.
pub type State = Map<String, Value>;

/// A number as a JSON value (`null` for one that has no JSON form).
pub fn number(value: f64) -> Value {
    serde_json::Number::from_f64(value).map_or(Value::Null, Value::Number)
}

/// The number under `key`, if there is one.
pub fn num(st: &State, key: &str) -> Option<f64> {
    st.get(key).and_then(Value::as_f64)
}

/// The number under `key` when Python would call it true: present and not zero.
pub fn num_truthy(st: &State, key: &str) -> Option<f64> {
    num(st, key).filter(|n| *n != 0.0)
}

/// The text under `key`, if there is some.
pub fn text<'a>(st: &'a State, key: &str) -> Option<&'a str> {
    st.get(key).and_then(Value::as_str)
}

/// Set `key` to a number.
pub fn set_num(st: &mut State, key: &str, value: f64) {
    st.insert(key.to_owned(), number(value));
}

/// Set `key` to a whole number.
pub fn set_int(st: &mut State, key: &str, value: i64) {
    st.insert(key.to_owned(), Value::from(value));
}

/// Set `key` to `null`.
pub fn set_null(st: &mut State, key: &str) {
    st.insert(key.to_owned(), Value::Null);
}

/// Set `key` to a number, or to `null` for none.
pub fn set_opt(st: &mut State, key: &str, value: Option<f64>) {
    st.insert(key.to_owned(), value.map_or(Value::Null, number));
}

/// Set `key` to a string.
pub fn set_text(st: &mut State, key: &str, value: &str) {
    st.insert(key.to_owned(), Value::from(value));
}

/// The state file's content, or an empty state when it is missing, unreadable or not an object.
pub fn load(cfg: &Config) -> State {
    let Ok(bytes) = std::fs::read(cfg.state_file()) else {
        return State::new();
    };
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(Value::Object(map)) => map,
        _ => State::new(),
    }
}

/// `json.dumps(st, indent=2, sort_keys=True)` and a newline.
pub fn render(st: &State) -> String {
    let mut text = serde_json::to_string_pretty(st).unwrap_or_else(|_| "{}".to_owned());
    text.push('\n');
    text
}

/// Create the data directory when it is missing: private (0700) for the directory itself, the
/// parents with the default mode.
pub fn make_data_dir(dir: &Path) -> io::Result<()> {
    if dir.is_dir() {
        return Ok(());
    }
    if let Some(parent) = dir.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::create_dir_all(parent)?;
    }
    match DirBuilder::new().mode(0o700).create(dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => Err(e),
        _ => Ok(()),
    }
}

/// Write the state atomically: a 0600 temporary file, fsync, rename.
pub fn write(cfg: &Config, st: &State) -> io::Result<()> {
    make_data_dir(&cfg.data)?;
    write_private(&cfg.state_file(), render(st).as_bytes())
}

/// An exclusive lock on `presence.lock`, released when this value is dropped.
pub struct Lock {
    _file: File,
}

/// Take the lock. With `wait` off, `Ok(None)` when someone else holds it.
pub fn lock(cfg: &Config, wait: bool) -> io::Result<Option<Lock>> {
    make_data_dir(&cfg.data)?;
    let file = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .open(cfg.data.join("presence.lock"))?;
    if wait {
        file.lock()?;
        return Ok(Some(Lock { _file: file }));
    }
    match file.try_lock() {
        Ok(()) => Ok(Some(Lock { _file: file })),
        Err(std::fs::TryLockError::WouldBlock) => Ok(None),
        Err(std::fs::TryLockError::Error(e)) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::{num, render, State};

    /// Timestamps as Python's `repr()` writes them; each one is read one unit in the last place
    /// off by serde_json's default float parser.
    #[test]
    fn a_float_python_wrote_is_read_and_written_back_unchanged() {
        for text in [
            "1762290169.4889703",
            "1776572545.1629143",
            "1779714699.1431205",
        ] {
            let st: State = serde_json::from_str(&format!("{{\"since\": {text}}}")).unwrap();
            assert_eq!(num(&st, "since"), Some(text.parse().unwrap()), "{text}");
            assert_eq!(render(&st), format!("{{\n  \"since\": {text}\n}}\n"));
        }
    }
}
