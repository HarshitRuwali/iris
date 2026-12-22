//! A new firing infrastructure alert, from the lines added to `alerts.jsonl`.

use crate::config::Config;
use crate::core::{Notice, State};
use iris_core::text::trim;
use iris_pyjson::py::{loads, Py};
use serde_json::Value;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

const MAX_LINES: usize = 500;
const TITLE_MAX: usize = 120;

fn parse_line(raw: &[u8]) -> Option<(String, bool)> {
    let item = loads(std::str::from_utf8(raw).ok()?)?;
    let title = item.get("title")?.to_str();
    let title: String = trim(&title).chars().take(TITLE_MAX).collect();
    let firing = match item.get("status").and_then(Py::as_str)? {
        "firing" => true,
        "resolved" => false,
        _ => return None,
    };
    (!title.is_empty()).then_some((title, firing))
}

/// The records of the complete lines after byte `offset`, and the new offset. A file that
/// shrank is read from its start.
fn read_lines(path: &Path, offset: u64) -> (Vec<(String, bool)>, u64) {
    let read = || -> std::io::Result<(u64, Vec<u8>)> {
        let size = std::fs::metadata(path)?.len();
        let from = if size < offset { 0 } else { offset };
        let mut file = File::open(path)?;
        file.seek(SeekFrom::Start(from))?;
        let mut data = Vec::new();
        file.take(size - from).read_to_end(&mut data)?;
        Ok((from, data))
    };
    let Ok((from, data)) = read() else {
        return (Vec::new(), offset);
    };
    let end = data.iter().rposition(|b| *b == b'\n').map_or(0, |i| i + 1);
    // The lines as `bytes.splitlines()` gives them; blank ones count towards the limit.
    let records = data[..end.saturating_sub(1)]
        .split(|b| *b == b'\n')
        .flat_map(|l| l.strip_suffix(b"\r").unwrap_or(l).split(|b| *b == b'\r'))
        .take(MAX_LINES)
        .filter_map(parse_line)
        .collect();
    (records, from + end as u64)
}

pub(super) fn collect(cfg: &Config, state: &mut State) -> Vec<Notice> {
    let st = state.section("alerts");
    let path = cfg.alerts_file();
    if !path.exists() {
        return Vec::new();
    }
    let first = !st.contains_key("offset");
    let offset = st.get("offset").and_then(Value::as_u64).unwrap_or(0);
    let (records, offset) = read_lines(&path, offset);
    st.insert("offset".into(), offset.into());
    let mut open: Vec<Value> = st
        .get("open")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let mut fresh = Vec::new();
    for (title, firing) in records {
        let at = open.iter().position(|t| t.as_str() == Some(&title));
        match (firing, at) {
            (false, Some(at)) => {
                open.remove(at);
            }
            (true, None) => {
                open.push(title.clone().into());
                fresh.push(title);
            }
            _ => {}
        }
    }
    st.insert("open".into(), open.into());
    if first {
        return Vec::new();
    }
    fresh
        .iter()
        .map(|t| Notice::keyed("alert", format!("Alert: {t}"), t))
        .collect()
}
