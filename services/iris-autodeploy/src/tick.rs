//! One tick: the gates, the deploy sequence, the rollback and the posts.
//!
//! [`crate::decide`] says whether to deploy; this module does the work through a [`Host`] and
//! keeps the state file. Nothing here touches the machine except through the host and the
//! files named in [`Paths`].

use crate::ci::{parse_check_runs, CiState};
use crate::decide::{decide, listen_wait, Decision, Facts};
use crate::deployed;
use crate::gitinfo::short;
use crate::host::{Host, Smoke, Tree};
use crate::installer;
use crate::redact;
use crate::state::{self, LastResult, State};
use std::fs;
use std::io;
use std::path::PathBuf;

/// How many titles a post lists before it says "and N more".
const TITLES_SHOWN: usize = 5;
/// The failing output a post carries: this many lines, this many characters.
const EXCERPT_LINES: usize = 12;
const EXCERPT_CHARS: usize = 1200;

/// The files the deployer reads and writes.
#[derive(Debug, Clone)]
pub struct Paths {
    /// The deployer's state file.
    pub state: PathBuf,
    /// The pause flag.
    pub paused: PathBuf,
    /// The installer's record, `deployed.json`.
    pub deployed: PathBuf,
}

/// Settings of a run.
#[derive(Debug, Clone)]
pub struct Config {
    pub paths: Paths,
    /// Plugins and skills installed under here need a gateway restart.
    pub hermes_home: PathBuf,
    /// Decide and say what would happen; post nothing, write nothing, install nothing.
    pub dry_run: bool,
    /// How long a gateway restart waits for the voice loop to go idle, and how often it looks.
    pub gateway_wait_secs: u64,
    pub gateway_poll_secs: u64,
    /// Seconds that must pass between two restarts of `iris-listen`.
    pub listen_gap_secs: u64,
}

impl Config {
    /// The values the units and the docs state: 10 minutes at 10 second steps, a 60 second gap.
    pub fn new(paths: Paths, hermes_home: PathBuf, dry_run: bool) -> Config {
        Config {
            paths,
            hermes_home,
            dry_run,
            gateway_wait_secs: 600,
            gateway_poll_secs: 10,
            listen_gap_secs: 60,
        }
    }
}

/// How the gateway restart of a deploy ended.
enum Gateway {
    Restarted,
    Pending,
    Failed(String),
}

struct Deployer<'a> {
    host: &'a dyn Host,
    cfg: &'a Config,
    state: State,
}

