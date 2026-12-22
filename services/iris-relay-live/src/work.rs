//! The signs that a text holds content from the owner's work (`iris_work.py`): the `=> work`
//! header line, the work terms, and the marker files the work-mark plugin writes. They only ever
//! add the mark, because a mark that is missed is a leak.

use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::SystemTime;

use iris_core::text::{lines, trim};
use serde_json::Value;

use crate::clock::{lock, log};

/// What may wrap a route header line: blanks, quotes, backticks.
pub const HEADER_FRILLS: &str = " \t\r\n'\"`";
/// The wider set around a line that is never spoken or posted.
const MARK_FRILLS: &str = " \t\r\n'\"`*_“”‘’>#-•";
/// A shorter term would match everyday words.
const MIN_TERM_CHARS: usize = 5;

/// `text` without the frills before it.
fn past_frills(text: &str) -> &str {
    text.trim_start_matches(|c| MARK_FRILLS.contains(c))
}

/// Whether `line` is a header line (`=> ...`), quoted, bold or not.
pub fn is_header_line(line: &str) -> bool {
    past_frills(line).starts_with("=>")
}

/// Whether `line` is a header whose first word after `=>` is `work`.
fn is_work_header(line: &str) -> bool {
    let Some(rest) = past_frills(trim(line)).strip_prefix("=>") else {
        return false;
    };
    let word = past_frills(rest);
    let head = word.get(..4).unwrap_or("");
    head.eq_ignore_ascii_case("work")
        && !word[4..].chars().next().is_some_and(char::is_alphanumeric)
}

/// Whether any line of `text` is the work header.
pub fn is_work_reply(text: &str) -> bool {
    text.split('\n').any(is_work_header)
}

/// `text` with every header line removed.
pub fn without_headers(text: &str) -> String {
    let kept: Vec<&str> = text.split('\n').filter(|l| !is_header_line(l)).collect();
    trim(&kept.join("\n")).to_string()
}

/// Lower case, hyphens and underscores as spaces, white space squashed.
fn norm_words(text: &str) -> String {
    crate::text::squash(&text.to_lowercase().replace(['-', '_'], " "))
}

/// The marker file name of a Hermes session, `""` when the id leaves nothing usable.
fn marker_name(session: &str) -> String {
    let safe: String = session
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || "_.-".contains(c) {
                c
            } else {
                '_'
            }
        })
        .collect();
    safe.trim_start_matches('.').chars().take(200).collect()
}

/// The markers of the Hermes sessions that used a work tool.
pub struct Markers {
    dir: PathBuf,
}

/// A marker nobody touched for this long belongs to a dead run.
const MARKER_MAX_AGE_S: u64 = 3600;

impl Markers {
    pub fn new(dir: PathBuf) -> Markers {
        Markers { dir }
    }

    fn path(&self, session: &str) -> Option<PathBuf> {
        let name = marker_name(session);
        (!name.is_empty()).then(|| self.dir.join(name))
    }

    /// Whether `session` used a work tool lately. A dead run's marker is deleted.
    pub fn marked(&self, session: &str) -> bool {
        let Some(touched) = self
            .path(session)
            .and_then(|p| p.metadata().ok())
            .and_then(|m| m.modified().ok())
        else {
            return false;
        };
        let age = SystemTime::now()
            .duration_since(touched)
            .unwrap_or_default();
        if age.as_secs() > MARKER_MAX_AGE_S {
            self.clear(session);
            return false;
        }
        true
    }

    /// Delete the marker of `session`; none is fine.
    pub fn clear(&self, session: &str) {
        let Some(path) = self.path(session) else {
            return;
        };
        match std::fs::remove_file(path) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => {
                log(&format!(
                    "work marker not removed: {}",
                    crate::fault::io_kind(&e)
                ));
            }
            _ => {}
        }
    }
}

type Stamp = (Option<SystemTime>, Option<SystemTime>);

#[derive(Default)]
struct Loaded {
    stamp: Option<Stamp>,
    terms: Vec<String>,
}

/// The work terms: the generated file and the owner's own list, read again when one changes.
pub struct Terms {
    listed: PathBuf,
    site: PathBuf,
    loaded: Mutex<Loaded>,
}

fn touched(path: &Path) -> Option<SystemTime> {
    path.metadata().ok()?.modified().ok()
}

