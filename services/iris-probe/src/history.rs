//! The result of a run, the file of past runs, and the comparison with the last time.

use serde::{Deserialize, Serialize};
use std::fs;
use std::io::{self, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::Path;

/// A first reply must be this much slower than last time, and slower by more than
/// [`SLOWER_BY_S`], to count as a latency regression.
pub const SLOWER_FACTOR: f64 = 1.5;
/// See [`SLOWER_FACTOR`].
pub const SLOWER_BY_S: f64 = 3.0;

/// How a case ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    /// Every expectation held.
    Pass,
    /// Something was wrong.
    Fail,
    /// Not run (the voice spool was busy).
    Skipped,
}

/// One case's result.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CaseResult {
    /// The case id.
    pub id: String,
    /// `matrix` or `voice`.
    pub driver: String,
    /// How it ended.
    pub status: Status,
    /// Seconds to the first reply.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_s: Option<f64>,
    /// New messages from Iris.
    #[serde(default)]
    pub messages: usize,
    /// Edits Iris made.
    #[serde(default)]
    pub edits: usize,
    /// Why it failed or was skipped.
    #[serde(default)]
    pub reasons: Vec<String>,
    /// The reply, for the output of a run. Not kept in the history. `reasons` never quote it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reply: Option<String>,
}

/// One run.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Run {
    /// Seconds since the epoch.
    pub at: u64,
    /// The probe's version.
    pub version: String,
    /// The cases, in suite order.
    pub cases: Vec<CaseResult>,
}

impl Run {
    /// How many cases have `status`.
    pub fn count(&self, status: Status) -> usize {
        self.cases.iter().filter(|c| c.status == status).count()
    }
}

/// What changed since the last time a case was run.
#[derive(Clone, Debug, PartialEq)]
pub enum Change {
    /// It passed last time and fails now.
    Regressed(String),
    /// Its first reply is much slower: `(id, before, now)`.
    Slower(String, f64, f64),
}

/// Compare `now` with `past` (oldest first): each case against the latest earlier run that
/// actually ran it (not a skip), so a run of a few cases does not hide the others' history.
pub fn compare(past: &[Run], now: &[CaseResult]) -> Vec<Change> {
    let mut changes = Vec::new();
    for case in now {
        if case.status == Status::Skipped {
            continue;
        }
        let before = past
            .iter()
            .rev()
            .flat_map(|run| run.cases.iter())
            .find(|c| c.id == case.id && c.status != Status::Skipped);
        let Some(before) = before else { continue };
        if before.status == Status::Pass && case.status == Status::Fail {
            changes.push(Change::Regressed(case.id.clone()));
        }
        if let (Some(was), Some(is)) = (before.first_s, case.first_s) {
            if is > was * SLOWER_FACTOR && is - was > SLOWER_BY_S {
                changes.push(Change::Slower(case.id.clone(), was, is));
            }
        }
    }
    changes
}

/// The runs in `path`, oldest first. A missing file is no history; a line that does not parse
/// is skipped.
pub fn load(path: &Path) -> io::Result<Vec<Run>> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(e),
    };
    Ok(text
        .lines()
        .filter_map(|line| serde_json::from_str(line).ok())
        .collect())
}

/// Add `run` to the file at `path`, without the replies. The file is mode 0600, an older,
/// more open one included.
pub fn append(path: &Path, run: &Run) -> io::Result<()> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    let mut kept = run.clone();
    for case in &mut kept.cases {
        case.reply = None;
    }
    let line = serde_json::to_string(&kept).map_err(io::Error::other)?;
    let mut file = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)?;
    file.set_permissions(fs::Permissions::from_mode(0o600))?;
    writeln!(file, "{line}")
}

