//! The deploy check's output (`iris-deploy-check --quiet`), read for which checks failed.
//!
//! It prints one `PASS <name>: <detail>`, `FAIL <name>: <detail>` or `SKIP <name>: <detail>` line
//! per check and last the summary, `deploy check: fail (N checks) | fail: <name>, <name>`
//! (`deploy/voice/deploy-check.py`, `summary_line`). A deploy is rolled back when the check
//! fails, except when the only check that failed is the microphone one: a microphone that was
//! muted on purpose says nothing about whether the deploy is sound, and restarting the listener
//! again would not unmute it.

/// The check name that is a warning, not a reason to roll back.
pub const MICROPHONE: &str = "microphone";

/// The names of the checks that failed, from the `FAIL` lines. A name ends at the first `: `.
pub fn failed_checks(output: &str) -> Vec<String> {
    output
        .lines()
        .filter_map(|line| line.strip_prefix("FAIL "))
        .map(|rest| rest.split_once(": ").map_or(rest, |(name, _)| name).trim())
        .map(str::to_owned)
        .collect()
}

/// The names in the summary line's `| fail: a, b`, or `None` when there is no such line.
fn summary_failures(output: &str) -> Option<Vec<String>> {
    let line = output
        .lines()
        .rev()
        .find(|l| l.starts_with("deploy check: fail"))?;
    let (_, names) = line.split_once("| fail: ")?;
    Some(names.split(", ").map(|n| n.trim().to_owned()).collect())
}

/// The detail of the `FAIL microphone:` line, when the microphone check failed and nothing else
/// did. Both the `FAIL` lines and the summary line must say so; output that does not parse as
/// the check's own (a crash, a traceback) is never a warning.
pub fn microphone_only(output: &str) -> Option<String> {
    let failed = failed_checks(output);
    let only_mic = !failed.is_empty() && failed.iter().all(|n| n == MICROPHONE);
    let summary_agrees = summary_failures(output).is_some_and(|names| names == [MICROPHONE]);
    if !(only_mic && summary_agrees) {
        return None;
    }
    let prefix = format!("FAIL {MICROPHONE}: ");
    output
        .lines()
        .find_map(|l| l.strip_prefix(prefix.as_str()))
        .map(|detail| detail.trim().to_owned())
}

#[cfg(test)]
mod tests {
    use super::{failed_checks, microphone_only};

    /// What `iris-deploy-check --quiet` prints when only the microphone check of the
    /// microphone-state change fails (the name and the line shapes are the check's own).
    const MIC_ONLY: &str = include_str!("../tests/fixtures/deploy-check-microphone.txt");
    const MIC_AND_UNIT: &str =
        include_str!("../tests/fixtures/deploy-check-microphone-and-unit.txt");

    #[test]
    fn only_the_microphone_failing_is_a_warning_with_its_detail() {
        assert_eq!(failed_checks(MIC_ONLY), ["microphone"]);
        let detail = microphone_only(MIC_ONLY).unwrap();
        assert!(detail.starts_with("microphone silent since"), "{detail}");
    }

    #[test]
    fn the_microphone_failing_with_anything_else_is_a_failure() {
        assert_eq!(
            failed_checks(MIC_AND_UNIT),
            ["unit iris-tts.service", "microphone"]
        );
        assert_eq!(microphone_only(MIC_AND_UNIT), None);
    }

    #[test]
    fn output_that_is_not_the_checks_own_is_never_a_warning() {
        assert_eq!(microphone_only(""), None);
        assert_eq!(
            microphone_only("Traceback (most recent call last):\n"),
            None
        );
        // A FAIL line without the summary line (a run cut off), and the reverse.
        assert_eq!(microphone_only("FAIL microphone: muted\n"), None);
        assert_eq!(
            microphone_only("deploy check: fail (3 checks) | fail: microphone\n"),
            None
        );
        assert_eq!(microphone_only("deploy check: pass (3 checks)\n"), None);
    }

    #[test]
    fn a_check_that_merely_starts_with_the_word_is_not_the_microphone() {
        let out =
            "FAIL microphone level: low\ndeploy check: fail (2 checks) | fail: microphone level\n";
        assert_eq!(microphone_only(out), None);
    }
}
