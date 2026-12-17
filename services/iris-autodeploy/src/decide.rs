//! The decision of one tick, as a pure function of what the tick found.
//!
//! The gates run in a fixed order, and the first that stops the tick wins: paused, already
//! deployed, a deploy of this commit that failed before, CI, then the voice loop being idle.
//! CI is read only when the earlier gates let the tick get that far, so [`decide`] first answers
//! [`Decision::NeedCi`] and is called again with the CI state.

use crate::ci::CiState;

/// Everything the decision depends on.
#[derive(Debug, Clone)]
pub struct Facts {
    pub paused: bool,
    /// The commit the installer last recorded, if any.
    pub deployed: Option<String>,
    /// `origin/master` after the fetch.
    pub origin: String,
    /// A commit whose deploy failed and was rolled back; it is not tried again.
    pub failed_sha: Option<String>,
    /// The commit whose CI failure has been posted already.
    pub ci_failure_reported: Option<String>,
    /// The CI state of `origin`, once it has been read.
    pub ci: Option<CiState>,
    /// No voice request is in flight.
    pub idle: bool,
}

/// What the tick does.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Decision {
    Paused,
    AlreadyDeployed,
    /// `origin` is the commit whose deploy failed; it waits for a newer commit.
    RememberedFailure,
    /// Every earlier gate passed; read CI and decide again.
    NeedCi,
    CiPending,
    /// CI failed; `report` says whether this is the first time for this commit.
    CiFailed {
        names: Vec<String>,
        report: bool,
    },
    Busy,
    Deploy,
}

/// Decide what to do. `facts.ci` of `None` means CI has not been read yet.
pub fn decide(facts: &Facts) -> Decision {
    if facts.paused {
        return Decision::Paused;
    }
    if facts.deployed.as_deref() == Some(facts.origin.as_str()) {
        return Decision::AlreadyDeployed;
    }
    if facts.failed_sha.as_deref() == Some(facts.origin.as_str()) {
        return Decision::RememberedFailure;
    }
    match &facts.ci {
        None => Decision::NeedCi,
        Some(CiState::Pending) => Decision::CiPending,
        Some(CiState::Failed(names)) => Decision::CiFailed {
            names: names.clone(),
            report: facts.ci_failure_reported.as_deref() != Some(facts.origin.as_str()),
        },
        Some(CiState::Passed) if !facts.idle => Decision::Busy,
        Some(CiState::Passed) => Decision::Deploy,
    }
}

/// How many seconds to wait before restarting `iris-listen` again: the EMEET microphone
/// firmware hangs when the listener restarts twice in quick succession, so `gap` seconds must
/// pass after the last restart. Zero when there was none or enough time has passed.
pub fn listen_wait(now: u64, last_restart: Option<u64>, gap: u64) -> u64 {
    match last_restart {
        Some(last) => (last.saturating_add(gap)).saturating_sub(now).min(gap),
        None => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::{decide, listen_wait, Decision, Facts};
    use crate::ci::CiState;

    fn facts() -> Facts {
        Facts {
            paused: false,
            deployed: Some("old".into()),
            origin: "new".into(),
            failed_sha: None,
            ci_failure_reported: None,
            ci: Some(CiState::Passed),
            idle: true,
        }
    }

    #[test]
    fn a_new_green_commit_on_an_idle_loop_deploys() {
        assert_eq!(decide(&facts()), Decision::Deploy);
    }

    #[test]
    fn nothing_deployed_yet_deploys() {
        let f = Facts {
            deployed: None,
            ..facts()
        };
        assert_eq!(decide(&f), Decision::Deploy);
    }

    #[test]
    fn paused_beats_everything() {
        let f = Facts {
            paused: true,
            deployed: Some("new".into()),
            ..facts()
        };
        assert_eq!(decide(&f), Decision::Paused);
    }

    #[test]
    fn the_deployed_commit_is_left_alone_without_reading_ci() {
        let f = Facts {
            deployed: Some("new".into()),
            ci: None,
            ..facts()
        };
        assert_eq!(decide(&f), Decision::AlreadyDeployed);
    }

    #[test]
    fn a_failed_deploy_is_not_retried_until_a_newer_commit_lands() {
        let f = Facts {
            failed_sha: Some("new".into()),
            ci: None,
            ..facts()
        };
        assert_eq!(decide(&f), Decision::RememberedFailure);
        let newer = Facts {
            failed_sha: Some("new".into()),
            origin: "newer".into(),
            ..facts()
        };
        assert_eq!(decide(&newer), Decision::Deploy);
    }

    #[test]
    fn ci_is_read_only_when_the_earlier_gates_pass() {
        let f = Facts {
            ci: None,
            ..facts()
        };
        assert_eq!(decide(&f), Decision::NeedCi);
    }

    #[test]
    fn pending_ci_waits() {
        let f = Facts {
            ci: Some(CiState::Pending),
            ..facts()
        };
        assert_eq!(decide(&f), Decision::CiPending);
    }

    #[test]
    fn failed_ci_reports_once_per_commit() {
        let failed = Some(CiState::Failed(vec!["rust".into()]));
        let first = Facts {
            ci: failed.clone(),
            ..facts()
        };
        assert_eq!(
            decide(&first),
            Decision::CiFailed {
                names: vec!["rust".into()],
                report: true
            }
        );
        let again = Facts {
            ci: failed.clone(),
            ci_failure_reported: Some("new".into()),
            ..facts()
        };
        assert_eq!(
            decide(&again),
            Decision::CiFailed {
                names: vec!["rust".into()],
                report: false
            }
        );
        let other_commit = Facts {
            ci: failed,
            ci_failure_reported: Some("older".into()),
            ..facts()
        };
        assert!(matches!(
            decide(&other_commit),
            Decision::CiFailed { report: true, .. }
        ));
    }

    #[test]
    fn a_busy_voice_loop_waits_even_with_green_ci() {
        let f = Facts {
            idle: false,
            ..facts()
        };
        assert_eq!(decide(&f), Decision::Busy);
    }

    #[test]
    fn busy_does_not_hide_a_ci_failure() {
        let f = Facts {
            idle: false,
            ci: Some(CiState::Failed(vec!["rust".into()])),
            ..facts()
        };
        assert!(matches!(decide(&f), Decision::CiFailed { .. }));
    }

    #[test]
    fn the_listener_is_not_restarted_twice_within_the_gap() {
        assert_eq!(listen_wait(100, None, 60), 0);
        assert_eq!(listen_wait(100, Some(100), 60), 60);
        assert_eq!(listen_wait(130, Some(100), 60), 30);
        assert_eq!(listen_wait(160, Some(100), 60), 0);
        assert_eq!(listen_wait(1000, Some(100), 60), 0);
        // A clock that moved back never waits longer than the gap.
        assert_eq!(listen_wait(50, Some(100), 60), 60);
    }
}
