//! The CI gate: what the check runs of one commit say.
//!
//! The input is the JSON `gh api repos/<owner>/<repo>/commits/<sha>/check-runs` prints. A commit
//! may be deployed only when every required check (by default the job names of
//! `.github/workflows/ci.yml`) is present and completed with the conclusion `success`, `neutral`
//! or `skipped`, and no other check run failed. Other check runs that are still going do not
//! hold a deploy back, and a run from an app alone never lets a commit through: GitHub Actions
//! creates its jobs a little after other apps report, so the required names must be there.

use serde_json::Value;

/// What the check runs of a commit add up to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CiState {
    /// A required check is missing or not completed. Wait for the next tick.
    Pending,
    /// Every required check is completed and none failed.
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

/// The job names of a GitHub Actions workflow file: the `name:` of every job under `jobs:`, which
/// is the name its check run carries. A job with no `name:` is not listed (its check run is
/// named after the job key; `ci.yml` names every job).
pub fn workflow_job_names(workflow: &str) -> Vec<String> {
    let mut in_jobs = false;
    let mut names = Vec::new();
    for line in workflow.lines() {
        if !line.starts_with(' ') && !line.trim().is_empty() && !line.starts_with('#') {
            in_jobs = line.trim_end() == "jobs:";
        } else if in_jobs {
            names.extend(job_name(line));
        }
    }
    names
}

/// The name on a `    name: <job name>` line (a job's own key, four spaces in).
fn job_name(line: &str) -> Option<String> {
    let name = line.strip_prefix("    name:")?;
    let name = name.trim().trim_matches(|c| c == '"' || c == '\'');
    (!name.is_empty()).then(|| name.to_owned())
}

