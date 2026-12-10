//! Everything a tick does to the machine, behind one trait.
//!
//! The decision logic and the deploy sequence ([`crate::tick`]) call only this, so tests drive
//! them with a fake that records what was asked and answers from a script. The real
//! implementation is [`crate::system::System`].

/// Which working tree an installer run starts from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tree {
    /// The deploy checkout, on `master`.
    Checkout,
    /// The deployer's own worktree, detached at the commit to roll back to.
    Rollback,
}

/// What a command printed and whether it succeeded. `output` is standard output and error
/// together, in the order they were written.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Run {
    pub ok: bool,
    pub output: String,
}

/// What the optional smoke run came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Smoke {
    /// `iris-probe` or its suite is not there.
    Skipped,
    /// It ran; `summary` is `3/3` or whatever its last line says about the count.
    Ran { ok: bool, summary: String },
}

pub trait Host {
    /// Unix seconds.
    fn now(&self) -> u64;
    /// Wait `secs` seconds.
    fn sleep(&self, secs: u64);

    /// What is wrong with the deploy checkout (not clean, not on `master`), or `None`.
    fn checkout_problem(&self) -> Result<Option<String>, String>;
    /// `git fetch origin master`.
    fn fetch(&self) -> Result<(), String>;
    /// The commit `origin/master` names.
    fn origin_head(&self) -> Result<String, String>;
    /// The check runs of `sha`, as the API prints them.
    fn fetch_check_runs(&self, sha: &str) -> Result<String, String>;
    /// No voice request is in flight (no `.pending`, no `.speaking` in the spool).
    fn is_idle(&self) -> bool;
    /// The titles of the pull requests merged after `prev` up to `new`, oldest first.
    fn merged_prs(&self, prev: Option<&str>, new: &str) -> Vec<String>;
    /// The check names a commit must have, successful, before it is deployed: the
    /// `IRIS_AUTODEPLOY_REQUIRED_CHECKS` list when set, else the job names of `ci.yml` as `sha`
    /// has it.
    fn required_checks(&self, sha: &str) -> Result<Vec<String>, String>;
    /// `git merge --ff-only <sha>` in the checkout: exactly the commit that passed the gate, not
    /// whatever `origin/master` is by now.
    fn fast_forward(&self, sha: &str) -> Result<(), String>;
    /// Make the rollback worktree hold `sha`, detached.
    fn prepare_rollback(&self, sha: &str) -> Result<(), String>;
    /// `deploy/voice/install.sh <args>` from `tree`.
    fn run_installer(&self, tree: Tree, args: &[&str]) -> Run;
    /// `iris-listen` is active and its current run has logged a `READY` line.
    fn listener_ready(&self) -> bool;
    /// `systemctl --user is-active <unit>`.
    fn unit_active(&self, unit: &str) -> bool;
    /// The main process id of `hermes-gateway` while it is active, else `None`.
    fn gateway_pid(&self) -> Option<u32>;
    /// `systemctl --user reload hermes-gateway`: a graceful restart that lets in-flight turns finish.
    fn restart_gateway(&self) -> Result<(), String>;
    /// `iris-deploy-check --quiet`.
    fn deploy_check(&self) -> Run;
    /// `iris-probe run --suite <smoke suite>`, when both exist.
    fn smoke(&self) -> Smoke;
    /// Post one message to Matrix.
    fn post(&self, text: &str) -> Result<(), String>;
}
