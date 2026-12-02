//! The files of `voice-notes/` and the spool: which names are sessions, in what order.
//!
//! The relay moves a session it takes from the spool to `voice-notes/` with the same name, so a
//! session is `<ms>.json` (`<ms>` the milliseconds the listener put in the name), and a file it
//! could not read is `<ms>.json.bad`. This module lists a directory for those names and sorts
//! them by `<ms>`. It reads the directory and nothing else.

use std::io;
use std::path::{Path, PathBuf};

/// What a name in `voice-notes/` says about a file.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Kind {
    /// `<ms>.json`: a session or announcement the relay took.
    Json,
    /// `<ms>.json.bad`: a spool file the relay could not read, moved aside.
    Bad,
}

/// One session file of a directory.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Entry {
    /// The milliseconds in the name.
    pub ms: u64,
    /// `.json` or `.json.bad`.
    pub kind: Kind,
    /// The path of the file.
    pub path: PathBuf,
}

/// The milliseconds and kind a file name stands for, or `None` for any other name (a recording,
/// a temp file, a control file, a name that is not all digits).
pub fn parse_name(name: &str) -> Option<(u64, Kind)> {
    let (stem, kind) = match name.strip_suffix(".json.bad") {
        Some(stem) => (stem, Kind::Bad),
        None => (name.strip_suffix(".json")?, Kind::Json),
    };
    if stem.is_empty() || stem.len() > 20 || !stem.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    stem.parse().ok().map(|ms| (ms, kind))
}

/// The session files of `dir`, oldest first (by `<ms>`, then `.json` before `.json.bad`). A
/// name that is not a session name is left out. A file that vanishes while the directory is
/// read is simply not listed.
pub fn list(dir: &Path) -> io::Result<Vec<Entry>> {
    let mut found = Vec::new();
    for entry in std::fs::read_dir(dir)? {
        let Ok(entry) = entry else { continue };
        let name = entry.file_name();
        let Some((ms, kind)) = name.to_str().and_then(parse_name) else {
            continue;
        };
        found.push(Entry {
            ms,
            kind,
            path: entry.path(),
        });
    }
    found.sort();
    Ok(found)
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_table_of_names() {
        for (name, want) in [
            ("1700000000123.json", Some((1_700_000_000_123, Kind::Json))),
            (
                "1700000000123.json.bad",
                Some((1_700_000_000_123, Kind::Bad)),
            ),
            ("0.json", Some((0, Kind::Json))),
            ("1700000000123.wav", None),
            (".1700000000123.json.tmp", None),
            (".1-2.json.tmp", None),
            ("1700000000123.json.tmp", None),
            ("1700000000123.jsonl", None),
            ("test.json", None),
            ("17a.json", None),
            (".json", None),
            ("json", None),
            ("-5.json", None),
            ("123456789012345678901.json", None),
            ("99999999999999999999.json", None), // 20 digits, past u64
            (".call", None),
            ("", None),
        ] {
            assert_eq!(parse_name(name), want, "{name:?}");
        }
    }

    #[test]
    fn a_directory_lists_its_sessions_oldest_first_and_nothing_else() {
        let dir = Scratch::new("spool-list").unwrap();
        for name in [
            "300.json",
            "100.json",
            "100.wav",
            "200.json.bad",
            "200.wav",
            ".call",
            ".5.json.tmp",
            "notes.txt",
            "9.json",
        ] {
            std::fs::write(dir.join(name), b"x").unwrap();
        }
        std::fs::create_dir(dir.join("subdir.json")).unwrap();
        let got: Vec<(u64, Kind)> = list(dir.path())
            .unwrap()
            .into_iter()
            .map(|e| (e.ms, e.kind))
            .collect();
        // a directory that is named like a session is still listed: reading it will fail, and
        // the reader decides what that means
        assert_eq!(
            got,
            [
                (9, Kind::Json),
                (100, Kind::Json),
                (200, Kind::Bad),
                (300, Kind::Json)
            ]
        );
    }

    #[test]
    fn numeric_order_is_not_name_order() {
        let dir = Scratch::new("spool-order").unwrap();
        for name in ["9.json", "10.json", "100.json"] {
            std::fs::write(dir.join(name), b"x").unwrap();
        }
        let ms: Vec<u64> = list(dir.path()).unwrap().iter().map(|e| e.ms).collect();
        assert_eq!(ms, [9, 10, 100]);
    }

    #[test]
    fn a_missing_directory_is_an_error_not_a_panic() {
        assert!(list(Path::new("/nonexistent-iris-spool-dir")).is_err());
    }
}
