//! What the installer recorded: `~/.local/share/iris/deployed.json`.
//!
//! `install.sh` writes `{"components": {"<name>": {"commit", "branch", "dirty", "installed_at"}}}`
//! (`record_deployed`), one entry per component it installed. The deployed commit is the one
//! of the entry installed last: a full install records every component at one commit, and a
//! component installed by hand later is then the newest, which is what is running.

use serde_json::Value;

/// The newest entry of the installer's record.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Deployed {
    pub commit: String,
    pub installed_at: String,
}

/// The newest entry of `json` (by `installed_at`, an ISO UTC time, which sorts as text), or
/// `None` when nothing is recorded. An entry without a usable commit is ignored.
pub fn latest(json: &str) -> Result<Option<Deployed>, String> {
    let value: Value =
        serde_json::from_str(json).map_err(|e| format!("deployed.json is not JSON: {e}"))?;
    let Some(components) = value.get("components").and_then(Value::as_object) else {
        return Ok(None);
    };
    let mut newest: Option<Deployed> = None;
    for entry in components.values() {
        let commit = entry.get("commit").and_then(Value::as_str).unwrap_or("");
        if commit.is_empty() || commit == "unknown" || commit == "?" {
            continue;
        }
        let at = entry
            .get("installed_at")
            .and_then(Value::as_str)
            .unwrap_or("");
        let candidate = Deployed {
            commit: commit.to_owned(),
            installed_at: at.to_owned(),
        };
        let newer = match &newest {
            None => true,
            Some(best) => {
                (&candidate.installed_at, &candidate.commit) > (&best.installed_at, &best.commit)
            }
        };
        if newer {
            newest = Some(candidate);
        }
    }
    Ok(newest)
}

#[cfg(test)]
mod tests {
    use super::latest;

    const RECORD: &str = include_str!("../tests/fixtures/deployed.json");

    #[test]
    fn the_entry_installed_last_is_the_deployed_commit() {
        let got = latest(RECORD).unwrap().unwrap();
        assert_eq!(got.commit, "2222222222222222222222222222222222222222");
        assert_eq!(got.installed_at, "2026-12-09T10:00:00Z");
    }

    #[test]
    fn nothing_recorded_is_none() {
        assert_eq!(latest("{}"), Ok(None));
        assert_eq!(latest(r#"{"components":{}}"#), Ok(None));
    }

    #[test]
    fn an_entry_with_no_commit_is_skipped() {
        let json = r#"{"components":{"a":{"commit":"unknown","installed_at":"2026-12-10T00:00:00Z"},"b":{"commit":"abc","installed_at":"2026-12-01T00:00:00Z"}}}"#;
        assert_eq!(latest(json).unwrap().unwrap().commit, "abc");
    }

    #[test]
    fn a_file_that_is_not_json_is_an_error() {
        assert!(latest("{").is_err());
    }
}