/// The generated terms and what to say when the file is not usable.
fn read_listed(path: &Path) -> (Vec<String>, Option<&'static str>) {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return (Vec::new(), Some("missing")),
        Err(_) => return (Vec::new(), Some("bad")),
    };
    let data: Value = serde_json::from_str(&text).unwrap_or_default();
    match data.get("terms").and_then(Value::as_array) {
        Some(terms) => {
            let words = terms.iter().filter_map(Value::as_str);
            (words.map(str::to_string).collect(), None)
        }
        None => (Vec::new(), Some("bad")),
    }
}

/// The owner's own terms, one per line; a comment starts with `#`.
fn read_site(path: &Path) -> Vec<String> {
    match std::fs::read_to_string(path) {
        Ok(text) => lines(&text)
            .into_iter()
            .map(trim)
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
            .map(str::to_string)
            .collect(),
        Err(e) => {
            if e.kind() != std::io::ErrorKind::NotFound {
                log("site work terms file unreadable: treated as missing");
            }
            Vec::new()
        }
    }
}

/// Whether `text` holds `term` with no letter or digit against either end.
fn holds_term(text: &str, term: &str) -> bool {
    let part = |c: Option<char>| c.is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit());
    text.match_indices(term).any(|(at, _)| {
        !part(text[..at].chars().next_back()) && !part(text[at + term.len()..].chars().next())
    })
}

impl Terms {
    pub fn new(listed: PathBuf, site: PathBuf) -> Terms {
        Terms {
            listed,
            site,
            loaded: Mutex::new(Loaded::default()),
        }
    }

    /// Whether any of `texts` holds a work term as whole words.
    pub fn found(&self, texts: &[&str]) -> bool {
        let mut loaded = lock(&self.loaded);
        let stamp = (touched(&self.listed), touched(&self.site));
        if loaded.stamp != Some(stamp) {
            let (listed, problem) = read_listed(&self.listed);
            if let Some(state) = problem {
                log(&format!(
                    "work terms file {state}: only the site terms apply"
                ));
            }
            loaded.terms = read_site(&self.site)
                .iter()
                .chain(&listed)
                .map(|t| norm_words(t))
                .filter(|t| t.chars().count() >= MIN_TERM_CHARS)
                .collect();
            loaded.stamp = Some(stamp);
        }
        texts.iter().filter(|t| !t.is_empty()).any(|t| {
            let text = norm_words(t);
            loaded.terms.iter().any(|term| holds_term(&text, term))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn the_work_header_and_its_near_misses() {
        for yes in [
            "=> work",
            "=> work.",
            "**=> work**",
            "> => work: T3",
            "x\n=> Work The build",
        ] {
            assert!(is_work_reply(yes), "{yes:?}");
        }
        for no in ["=> worker", "=> answer", "work", "", "=>", "=> wörk"] {
            assert!(!is_work_reply(no), "{no:?}");
        }
        assert_eq!(without_headers("=> work\nIt is up.\n`=> x`"), "It is up.");
    }

    #[test]
    fn terms_match_whole_words_and_follow_the_file() {
        let dir = Scratch::new("work-terms").expect("scratch");
        let (listed, site) = (dir.join("terms.json"), dir.join("site"));
        std::fs::write(&site, "# mine\nLedger-Sync\nabc\n").expect("write");
        let terms = Terms::new(listed.clone(), site);
        assert!(terms.found(&["the ledger sync is late"]));
        assert!(!terms.found(&["ledger syncing", "abc", ""]));
        assert!(!terms.found(&["billing api"]));
        std::fs::write(&listed, r#"{"terms": ["Billing API", 4]}"#).expect("write");
        assert!(terms.found(&["", "billing_api is down"]));
    }

    #[test]
    fn a_marker_counts_until_it_is_cleared() {
        let dir = Scratch::new("work-marks").expect("scratch");
        let marks = Markers::new(dir.path().to_path_buf());
        assert!(!marks.marked("iris-voice-1") && !marks.marked(".."));
        std::fs::write(dir.join("iris-voice-1"), "").expect("write");
        assert!(marks.marked("iris-voice-1"));
        marks.clear("iris-voice-1");
        assert!(!marks.marked("iris-voice-1"));
    }
}