/// The installer's record, or `None` when there is none yet.
fn read_deployed(cfg: &Config) -> Result<Option<String>, String> {
    match fs::read_to_string(&cfg.paths.deployed) {
        Ok(text) => Ok(deployed::latest(&text)?.map(|d| d.commit)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(format!("cannot read {}: {e}", cfg.paths.deployed.display())),
    }
}

/// `1 PR: title` or `3 PRs: a; b; c`, with a cap on how many titles are listed.
fn describe_prs(titles: &[String]) -> String {
    match titles.len() {
        0 => "no pull request merge found".to_owned(),
        n => {
            let shown: Vec<&str> = titles
                .iter()
                .take(TITLES_SHOWN)
                .map(String::as_str)
                .collect();
            let more = n.saturating_sub(TITLES_SHOWN);
            let tail = if more > 0 {
                format!(" and {more} more")
            } else {
                String::new()
            };
            let noun = if n == 1 { "PR" } else { "PRs" };
            format!("{n} {noun}: {}{tail}", shown.join("; "))
        }
    }
}

impl Deployer<'_> {
    fn save(&self) -> Result<(), String> {
        if self.cfg.dry_run {
            return Ok(());
        }
        self.state.save(&self.cfg.paths.state)
    }

    /// Post `text`; a post that fails is logged and never stops a tick.
    fn post(&self, text: &str) {
        if self.cfg.dry_run {
            println!("would post: {text}");
        } else if let Err(e) = self.host.post(text) {
            eprintln!("iris-autodeploy: the Matrix post failed: {e}");
        }
    }

    /// Post a problem that stays until someone fixes it, once for each distinct text.
    fn post_problem(&mut self, text: &str) -> Result<(), String> {
        if self.state.last_problem.as_deref() != Some(text) {
            self.post(text);
            self.state.last_problem = Some(text.to_owned());
            self.save()?;
        }
        Ok(())
    }

    fn finish_pending_gateway(&mut self) -> Result<(), String> {
        if !self.state.gateway_restart_pending || self.cfg.dry_run || !self.host.is_idle() {
            return Ok(());
        }
        match self.host.restart_gateway() {
            Ok(()) => {
                self.state.gateway_restart_pending = false;
                self.save()?;
                self.post("Restarted hermes-gateway (the restart a deploy left pending).");
            }
            Err(e) => self.post_problem(&format!("Cannot restart hermes-gateway: {e}"))?,
        }
        Ok(())
    }

    fn run(&mut self) -> Result<String, String> {
        if state::is_paused(&self.cfg.paths.paused) {
            return Ok("paused (iris-autodeploy resume lifts it)".to_owned());
        }
        if let Some(problem) = self.host.checkout_problem()? {
            let text = format!("Not deploying: {problem}");
            self.post_problem(&text)?;
            return Ok(text);
        }
        if self.state.last_problem.take().is_some() {
            self.save()?;
        }
        self.host.fetch()?;
        let origin = self.host.origin_head()?;
        let deployed = read_deployed(self.cfg)?;
        self.finish_pending_gateway()?;

        let mut facts = Facts {
            paused: false,
            deployed: deployed.clone(),
            origin: origin.clone(),
            failed_sha: self.state.failed_sha.clone(),
            ci_failure_reported: self.state.ci_failure_reported.clone(),
            ci: None,
            idle: self.host.is_idle(),
        };
        let mut decision = decide(&facts);
        if decision == Decision::NeedCi {
            facts.ci = Some(parse_check_runs(&self.host.fetch_check_runs(&origin)?)?);
            decision = decide(&facts);
        }
        if decision == Decision::Deploy {
            return self.deploy(deployed, &origin);
        }
        self.wait_or_report(&decision, &origin)
    }

    /// The decisions that end the tick without a deploy: the line that says why, and the post
    /// a CI failure earns once.
    fn wait_or_report(&mut self, decision: &Decision, origin: &str) -> Result<String, String> {
        let sha = short(origin);
        match decision {
            Decision::Paused => Ok("paused".to_owned()),
            Decision::AlreadyDeployed => Ok(format!("{sha} is already deployed")),
            Decision::RememberedFailure => Ok(format!(
                "{sha} failed to deploy and was rolled back; waiting for a newer commit"
            )),
            Decision::NeedCi | Decision::Deploy => Err("internal error: no decision".to_owned()),
            Decision::CiPending => Ok(format!("{sha}: CI is not finished; waiting")),
            Decision::CiFailed { names, report } => {
                let text = format!("Not deploying {sha}: CI failed ({})", names.join(", "));
                if *report {
                    self.post(&text);
                    self.state.ci_failure_reported = Some(origin.to_owned());
                    self.save()?;
                }
                Ok(text)
            }
            Decision::Busy => Ok(format!(
                "{sha}: CI passed, the voice loop is busy; trying again next tick"
            )),
        }
    }

    /// Wait out what is left of the gap since `iris-listen` was last restarted.
    fn wait_for_listen_gap(&self) {
        let wait = listen_wait(
            self.host.now(),
            self.state.last_listen_restart,
            self.cfg.listen_gap_secs,
        );
        if wait > 0 {
            self.host.sleep(wait);
        }
    }

    /// Restart the gateway once the voice loop is idle, waiting up to the limit for that. A
    /// restart is never forced: past the limit it stays pending for a later tick.
    fn restart_gateway_when_idle(&mut self) -> Gateway {
        let mut waited = 0;
        loop {
            if self.host.is_idle() {
                return match self.host.restart_gateway() {
                    Ok(()) => Gateway::Restarted,
                    Err(e) => Gateway::Failed(e),
                };
            }
            if waited >= self.cfg.gateway_wait_secs {
                self.state.gateway_restart_pending = true;
                return Gateway::Pending;
            }
            self.host.sleep(self.cfg.gateway_poll_secs);
            waited += self.cfg.gateway_poll_secs;
        }
    }

    fn deploy(&mut self, prev: Option<String>, new: &str) -> Result<String, String> {
        let sha = short(new).to_owned();
        let titles = self.host.merged_prs(prev.as_deref(), new);
        if self.cfg.dry_run {
            return Ok(format!(
                "would deploy {sha} ({}): fast-forward, installer dry run, installer, checks",
                describe_prs(&titles)
            ));
        }
        if let Err(e) = self.host.fast_forward() {
            let text =
                format!("Not deploying {sha}: cannot fast-forward the deploy checkout ({e})");
            self.post_problem(&text)?;
            return Ok(text);
        }
        let plan = self
            .host
            .run_installer(Tree::Checkout, &["--dry-run", "--restart", "all"]);
        if !plan.ok {
            return self.fail(new, prev, "installer dry run", &plan.output, false, false);
        }
        let restarts_listen = installer::parse(&plan.output).restarts_unit("iris-listen");
        if restarts_listen {
            self.wait_for_listen_gap();
        }
        let real = self
            .host
            .run_installer(Tree::Checkout, &["--restart", "all"]);
        if restarts_listen {
            self.state.last_listen_restart = Some(self.host.now());
            self.save()?;
        }
        if !real.ok {
            return self.fail(new, prev, "installer", &real.output, true, restarts_listen);
        }
        let report = installer::parse(&real.output);
        let gateway = report
            .needs_gateway_restart(&self.cfg.hermes_home)
            .then(|| self.restart_gateway_when_idle());
        let check = self.host.deploy_check();
        if !check.ok {
            let restarted = matches!(gateway, Some(Gateway::Restarted));
            if restarted {
                // The gateway loaded the new plugins; once the old ones are back it restarts again.
                self.state.gateway_restart_pending = true;
            }
            return self.fail(
                new,
                prev,
                "deploy check",
                &check.output,
                true,
                restarts_listen,
            );
        }
        let smoke = self.host.smoke();
        self.succeed(new, &titles, &report, &gateway, &smoke)
    }

    fn succeed(
        &mut self,
        new: &str,
        titles: &[String],
        report: &installer::Report,
        gateway: &Option<Gateway>,
        smoke: &Smoke,
    ) -> Result<String, String> {
        let changed = report.changed_components();
        let components = if changed.is_empty() {
            "none".to_owned()
        } else {
            changed.join(", ")
        };
        let smoke_text = match smoke {
            Smoke::Skipped => "skipped (iris-probe is not installed)".to_owned(),
            Smoke::Ran { ok: true, summary } => summary.clone(),
            Smoke::Ran { ok: false, summary } => {
                format!("FAILED ({summary}); the deploy was not rolled back")
            }
        };
        let gateway_text = match gateway {
            None | Some(Gateway::Restarted) => String::new(),
            Some(Gateway::Pending) => {
                " The hermes-gateway restart is pending: the voice loop was busy; the next idle tick does it."
                    .to_owned()
            }
            Some(Gateway::Failed(e)) => format!(" The hermes-gateway restart failed: {e}."),
        };
        let text = format!(
            "Deployed {} ({}). Components changed: {components}. Deploy check: pass. Smoke: {smoke_text}.{gateway_text}",
            short(new),
            describe_prs(titles),
        );
        self.state.failed_sha = None;
        self.state.ci_failure_reported = None;
        self.state.last_result = Some(LastResult {
            at: self.host.now(),
            sha: new.to_owned(),
            outcome: "deployed".to_owned(),
            detail: components,
        });
        self.save()?;
        self.post(&text);
        Ok(text)
    }

    /// A deploy that failed at `step`: roll back when something was installed, remember the
    /// commit so it is not tried again, and say so with the end of the failing output.
    fn fail(
        &mut self,
        new: &str,
        prev: Option<String>,
        step: &str,
        output: &str,
        installed: bool,
        listen_restarted: bool,
    ) -> Result<String, String> {
        let (outcome, tail) = if !installed {
            (
                "failed",
                "nothing was installed, so there is nothing to roll back".to_owned(),
            )
        } else if let Some(prev) = prev.as_deref() {
            match self.roll_back(prev, listen_restarted) {
                Ok(()) => ("rolled-back", format!("rolled back to {}", short(prev))),
                Err(e) => (
                    "rollback-failed",
                    format!(
                        "ROLLBACK to {} FAILED ({e}); the installed files need a look",
                        short(prev)
                    ),
                ),
            }
        } else {
            (
                "failed",
                "no earlier deploy is recorded, so there is nothing to roll back to".to_owned(),
            )
        };
        let excerpt = redact::excerpt(output, EXCERPT_LINES, EXCERPT_CHARS);
        let text = format!(
            "Deploy of {} failed at {step}; {tail}.\nLast output:\n{excerpt}",
            short(new)
        );
        self.state.failed_sha = Some(new.to_owned());
        self.state.last_result = Some(LastResult {
            at: self.host.now(),
            sha: new.to_owned(),
            outcome: outcome.to_owned(),
            detail: format!("failed at {step}; {tail}"),
        });
        self.save()?;
        self.post(&text);
        Ok(text)
    }

    /// Install `prev` again from the deployer's own worktree. When the failed deploy restarted
    /// `iris-listen`, the rollback waits until the gap since that restart has passed.
    fn roll_back(&mut self, prev: &str, listen_restarted: bool) -> Result<(), String> {
        self.host.prepare_rollback(prev)?;
        if listen_restarted {
            self.wait_for_listen_gap();
        }
        let run = self
            .host
            .run_installer(Tree::Rollback, &["--restart", "--force-branch", "all"]);
        if listen_restarted {
            self.state.last_listen_restart = Some(self.host.now());
        }
        if run.ok {
            Ok(())
        } else {
            Err(redact::excerpt(&run.output, 3, 300).replace('\n', " | "))
        }
    }
}

