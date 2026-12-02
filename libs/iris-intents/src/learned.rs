//! The learned aliases (`aliases.learned.json`): whole utterances that a past week showed to
//! be a misheard command, written by the learning job (`tools/iris-learn`) and read here.
//!
//! The file lives in the data directory; one left in the commands' directory by an earlier
//! install is read only while the data directory has none. [`LearnedAliases`] keeps the entries
//! of the file as it was when it was last read and reads it again when its modification time or
//! size changes, so a running program picks up new entries. A missing file is no entries, and a
//! malformed one is reported once per version of the file and has none.

use std::io::Write as _;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, PoisonError};

use iris_core::paths::{self, Env};
use serde_json::Value;

use crate::matcher::first_intent;
use crate::text::normalize;
use crate::Origin;

/// The file's name in the data directory.
pub const LEARNED_NAME: &str = "aliases.learned.json";

/// One learned alias: a whole utterance and the command it meant.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LearnedEntry {
    /// The whole normalised utterance the recogniser wrote.
    pub heard: String,
    /// The normalised command phrase it meant.
    pub to: String,
    /// It applies only while music plays.
    pub while_playing: bool,
}

/// The entry for one row of the file, or `None` when the row is not a `{"heard": str, "to":
/// str}` whose `to` is a command the patterns know (the relay's `learned_entry`).
fn learned_entry(raw: &Value) -> Option<LearnedEntry> {
    let heard = normalize(raw.get("heard")?.as_str()?);
    let to = normalize(raw.get("to")?.as_str()?);
    if heard.is_empty() || first_intent(&to, Origin::Wake).is_none() {
        return None;
    }
    let while_playing = raw.get("while_playing") == Some(&Value::Bool(true));
    Some(LearnedEntry {
        heard,
        to,
        while_playing,
    })
}

/// The rows of the `learned` list in the file `path`, or a short reason it cannot be read.
fn read_rows(path: &Path) -> Result<Vec<Value>, &'static str> {
    let bytes = std::fs::read(path).map_err(|_| "unreadable")?;
    let text = String::from_utf8(bytes).map_err(|_| "not UTF-8")?;
    let value: Value = serde_json::from_str(&text).map_err(|_| "not JSON")?;
    let list = value
        .as_object()
        .ok_or("not an object")?
        .get("learned")
        .ok_or("no learned list")?;
    list.as_array().cloned().ok_or("learned is not a list")
}

/// Which version of which file the entries came from.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Stamp {
    path: PathBuf,
    mtime_ns: i128,
    size: u64,
}

#[derive(Default)]
struct State {
    stamp: Option<Stamp>,
    entries: Arc<Vec<LearnedEntry>>,
}

/// Where a note about a file goes: standard error, one line.
fn to_stderr(note: &str) {
    let _ = writeln!(std::io::stderr(), "iris-intents: {note}");
}

/// The entries of one learned-aliases file, cached by the file's path, modification time and
/// size. It never fails: a missing file has no entries, a malformed one is noted once on
/// standard error and has none.
pub struct LearnedAliases {
    paths: Vec<PathBuf>,
    note: Box<dyn Fn(&str) + Send + Sync>,
    state: Mutex<State>,
}

impl LearnedAliases {
    /// The entries of `path`, falling back to `fallback` while `path` has no file.
    pub fn new(path: PathBuf, fallback: Option<PathBuf>) -> LearnedAliases {
        LearnedAliases {
            paths: std::iter::once(path).chain(fallback).collect(),
            note: Box::new(to_stderr),
            state: Mutex::new(State::default()),
        }
    }

    /// No learned aliases, whatever is on disk.
    pub fn none() -> LearnedAliases {
        LearnedAliases {
            paths: Vec::new(),
            note: Box::new(to_stderr),
            state: Mutex::new(State::default()),
        }
    }

    /// The file in the data directory of `env`, with the commands' directory as the fallback
    /// an earlier install used; no aliases when `env` names neither.
    pub fn standard(env: &Env) -> LearnedAliases {
        match paths::data_dir(env) {
            Ok(dir) => LearnedAliases::new(
                dir.join(LEARNED_NAME),
                paths::local_bin(env).ok().map(|bin| bin.join(LEARNED_NAME)),
            ),
            Err(_) => LearnedAliases::none(),
        }
    }

    /// Send the notes (a file that cannot be read) to `note` instead of standard error.
    pub fn with_note(mut self, note: impl Fn(&str) + Send + Sync + 'static) -> LearnedAliases {
        self.note = Box::new(note);
        self
    }

    /// `(mtime, size)` of the file `path`, or `None` when it is not a file (a missing file is
    /// the normal state and says nothing) or cannot be read (noted).
    fn stamp_of(&self, path: &Path) -> Option<Stamp> {
        if !path.is_file() {
            return None;
        }
        match std::fs::metadata(path) {
            Ok(meta) => Some(Stamp {
                path: path.to_path_buf(),
                mtime_ns: i128::from(meta.mtime()) * 1_000_000_000 + i128::from(meta.mtime_nsec()),
                size: meta.size(),
            }),
            Err(e) => {
                (self.note)(&format!("cannot stat {}: {}", path.display(), e.kind()));
                None
            }
        }
    }

    fn read(&self, path: &Path) -> Vec<LearnedEntry> {
        match read_rows(path) {
            Ok(rows) => rows.iter().filter_map(learned_entry).collect(),
            Err(why) => {
                (self.note)(&format!("ignoring {}: {why}", path.display()));
                Vec::new()
            }
        }
    }