/// Read the check-runs API reply against the `required` check names.
///
/// A failure outranks a pending run: a commit that has already failed will not be deployed
/// whatever the rest says. A reply that lists fewer runs than its `total_count` (more than one
/// page) is an error, because the missing ones could fail. An empty `required` list is an error
/// too: a gate that requires nothing passes everything.
pub fn parse_check_runs(json: &str, required: &[String]) -> Result<CiState, String> {
    if required.is_empty() {
        return Err("no required checks are configured".to_owned());
    }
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
    let mut pending = false;
    let mut failed: Vec<String> = Vec::new();
    for run in runs {
        let name = run.get("name").and_then(Value::as_str).unwrap_or("?");
        let status = run.get("status").and_then(Value::as_str).unwrap_or("");
        let conclusion = run.get("conclusion").and_then(Value::as_str).unwrap_or("");
        if status != "completed" {
            pending |= required.iter().any(|r| r == name);
        } else if !conclusion_passes(conclusion) {
            failed.push(name.to_owned());
        }
    }
    let present = |name: &String| {
        runs.iter()
            .any(|run| run.get("name").and_then(Value::as_str) == Some(name.as_str()))
    };
    pending |= !required.iter().all(present);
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
    use super::{parse_check_runs, workflow_job_names, CiState};

    const PASSED: &str = include_str!("../tests/fixtures/check-runs-passed.json");
    const PENDING: &str = include_str!("../tests/fixtures/check-runs-pending.json");
    const FAILED: &str = include_str!("../tests/fixtures/check-runs-failed.json");
    /// The repository's own workflow: the required names are read from it, so a job added to it
    /// is required without a change here.
    const CI_YML: &str = include_str!("../../../.github/workflows/ci.yml");

    fn required() -> Vec<String> {
        ["gitleaks", "pre-commit hooks", "repo checks", "rust"]
            .map(str::to_owned)
            .to_vec()
    }

    fn runs(list: &[(&str, &str, &str)]) -> String {
        let items: Vec<String> = list
            .iter()
            .map(|(n, s, c)| format!(r#"{{"name":"{n}","status":"{s}","conclusion":"{c}"}}"#))
            .collect();
        format!(
            r#"{{"total_count":{},"check_runs":[{}]}}"#,
            items.len(),
            items.join(",")
        )
    }

    #[test]
    fn every_required_check_completed_and_passing_passes() {
        assert_eq!(parse_check_runs(PASSED, &required()), Ok(CiState::Passed));
    }

    #[test]
    fn a_required_check_still_going_is_pending() {
        assert_eq!(parse_check_runs(PENDING, &required()), Ok(CiState::Pending));
    }

    #[test]
    fn a_failed_run_names_itself_and_outranks_a_pending_one() {
        assert_eq!(
            parse_check_runs(FAILED, &required()),
            Ok(CiState::Failed(vec![
                "pre-commit hooks".to_owned(),
                "rust".to_owned()
            ]))
        );
    }

    #[test]
    fn no_runs_yet_is_pending() {
        let json = r#"{"total_count":0,"check_runs":[]}"#;
        assert_eq!(parse_check_runs(json, &required()), Ok(CiState::Pending));
    }

    #[test]
    fn another_apps_run_alone_never_passes() {
        // release-please can finish before Actions has created its jobs.
        let json = runs(&[("release-please", "completed", "success")]);
        assert_eq!(parse_check_runs(&json, &required()), Ok(CiState::Pending));
    }

    #[test]
    fn one_missing_required_check_is_pending_even_when_the_rest_passed() {
        let json = runs(&[
            ("gitleaks", "completed", "success"),
            ("pre-commit hooks", "completed", "success"),
            ("rust", "completed", "success"),
            ("release-please", "completed", "success"),
        ]);
        assert_eq!(parse_check_runs(&json, &required()), Ok(CiState::Pending));
    }

    #[test]
    fn an_unrequired_run_that_is_still_going_does_not_hold_the_deploy() {
        let mut list = vec![
            ("gitleaks", "completed", "success"),
            ("pre-commit hooks", "completed", "success"),
            ("repo checks", "completed", "success"),
            ("rust", "completed", "success"),
        ];
        list.push(("some app", "in_progress", ""));
        assert_eq!(
            parse_check_runs(&runs(&list), &required()),
            Ok(CiState::Passed)
        );
        list.push(("some app", "completed", "failure"));
        assert_eq!(
            parse_check_runs(&runs(&list), &required()),
            Ok(CiState::Failed(vec!["some app".to_owned()]))
        );
    }

    #[test]
    fn neutral_and_skipped_pass_and_the_rest_do_not() {
        let req = vec!["x".to_owned()];
        let run = |c: &str| runs(&[("x", "completed", c)]);
        assert_eq!(parse_check_runs(&run("neutral"), &req), Ok(CiState::Passed));
        assert_eq!(parse_check_runs(&run("skipped"), &req), Ok(CiState::Passed));
        for bad in [
            "cancelled",
            "timed_out",
            "action_required",
            "stale",
            "failure",
        ] {
            assert_eq!(
                parse_check_runs(&run(bad), &req),
                Ok(CiState::Failed(vec!["x".to_owned()])),
                "{bad}"
            );
        }
    }

    #[test]
    fn a_second_page_is_an_error_not_a_pass() {
        let json = r#"{"total_count":101,"check_runs":[{"name":"x","status":"completed","conclusion":"success"}]}"#;
        assert!(parse_check_runs(json, &["x".to_owned()]).is_err());
    }

    #[test]
    fn something_that_is_not_the_api_reply_is_an_error() {
        assert!(parse_check_runs("not json", &required()).is_err());
        assert!(parse_check_runs(r#"{"message":"Not Found"}"#, &required()).is_err());
    }

    #[test]
    fn an_empty_required_list_is_an_error_not_a_pass() {
        assert!(parse_check_runs(PASSED, &[]).is_err());
    }

    #[test]
    fn the_required_names_come_from_the_workflow_jobs() {
        let mut names = workflow_job_names(CI_YML);
        names.sort();
        assert_eq!(
            names,
            [
                "changed paths",
                "iris-claude-runs tests",
                "pre-commit hooks",
                "python",
                "repo checks",
                "rust"
            ]
        );
    }

    #[test]
    fn only_job_names_are_read_from_a_workflow() {
        let text = "name: ci\njobs:\n  a:\n    name: \"one\"\n    steps:\n      - name: not a job\n  b:\n    name: two\nenv:\n    name: no\n";
        assert_eq!(workflow_job_names(text), ["one", "two"]);
    }
}
