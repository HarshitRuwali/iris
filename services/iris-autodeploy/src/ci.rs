//! The CI gate: what the check runs of one commit say.
//!
//! The input is the JSON `gh api repos/<owner>/<repo>/commits/<sha>/check-runs` prints. A commit
//! may be deployed only when it has check runs and every one is completed with the conclusion
//! `success`, `neutral` or `skipped`.

use serde_json::Value;

/// What the check runs of a commit add up to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CiState {
    /// No check run yet, or at least one that is not completed. Wait for the next tick.
    Pending,
    /// Every check run is completed and none failed.
    Passed,
    /// At least one check run completed with another conclusion; these are their names, sorted.
    Failed(Vec<String>),
}

impl CiState {
    /// One phrase for the status page.
    pub fn describe(&self) -> String {
        match self {
            CiState::Pending => "pending".to_owned(),
            CiState::Passed => "passed".to_owned(),
            CiState::Failed(names) => format!("failed ({})", names.join(", ")),
        }
    }
}

/// Whether a completed check run with this conclusion lets the commit through.
fn conclusion_passes(conclusion: &str) -> bool {
    matches!(conclusion, "success" | "neutral" | "skipped")
}

/// Read the check-runs API reply.
///
/// A failure outranks a pending run: a commit that has already failed will not be deployed
/// whatever the rest says. A reply that lists fewer runs than its `total_count` (more than one
/// page) is an error, because the missing ones could fail.
pub fn parse_check_runs(json: &str) -> Result<CiState, String> {
    let value: Value =
        serde_json::from_str(json).map_err(|e| format!("the check-runs reply is not JSON: {e}"))?;
    let runs = value
        .get("check_runs")
        .and_then(Value::as_array)
        .ok_or("the check-runs reply has no check_runs list")?;
    let total = value.get("total_count").and_then(Value::as_u64);
    if total.is_some_and(|total| total > runs.len() as u64) {
        return Err(format!(
            "the check-runs reply lists {} of {} runs (one page only)",
            runs.len(),
            total.unwrap_or(0)
        ));
    }
    let mut pending = runs.is_empty();
    let mut failed: Vec<String> = Vec::new();
    for run in runs {
        let status = run.get("status").and_then(Value::as_str).unwrap_or("");
        let conclusion = run.get("conclusion").and_then(Value::as_str).unwrap_or("");
        if status != "completed" {
            pending = true;
        } else if !conclusion_passes(conclusion) {
            let name = run.get("name").and_then(Value::as_str).unwrap_or("?");
            failed.push(name.to_owned());
        }
    }
    failed.sort();
    failed.dedup();
    Ok(if !failed.is_empty() {
        CiState::Failed(failed)
    } else if pending {
        CiState::Pending
    } else {
        CiState::Passed
    })
}

#[cfg(test)]
mod tests {
    use super::{parse_check_runs, CiState};

    const PASSED: &str = include_str!("../tests/fixtures/check-runs-passed.json");
    const PENDING: &str = include_str!("../tests/fixtures/check-runs-pending.json");
    const FAILED: &str = include_str!("../tests/fixtures/check-runs-failed.json");

    #[test]
    fn every_run_completed_and_passing_passes() {
        assert_eq!(parse_check_runs(PASSED), Ok(CiState::Passed));
    }

    #[test]
    fn a_run_still_going_is_pending() {
        assert_eq!(parse_check_runs(PENDING), Ok(CiState::Pending));
    }

    #[test]
    fn a_failed_run_names_itself_and_outranks_a_pending_one() {
        assert_eq!(
            parse_check_runs(FAILED),
            Ok(CiState::Failed(vec![
                "pre-commit hooks".to_owned(),
                "rust".to_owned()
            ]))
        );
    }

    #[test]
    fn no_runs_yet_is_pending() {
        let json = r#"{"total_count":0,"check_runs":[]}"#;
        assert_eq!(parse_check_runs(json), Ok(CiState::Pending));
    }

    #[test]
    fn neutral_and_skipped_pass_and_the_rest_do_not() {
        let run = |c: &str| {
            format!(
                r#"{{"total_count":1,"check_runs":[{{"name":"x","status":"completed","conclusion":"{c}"}}]}}"#
            )
        };
        assert_eq!(parse_check_runs(&run("neutral")), Ok(CiState::Passed));
        assert_eq!(parse_check_runs(&run("skipped")), Ok(CiState::Passed));
        for bad in [
            "cancelled",
            "timed_out",
            "action_required",
            "stale",
            "failure",
        ] {
            assert_eq!(
                parse_check_runs(&run(bad)),
                Ok(CiState::Failed(vec!["x".to_owned()])),
                "{bad}"
            );
        }
    }

    #[test]
    fn a_second_page_is_an_error_not_a_pass() {
        let json = r#"{"total_count":101,"check_runs":[{"name":"x","status":"completed","conclusion":"success"}]}"#;
        assert!(parse_check_runs(json).is_err());
    }

    #[test]
    fn something_that_is_not_the_api_reply_is_an_error() {
        assert!(parse_check_runs("not json").is_err());
        assert!(parse_check_runs(r#"{"message":"Not Found"}"#).is_err());
    }
}
