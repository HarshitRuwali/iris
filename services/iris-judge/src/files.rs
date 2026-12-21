//! The JSON lines files: the judge's log and the relay's outcomes.

use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::Path;

use serde_json::Value;

use crate::pyfmt::{os_error, warn};

fn append(path: &Path, line: &str) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(parent)?;
    }
    let mut file = OpenOptions::new()
        .append(true)
        .create(true)
        .mode(0o600)
        .open(path)?;
    // one write, so two threads never interleave their lines
    file.write_all(format!("{line}\n").as_bytes())
}

/// Append one line to `path`, in a private directory; a failure is only a warning.
pub fn append_line(path: &Path, line: &str) {
    if let Err(e) = append(path, line) {
        warn(&format!(
            "cannot write {}: {}",
            path.display(),
            os_error(&e, path)
        ));
    }
}

/// The object a JSON line holds.
pub fn parse_line(line: &str) -> Option<Value> {
    serde_json::from_str::<Value>(line)
        .ok()
        .filter(Value::is_object)
}

/// The objects of a JSON lines file; other lines are skipped, a missing file is empty.
pub fn read_jsonl(path: &Path) -> Vec<Value> {
    let text = fs::read_to_string(path).unwrap_or_default();
    iris_core::text::lines(&text)
        .into_iter()
        .filter_map(parse_line)
        .collect()
}