/// Run one tick and say what it did in one line.
pub fn tick(host: &dyn Host, cfg: &Config) -> Result<String, String> {
    let state = State::load(&cfg.paths.state)?;
    Deployer { host, cfg, state }.run()
}

/// Days since 1970-01-01 to a civil date (Howard Hinnant's algorithm).
fn civil(days: i64) -> (i64, i64, i64) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

/// Unix seconds as `YYYY-MM-DDTHH:MM:SSZ`.
pub fn iso_utc(secs: u64) -> String {
    let secs = i64::try_from(secs).unwrap_or(i64::MAX / 2);
    let (y, m, d) = civil(secs.div_euclid(86_400));
    let rem = secs.rem_euclid(86_400);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

/// The `status` page: what is deployed, what is on `origin/master`, what CI says, and what the
/// deployer remembers. `origin/master` is as of the last fetch; status fetches nothing.
pub fn status(host: &dyn Host, cfg: &Config) -> Result<String, String> {
    let state = State::load(&cfg.paths.state)?;
    let deployed = read_deployed(cfg)?;
    let origin = host.origin_head();
    let ci = match &origin {
        Ok(sha) => host
            .fetch_check_runs(sha)
            .and_then(|json| parse_check_runs(&json))
            .map(|c: CiState| c.describe())
            .unwrap_or_else(|e| format!("unknown ({e})")),
        Err(_) => "unknown".to_owned(),
    };
    let line = |label: &str, value: String| format!("{label:<24}{value}\n");
    let mut out = String::new();
    out += &line(
        "deployed:",
        deployed.unwrap_or_else(|| "nothing recorded".to_owned()),
    );
    out += &line(
        "origin/master:",
        match origin {
            Ok(sha) => format!("{sha} (as of the last fetch)"),
            Err(e) => format!("unknown ({e})"),
        },
    );
    out += &line("CI of origin/master:", ci);
    out += &line(
        "paused:",
        if state::is_paused(&cfg.paths.paused) {
            "yes"
        } else {
            "no"
        }
        .to_owned(),
    );
    out += &line(
        "last result:",
        match &state.last_result {
            Some(r) => format!(
                "{} {} {} ({})",
                iso_utc(r.at),
                r.outcome,
                short(&r.sha),
                r.detail
            ),
            None => "none yet".to_owned(),
        },
    );
    out += &line(
        "remembered failure:",
        state.failed_sha.map_or_else(
            || "none".to_owned(),
            |s| format!("{s} (not retried until a newer commit)"),
        ),
    );
    out += &line(
        "gateway restart:",
        if state.gateway_restart_pending {
            "pending"
        } else {
            "none owed"
        }
        .to_owned(),
    );
    out += &line(
        "last problem:",
        state.last_problem.unwrap_or_else(|| "none".to_owned()),
    );
    Ok(out)
}