/// `secs` since the epoch as `YYYY-MM-DDTHH:MM:SSZ`.
pub fn iso_utc(secs: u64) -> String {
    let days = i64::try_from(secs / 86_400).unwrap_or(0);
    let rest = secs % 86_400;
    // Civil date from a day count (Howard Hinnant's algorithm).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z",
        rest / 3600,
        rest % 3600 / 60,
        rest % 60
    )
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    pub(crate) fn result(id: &str, status: Status, first_s: Option<f64>) -> CaseResult {
        CaseResult {
            id: id.to_owned(),
            driver: "matrix".to_owned(),
            status,
            first_s,
            messages: 1,
            edits: 0,
            reasons: Vec::new(),
            reply: Some("secret reply".to_owned()),
        }
    }

    fn run(at: u64, cases: Vec<CaseResult>) -> Run {
        Run {
            at,
            version: "0.1.0".to_owned(),
            cases,
        }
    }

    #[test]
    fn a_case_that_passed_and_now_fails_is_a_regression() {
        let past = [run(
            1,
            vec![
                result("a", Status::Pass, Some(2.0)),
                result("b", Status::Fail, None),
            ],
        )];
        let now = [
            result("a", Status::Fail, None),
            result("b", Status::Fail, None),
        ];
        assert_eq!(
            compare(&past, &now),
            vec![Change::Regressed("a".to_owned())]
        );
    }

    #[test]
    fn a_new_case_and_a_skipped_case_never_regress() {
        let past = [run(1, vec![result("a", Status::Pass, Some(2.0))])];
        let now = [
            result("a", Status::Skipped, None),
            result("new", Status::Fail, None),
        ];
        assert!(compare(&past, &now).is_empty());
    }

    #[test]
    fn the_baseline_is_the_latest_run_that_ran_the_case() {
        let past = [
            run(1, vec![result("a", Status::Pass, Some(2.0))]),
            run(2, vec![result("a", Status::Skipped, None)]),
            run(3, vec![result("b", Status::Pass, Some(2.0))]),
        ];
        let now = [result("a", Status::Fail, None)];
        assert_eq!(
            compare(&past, &now),
            vec![Change::Regressed("a".to_owned())]
        );
    }

    #[test]
    fn a_slow_first_reply_needs_both_the_ratio_and_the_margin() {
        let past = [run(
            1,
            vec![
                result("big", Status::Pass, Some(10.0)),
                result("tiny", Status::Pass, Some(1.0)),
                result("same", Status::Pass, Some(6.0)),
            ],
        )];
        let now = [
            result("big", Status::Pass, Some(16.0)),
            result("tiny", Status::Pass, Some(3.9)),
            result("same", Status::Pass, Some(7.0)),
        ];
        assert_eq!(
            compare(&past, &now),
            vec![Change::Slower("big".to_owned(), 10.0, 16.0)]
        );
    }

    #[test]
    fn runs_are_appended_without_replies_and_read_back() {
        let dir = Scratch::new("probe-history").unwrap();
        let path = dir.join("probe/history.jsonl");
        assert!(load(&path).unwrap().is_empty());
        append(&path, &run(10, vec![result("a", Status::Pass, Some(2.0))])).unwrap();
        append(&path, &run(20, vec![result("a", Status::Fail, None)])).unwrap();
        let text = fs::read_to_string(&path).unwrap();
        assert_eq!(text.lines().count(), 2);
        assert!(!text.contains("secret reply"));
        let runs = load(&path).unwrap();
        assert_eq!(runs.iter().map(|r| r.at).collect::<Vec<_>>(), [10, 20]);
        fs::write(&path, format!("garbage\n{text}")).unwrap();
        assert_eq!(load(&path).unwrap().len(), 2, "a bad line is skipped");
    }

    #[test]
    fn the_history_file_is_private_even_when_it_was_not() {
        let dir = Scratch::new("probe-history").unwrap();
        let path = dir.join("probe/history.jsonl");
        append(&path, &run(10, vec![result("a", Status::Fail, None)])).unwrap();
        let mode = |p: &Path| fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&path), 0o600);
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
        append(&path, &run(20, vec![result("a", Status::Pass, None)])).unwrap();
        assert_eq!(mode(&path), 0o600);
    }

    #[test]
    fn the_time_is_formatted_in_utc() {
        assert_eq!(iso_utc(0), "1970-01-01T00:00:00Z");
        assert_eq!(iso_utc(1_796_909_289), "2026-12-10T13:28:09Z");
        assert_eq!(iso_utc(951_782_400), "2000-02-29T00:00:00Z");
    }
}
