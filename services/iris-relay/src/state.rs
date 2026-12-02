//! The shadow's own state: the last session it processed, and what it remembers of the relay's
//! state (see [`crate::model`]).
//!
//! This is the one module of the crate that writes a file, and it writes one file in one place:
//! `state.json` in the shadow's state directory (`$XDG_STATE_HOME/iris-relay-shadow/`), which
//! [`crate::settings`] refuses to put inside the data directory. A test reads every source file
//! and fails if another module names a call that writes, renames or removes a file.

use crate::model::Model;
use iris_core::atomic;
use serde_json::{json, Value};
use std::io;
use std::path::Path;

/// The state file's name.
pub const FILE: &str = "state.json";

/// What the shadow keeps between runs.
#[derive(Clone, Debug, PartialEq, Default)]
pub struct State {
    /// The milliseconds of the last session processed; `None` before the first.
    pub last_ms: Option<u64>,
    /// What it remembers of the relay's state.
    pub model: Model,
}

impl State {
    /// The state saved in `dir`. A missing, unreadable or damaged file is the empty state: the
    /// shadow then starts from the newest session instead of repeating old ones.
    pub fn load(dir: &Path) -> State {
        let Ok(bytes) = std::fs::read(dir.join(FILE)) else {
            return State::default();
        };
        let Ok(value) = serde_json::from_slice::<Value>(&bytes) else {
            return State::default();
        };
        State {
            last_ms: value["last_ms"].as_u64(),
            model: Model::from_json(&value["model"]),
        }
    }

    /// Save the state in `dir`, creating the directory when it is not there. The file is replaced
    /// whole through a temp file in the same directory.
    pub fn save(&self, dir: &Path) -> io::Result<()> {
        std::fs::create_dir_all(dir)?;
        let body = json!({"last_ms": self.last_ms, "model": self.model.to_json()});
        let mut text = body.to_string();
        text.push('\n');
        atomic::write(&dir.join(FILE), text.as_bytes())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn the_state_is_saved_whole_and_loaded_back() {
        let dir = Scratch::new("relay-state").expect("scratch");
        let state_dir = dir.join("nested").join("iris-relay-shadow");
        let mut state = State::default();
        assert_eq!(
            State::load(&state_dir),
            State::default(),
            "nothing saved yet"
        );
        state.last_ms = Some(1_700_000_000_123);
        state.model.chain = 2;
        state.model.note_focus("lamp", None, 5.5);
        state.save(&state_dir).expect("save");
        assert_eq!(State::load(&state_dir), state);
        let names: Vec<_> = std::fs::read_dir(&state_dir)
            .expect("list")
            .filter_map(Result::ok)
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(names, [FILE], "no temp file is left behind");
    }

    #[test]
    fn a_damaged_file_is_the_empty_state() {
        let dir = Scratch::new("relay-state-bad").expect("scratch");
        for content in ["", "{", "[]", "null", r#"{"last_ms":"x","model":5}"#] {
            std::fs::write(dir.join(FILE), content).expect("write");
            assert_eq!(State::load(dir.path()), State::default(), "{content:?}");
        }
        std::fs::write(dir.join(FILE), [0xff, 0xfe]).expect("write");
        assert_eq!(State::load(dir.path()), State::default());
    }
}
