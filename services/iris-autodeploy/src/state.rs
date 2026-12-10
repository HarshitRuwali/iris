//! The deployer's own small state file and its pause flag.
//!
//! The installer's record (`deployed.json`) says what is installed. This file keeps what the
//! installer does not: the commit whose deploy failed, the commit whose CI failure was posted,
//! the last problem posted, the last result, whether a gateway restart is still owed, when
//! `iris-listen` was last restarted, and since when CI of one commit has been unfinished.

use serde_json::{json, Value};
use std::fs;
use std::io;
use std::path::Path;

/// How the last deploy attempt ended.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LastResult {
    /// Unix seconds.
    pub at: u64,
    pub sha: String,
    /// `deployed`, `rolled-back`, `rollback-check-failed`, `failed` or `rollback-failed`.
    pub outcome: String,
    pub detail: String,
}

/// What the deployer remembers between ticks.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct State {
    pub failed_sha: Option<String>,
    pub ci_failure_reported: Option<String>,
    pub last_problem: Option<String>,
    pub last_result: Option<LastResult>,
    pub gateway_restart_pending: bool,
    pub last_listen_restart: Option<u64>,
    /// The commit whose CI the ticks are waiting for, and when the first tick saw it waiting
    /// (unix seconds), so a CI that never finishes is posted once.
    pub ci_waiting_sha: Option<String>,
    pub ci_waiting_since: Option<u64>,
}

fn text(value: &Value, key: &str) -> Option<String> {
    value.get(key).and_then(Value::as_str).map(str::to_owned)
}

impl State {
    /// Read the state from its JSON text; an unreadable text is an error.
    pub fn from_json(json: &str) -> Result<State, String> {
        let value: Value =
            serde_json::from_str(json).map_err(|e| format!("the state file is not JSON: {e}"))?;
        let last_result = value.get("last_result").and_then(|r| {
            Some(LastResult {
                at: r.get("at")?.as_u64()?,
                sha: text(r, "sha")?,
                outcome: text(r, "outcome")?,
                detail: text(r, "detail").unwrap_or_default(),
            })
        });
        Ok(State {
            failed_sha: text(&value, "failed_sha"),
            ci_failure_reported: text(&value, "ci_failure_reported"),
            last_problem: text(&value, "last_problem"),
            last_result,
            gateway_restart_pending: value
                .get("gateway_restart_pending")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            last_listen_restart: value.get("last_listen_restart").and_then(Value::as_u64),
            ci_waiting_sha: text(&value, "ci_waiting_sha"),
            ci_waiting_since: value.get("ci_waiting_since").and_then(Value::as_u64),
        })
    }

    /// The state as JSON text.
    pub fn to_json(&self) -> String {
        let last_result = self
            .last_result
            .as_ref()
            .map(|r| json!({"at": r.at, "sha": r.sha, "outcome": r.outcome, "detail": r.detail}));
        let value = json!({
            "failed_sha": self.failed_sha,
            "ci_failure_reported": self.ci_failure_reported,
            "last_problem": self.last_problem,
            "last_result": last_result,
            "gateway_restart_pending": self.gateway_restart_pending,
            "last_listen_restart": self.last_listen_restart,
            "ci_waiting_sha": self.ci_waiting_sha,
            "ci_waiting_since": self.ci_waiting_since,
        });
        let mut out = serde_json::to_string_pretty(&value).unwrap_or_default();
        out.push('\n');
        out
    }

    /// Load the state at `path`: the default when the file is missing, an error when it is
    /// there and cannot be read.
    pub fn load(path: &Path) -> Result<State, String> {
        match fs::read_to_string(path) {
            Ok(text) => State::from_json(&text),
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(State::default()),
            Err(e) => Err(format!("cannot read {}: {e}", path.display())),
        }
    }

    /// Write the state to `path` through a temporary file, so a reader never sees half of it.
    pub fn save(&self, path: &Path) -> Result<(), String> {
        let fail = |e: io::Error| format!("cannot write {}: {e}", path.display());
        if let Some(dir) = path.parent() {
            fs::create_dir_all(dir).map_err(fail)?;
        }
        let tmp = path.with_extension("json.tmp");
        fs::write(&tmp, self.to_json()).map_err(fail)?;
        fs::rename(&tmp, path).map_err(fail)
    }
}

/// Whether the pause flag file exists.
pub fn is_paused(flag: &Path) -> bool {
    flag.exists()
}

/// Create the pause flag.
pub fn pause(flag: &Path) -> Result<(), String> {
    let fail = |e: io::Error| format!("cannot create {}: {e}", flag.display());
    if let Some(dir) = flag.parent() {
        fs::create_dir_all(dir).map_err(fail)?;
    }
    fs::write(flag, "paused\n").map_err(fail)
}

/// Remove the pause flag; a flag that is not there is not an error.
pub fn resume(flag: &Path) -> Result<(), String> {
    match fs::remove_file(flag) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(format!("cannot remove {}: {e}", flag.display())),
    }
}

#[cfg(test)]
mod tests {
    use super::{is_paused, pause, resume, LastResult, State};
    use iris_core::scratch::Scratch;

    fn full() -> State {
        State {
            failed_sha: Some("abc".into()),
            ci_failure_reported: Some("def".into()),
            last_problem: Some("the checkout is dirty".into()),
            last_result: Some(LastResult {
                at: 1_765_000_000,
                sha: "abc".into(),
                outcome: "rolled-back".into(),
                detail: "failed at deploy check".into(),
            }),
            gateway_restart_pending: true,
            last_listen_restart: Some(1_765_000_001),
            ci_waiting_sha: Some("abc".into()),
            ci_waiting_since: Some(1_765_000_002),
        }
    }

    #[test]
    fn a_state_survives_a_round_trip_through_json() {
        let s = full();
        assert_eq!(State::from_json(&s.to_json()), Ok(s));
    }

    #[test]
    fn a_missing_file_is_the_default_and_a_saved_one_loads_back() {
        let dir = Scratch::new("autodeploy-state").unwrap();
        let path = dir.join("sub/state.json");
        assert_eq!(State::load(&path), Ok(State::default()));
        full().save(&path).unwrap();
        assert_eq!(State::load(&path), Ok(full()));
        assert!(!dir.join("sub/state.json.tmp").exists());
    }

    #[test]
    fn a_corrupt_file_is_an_error_not_a_reset() {
        let dir = Scratch::new("autodeploy-corrupt").unwrap();
        let path = dir.join("state.json");
        std::fs::write(&path, "{").unwrap();
        assert!(State::load(&path).is_err());
    }

    #[test]
    fn pause_and_resume_toggle_the_flag() {
        let dir = Scratch::new("autodeploy-pause").unwrap();
        let flag = dir.join("a/paused");
        assert!(!is_paused(&flag));
        pause(&flag).unwrap();
        assert!(is_paused(&flag));
        resume(&flag).unwrap();
        assert!(!is_paused(&flag));
        resume(&flag).unwrap();
    }
}