    /// The entries of the file as it is now, read again when it changed.
    pub fn entries(&self) -> Arc<Vec<LearnedEntry>> {
        let stamp = self.paths.iter().find_map(|p| self.stamp_of(p));
        let mut state = self.state.lock().unwrap_or_else(PoisonError::into_inner);
        if state.stamp != stamp {
            state.entries = Arc::new(match &stamp {
                Some(s) => self.read(&s.path),
                None => Vec::new(),
            });
            state.stamp = stamp;
        }
        Arc::clone(&state.entries)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn write(path: &Path, body: &str) {
        std::fs::write(path, body).unwrap();
        let file = std::fs::File::options().write(true).open(path).unwrap();
        let later = std::time::SystemTime::now() + std::time::Duration::from_secs(5);
        file.set_modified(later).unwrap();
    }

    fn heard(cache: &LearnedAliases) -> Vec<String> {
        cache.entries().iter().map(|e| e.heard.clone()).collect()
    }

    #[test]
    fn rows_that_are_not_commands_are_skipped() {
        let dir = Scratch::new("learned-rows").unwrap();
        let path = dir.join(LEARNED_NAME);
        write(
            &path,
            r#"{"learned": [
                {"heard": "Zork the bar.", "to": "skip the song", "while_playing": true, "count": 2},
                {"heard": "lights please now", "to": "louder", "while_playing": false},
                {"heard": "bad one", "to": "no such command"},
                {"heard": "", "to": "pause"}, {"heard": 4, "to": "pause"}, "junk", null
            ]}"#,
        );
        let cache = LearnedAliases::new(path, None);
        let entries = cache.entries();
        let seen: Vec<(&str, &str, bool)> = entries
            .iter()
            .map(|e| (e.heard.as_str(), e.to.as_str(), e.while_playing))
            .collect();
        assert_eq!(
            seen,
            [
                ("zork the bar", "skip the song", true),
                ("lights please now", "louder", false)
            ]
        );
    }

    #[test]
    fn the_file_is_read_again_when_it_changes() {
        let dir = Scratch::new("learned-reload").unwrap();
        let path = dir.join(LEARNED_NAME);
        let cache = LearnedAliases::new(path.clone(), None);
        assert!(heard(&cache).is_empty(), "no file, no entries");
        write(
            &path,
            r#"{"learned": [{"heard": "zork the bar", "to": "pause the music"}]}"#,
        );
        assert_eq!(heard(&cache), ["zork the bar"]);
        write(&path, r#"{"learned": []}"#);
        assert!(heard(&cache).is_empty());
        write(
            &path,
            r#"{"learned": [{"heard": "blip", "to": "pause the music"}]}"#,
        );
        std::fs::remove_file(&path).unwrap();
        assert!(heard(&cache).is_empty(), "a removed file means no entries");
    }

    #[test]
    fn a_malformed_file_is_noted_once_per_version_and_has_no_entries() {
        let dir = Scratch::new("learned-bad").unwrap();
        let path = dir.join(LEARNED_NAME);
        let notes = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&notes);
        let cache = LearnedAliases::new(path.clone(), None).with_note(move |_| {
            counter.fetch_add(1, Ordering::SeqCst);
        });
        for bad in ["{not json", r#"{"learned": 5}"#, "[]", r#"{"x": 1}"#] {
            let before = notes.load(Ordering::SeqCst);
            write(&path, bad);
            assert!(
                heard(&cache).is_empty() && heard(&cache).is_empty(),
                "{bad}"
            );
            assert_eq!(notes.load(Ordering::SeqCst), before + 1, "{bad}");
        }
        let before = notes.load(Ordering::SeqCst);
        write(&path, r#"{"learned": [1, null]}"#);
        assert!(heard(&cache).is_empty());
        assert_eq!(
            notes.load(Ordering::SeqCst),
            before,
            "junk rows are not noted"
        );
        write(
            &path,
            r#"{"learned": [{"heard": "zork the bar", "to": "pause the music"}]}"#,
        );
        assert_eq!(heard(&cache), ["zork the bar"], "recovers after a bad file");
    }

    #[test]
    fn the_fallback_is_read_only_while_the_data_directory_has_no_file() {
        let dir = Scratch::new("learned-fallback").unwrap();
        let (new, old) = (dir.join("data.json"), dir.join("old.json"));
        let cache = LearnedAliases::new(new.clone(), Some(old.clone()));
        assert!(heard(&cache).is_empty(), "neither file");
        write(
            &old,
            r#"{"learned": [{"heard": "zork the bar", "to": "pause the music"}]}"#,
        );
        assert_eq!(heard(&cache), ["zork the bar"], "the legacy file");
        write(
            &new,
            r#"{"learned": [{"heard": "blip the bar", "to": "skip the song"}]}"#,
        );
        assert_eq!(heard(&cache), ["blip the bar"], "the data directory wins");
        std::fs::remove_file(&new).unwrap();
        assert_eq!(heard(&cache), ["zork the bar"], "back to the legacy file");
    }

    #[test]
    fn the_standard_paths_are_the_data_directory_and_the_commands_directory() {
        let env = Env::from_pairs([("IRIS_DATA_DIR", "/d"), ("HOME", "/h")], None);
        let cache = LearnedAliases::standard(&env);
        let want = [
            Path::new("/d/aliases.learned.json"),
            Path::new("/h/.local/bin/aliases.learned.json"),
        ];
        assert_eq!(cache.paths, want);
    }
}
