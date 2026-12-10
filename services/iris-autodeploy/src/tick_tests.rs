//! The tick against a fake host: what it does for each combination of gates, and the order of
//! the calls it makes.

use crate::host::{Host, Run, Smoke, Tree};
use crate::tick::{iso_utc, status, tick, Config, Paths};
use iris_core::scratch::Scratch;
use std::cell::{Cell, RefCell};
use std::collections::VecDeque;
use std::path::PathBuf;

const OLD: &str = "1111111111111111111111111111111111111111";
const NEW: &str = "2222222222222222222222222222222222222222";
const NEWER: &str = "3333333333333333333333333333333333333333";
const GREEN: &str = include_str!("../tests/fixtures/check-runs-passed.json");
const PENDING: &str = include_str!("../tests/fixtures/check-runs-pending.json");
const RED: &str = include_str!("../tests/fixtures/check-runs-failed.json");
const DRY_RUN: &str = include_str!("../tests/fixtures/install-dry-run.txt");
const REAL_RUN: &str = include_str!("../tests/fixtures/install-real-run.txt");
const MIC_ONLY: &str = include_str!("../tests/fixtures/deploy-check-microphone.txt");
const MIC_AND_UNIT: &str = include_str!("../tests/fixtures/deploy-check-microphone-and-unit.txt");
/// A dry run in which nothing restarts the listener.
const PLAN_NO_LISTEN: &str = "== learn\n+ install -m 0755 /x/a /home/u/.local/bin/iris-learn\n+ sync\nDry run: nothing was changed.\n";

fn ok(output: &str) -> Run {
    Run {
        ok: true,
        output: output.to_owned(),
    }
}

fn bad(output: &str) -> Run {
    Run {
        ok: false,
        output: output.to_owned(),
    }
}

/// A check-runs reply that lists one successful run named `name` and says `total` exist.
fn check_runs(total: u32, name: &str) -> String {
    format!(
        r#"{{"total_count":{total},"check_runs":[{{"name":"{name}","status":"completed","conclusion":"success"}}]}}"#
    )
}

/// A host that records every call and answers from fields the test sets.
struct Fake {
    calls: RefCell<Vec<String>>,
    posts: RefCell<Vec<String>>,
    clock: Cell<u64>,
    problem: RefCell<Option<String>>,
    origin: RefCell<String>,
    ci: RefCell<String>,
    idle: RefCell<VecDeque<bool>>,
    idle_after: Cell<bool>,
    titles: RefCell<Vec<String>>,
    ff: RefCell<Result<(), String>>,
    plan: RefCell<Run>,
    /// What the dry run says before the build (an old binary): used until `--build-only` ran.
    plan_before_build: RefCell<Option<Run>>,
    built: Cell<bool>,
    build: RefCell<Run>,
    real: RefCell<Run>,
    rollback: RefCell<Run>,
    check: RefCell<Run>,
    /// The deploy check after the rollback, when it differs from `check`.
    rollback_check: RefCell<Option<Run>>,
    checks_run: Cell<u32>,
    smoke: RefCell<Smoke>,
    gateway: RefCell<Result<(), String>>,
    /// `listener_ready` answers from here, then `true`.
    ready: RefCell<VecDeque<bool>>,
    /// The gateway is reloaded: its pid changes after this many more looks, or never.
    reloaded: Cell<bool>,
    drain_looks: Cell<u32>,
    gateway_stays: Cell<bool>,
    required: RefCell<Result<Vec<String>, String>>,
}

impl Fake {
    fn new() -> Fake {
        Fake {
            calls: RefCell::default(),
            posts: RefCell::default(),
            clock: Cell::new(10_000),
            problem: RefCell::new(None),
            origin: RefCell::new(NEW.to_owned()),
            ci: RefCell::new(GREEN.to_owned()),
            idle: RefCell::default(),
            idle_after: Cell::new(true),
            titles: RefCell::new(vec!["feat(lamp): dusk lamp".to_owned()]),
            ff: RefCell::new(Ok(())),
            plan: RefCell::new(ok(DRY_RUN)),
            plan_before_build: RefCell::new(None),
            built: Cell::new(false),
            build: RefCell::new(ok("Built: nothing was installed, recorded or restarted.")),
            real: RefCell::new(ok(REAL_RUN)),
            rollback: RefCell::new(ok("== listen\n")),
            check: RefCell::new(ok("all good")),
            rollback_check: RefCell::new(None),
            checks_run: Cell::new(0),
            smoke: RefCell::new(Smoke::Skipped),
            gateway: RefCell::new(Ok(())),
            ready: RefCell::default(),
            reloaded: Cell::new(false),
            drain_looks: Cell::new(0),
            gateway_stays: Cell::new(false),
            required: RefCell::new(Ok(["gitleaks", "pre-commit hooks", "repo checks", "rust"]
                .map(str::to_owned)
                .to_vec())),
        }
    }

    fn log(&self, call: &str) {
        self.calls.borrow_mut().push(call.to_owned());
    }

    fn calls(&self) -> Vec<String> {
        self.calls.borrow().clone()
    }

    fn called(&self, prefix: &str) -> usize {
        self.calls()
            .iter()
            .filter(|c| c.starts_with(prefix))
            .count()
    }

    /// How many calls changed the machine: a fast-forward, an installer run, a restart.
    fn changes(&self) -> usize {
        self.called("fast_forward") + self.called("installer") + self.called("restart")
    }

    /// The position of the installer run `--restart all` in the checkout.
    fn real_install_at(&self) -> usize {
        let calls = self.calls();
        calls
            .iter()
            .position(|c| c == "installer Checkout --restart all")
            .unwrap_or(usize::MAX)
    }

    fn posts(&self) -> Vec<String> {
        self.posts.borrow().clone()
    }

    /// The position of the first call that starts with `prefix`.
    fn position(&self, prefix: &str) -> usize {
        self.calls()
            .iter()
            .position(|c| c.starts_with(prefix))
            .unwrap_or_else(|| panic!("no call {prefix:?} in {:?}", self.calls()))
    }
}

impl Host for Fake {
    fn now(&self) -> u64 {
        self.clock.get()
    }
    fn sleep(&self, secs: u64) {
        self.log(&format!("sleep {secs}"));
        self.clock.set(self.clock.get() + secs);
    }
    fn checkout_problem(&self) -> Result<Option<String>, String> {
        self.log("checkout_problem");
        Ok(self.problem.borrow().clone())
    }
    fn fetch(&self) -> Result<(), String> {
        self.log("fetch");
        Ok(())
    }
    fn origin_head(&self) -> Result<String, String> {
        Ok(self.origin.borrow().clone())
    }
    fn fetch_check_runs(&self, _sha: &str) -> Result<String, String> {
        self.log("check_runs");
        Ok(self.ci.borrow().clone())
    }
    fn is_idle(&self) -> bool {
        self.log("is_idle");
        self.idle
            .borrow_mut()
            .pop_front()
            .unwrap_or(self.idle_after.get())
    }
    fn merged_prs(&self, _prev: Option<&str>, _new: &str) -> Vec<String> {
        self.titles.borrow().clone()
    }
    fn required_checks(&self, _sha: &str) -> Result<Vec<String>, String> {
        self.required.borrow().clone()
    }
    fn fast_forward(&self, sha: &str) -> Result<(), String> {
        self.log(&format!("fast_forward {sha}"));
        self.ff.borrow().clone()
    }
    fn prepare_rollback(&self, sha: &str) -> Result<(), String> {
        self.log(&format!("prepare_rollback {sha}"));
        Ok(())
    }
    fn run_installer(&self, tree: Tree, args: &[&str]) -> Run {
        self.log(&format!("installer {tree:?} {}", args.join(" ")));
        if args.contains(&"--build-only") {
            self.built.set(true);
            return self.build.borrow().clone();
        }
        match (tree, args.contains(&"--dry-run")) {
            (Tree::Rollback, _) => self.rollback.borrow().clone(),
            (_, true) => match self.plan_before_build.borrow().clone() {
                Some(stale) if !self.built.get() => stale,
                _ => self.plan.borrow().clone(),
            },
            (_, false) => self.real.borrow().clone(),
        }
    }
    fn listener_ready(&self) -> bool {
        self.ready.borrow_mut().pop_front().unwrap_or(true)
    }
    fn unit_active(&self, _unit: &str) -> bool {
        true
    }
    fn gateway_pid(&self) -> Option<u32> {
        if !self.reloaded.get() || self.gateway_stays.get() {
            return Some(100);
        }
        if self.drain_looks.get() > 0 {
            self.drain_looks.set(self.drain_looks.get() - 1);
            return None;
        }
        Some(200)
    }
    fn restart_gateway(&self) -> Result<(), String> {
        self.log("restart_gateway");
        self.reloaded.set(true);
        self.gateway.borrow().clone()
    }
    fn deploy_check(&self) -> Run {
        self.log("deploy_check");
        self.checks_run.set(self.checks_run.get() + 1);
        match self.rollback_check.borrow().clone() {
            Some(after) if self.called("installer Rollback") > 0 => after,
            _ => self.check.borrow().clone(),
        }
    }
    fn smoke(&self) -> Smoke {
        self.log("smoke");
        self.smoke.borrow().clone()
    }
    fn post(&self, text: &str) -> Result<(), String> {
        self.posts.borrow_mut().push(text.to_owned());
        Ok(())
    }
}

/// A data directory with `deployed.json` recording `OLD`.
struct Setup {
    dir: Scratch,
}

impl Setup {
    fn new() -> Setup {
        let dir = Scratch::new("autodeploy-tick").unwrap();
        let record = format!(
            r#"{{"components":{{"listen":{{"commit":"{OLD}","branch":"master","dirty":false,"installed_at":"2026-12-01T00:00:00Z"}}}}}}"#
        );
        std::fs::write(dir.join("deployed.json"), record).unwrap();
        Setup { dir }
    }

    /// What the installer does after a deploy: record `sha` as installed.
    fn record(&self, sha: &str) {
        let record = format!(
            r#"{{"components":{{"listen":{{"commit":"{sha}","branch":"master","dirty":false,"installed_at":"2026-12-10T00:00:00Z"}}}}}}"#
        );
        std::fs::write(self.dir.join("deployed.json"), record).unwrap();
    }

    fn config(&self, dry_run: bool) -> Config {
        let paths = Paths {
            state: self.dir.join("autodeploy/state.json"),
            paused: self.dir.join("autodeploy/paused"),
            deployed: self.dir.join("deployed.json"),
        };
        Config::new(paths, PathBuf::from("/home/u/.hermes"), dry_run)
    }

    /// The state file says the deployer restarted `iris-listen` `secs` seconds before `h`'s clock.
    fn listener_restarted_ago(&self, h: &Fake, secs: u64) {
        let state = crate::state::State {
            last_listen_restart: Some(h.now() - secs),
            ..Default::default()
        };
        state.save(&self.config(false).paths.state).unwrap();
    }

    fn state_text(&self) -> String {
        std::fs::read_to_string(self.dir.join("autodeploy/state.json")).unwrap_or_default()
    }
}

#[test]
fn a_green_new_commit_deploys_in_order_and_posts_once() {
    let (s, h) = (Setup::new(), Fake::new());
    let line = tick(&h, &s.config(false)).unwrap();
    assert_eq!(
        h.calls(),
        [
            "checkout_problem",
            "fetch",
            "is_idle",
            "check_runs",
            // exactly the commit that passed the gate, not whatever origin/master is by now
            &format!("fast_forward {NEW}"),
            "installer Checkout --build-only all",
            "installer Checkout --dry-run --restart all",
            // idle is looked at right before the run that restarts, after the build and the plan
            "is_idle",
            // the fixture's dry run restarts iris-listen, and nothing was restarted before
            "installer Checkout --restart all",
            "is_idle",
            "restart_gateway",
            "deploy_check",
            "smoke",
        ]
    );
    assert_eq!(h.posts().len(), 1);
    let post = &h.posts()[0];
    assert_eq!(
        post.as_str(),
        "Deployed 2222222 (1 PR: feat(lamp): dusk lamp). Components changed: hermes-plugins, hermes-skills, learn. \
         Deploy check: pass. Smoke: skipped (iris-probe is not installed)."
    );
    assert_eq!(line, *post);
    assert!(s.state_text().contains("\"outcome\": \"deployed\""));
}

#[test]
fn the_listener_restart_is_recorded_so_a_rollback_can_wait_for_the_gap() {
    let (s, h) = (Setup::new(), Fake::new());
    tick(&h, &s.config(false)).unwrap();
    assert!(s.state_text().contains("\"last_listen_restart\": 10000"));
}

#[test]
fn a_deploy_that_restarts_the_listener_waits_out_the_gap_since_its_last_restart() {
    let (s, h) = (Setup::new(), Fake::new());
    s.listener_restarted_ago(&h, 10);
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let real = h.real_install_at();
    assert_eq!(calls[real - 2], "sleep 50", "{calls:?}");
    assert_eq!(calls[real - 1], "is_idle", "{calls:?}");
}

#[test]
fn nothing_happens_when_the_commit_is_already_deployed() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.origin.borrow_mut() = OLD.to_owned();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(
        h.called("check_runs"),
        0,
        "CI is not read for a deployed commit"
    );
    assert_eq!(h.called("installer"), 0);
    assert!(h.posts().is_empty());
}

#[test]
fn a_pause_stops_the_tick_before_it_touches_anything() {
    let (s, h) = (Setup::new(), Fake::new());
    crate::state::pause(&s.config(false).paths.paused).unwrap();
    let line = tick(&h, &s.config(false)).unwrap();
    assert!(line.starts_with("paused"));
    assert!(h.calls().is_empty());
}

#[test]
fn pending_ci_waits_without_a_post() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ci.borrow_mut() = PENDING.to_owned();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("fast_forward") + h.called("installer"), 0);
    assert!(h.posts().is_empty());
}

#[test]
fn failed_ci_posts_once_and_a_later_tick_stays_quiet() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ci.borrow_mut() = RED.to_owned();
    tick(&h, &s.config(false)).unwrap();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(
        h.posts(),
        ["Not deploying 2222222: CI failed (pre-commit hooks, rust)"]
    );
    assert_eq!(h.called("installer"), 0);
    // A re-run that turns green deploys the same commit.
    *h.ci.borrow_mut() = GREEN.to_owned();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer"), 3);
}

#[test]
fn a_busy_voice_loop_defers_the_deploy_and_touches_no_service() {
    let (s, h) = (Setup::new(), Fake::new());
    h.idle_after.set(false);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.changes(), 0);
    assert!(h.posts().is_empty());
}

#[test]
fn a_dirty_checkout_is_refused_and_posted_once_for_the_same_problem() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.problem.borrow_mut() = Some("the deploy checkout has uncommitted changes".to_owned());
    tick(&h, &s.config(false)).unwrap();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 1);
    assert_eq!(h.called("fetch"), 0);
    // A different problem is a new post; fixing it clears the memory, so it can be posted again.
    *h.problem.borrow_mut() = Some("the deploy checkout is on branch x, not master".to_owned());
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 2);
    *h.problem.borrow_mut() = None;
    *h.ci.borrow_mut() = PENDING.to_owned();
    tick(&h, &s.config(false)).unwrap();
    *h.problem.borrow_mut() = Some("the deploy checkout is on branch x, not master".to_owned());
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 3);
}

#[test]
fn a_checkout_that_cannot_fast_forward_is_a_problem_and_installs_nothing() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ff.borrow_mut() = Err("not possible to fast-forward".to_owned());
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer"), 0);
    assert_eq!(h.posts().len(), 1);
    assert!(h.posts()[0].contains("cannot fast-forward"));
}

#[test]
fn a_failed_installer_rolls_back_from_the_second_tree_and_remembers_the_commit() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.real.borrow_mut() =
        bad("building\nerror: could not compile `iris-listen`\nAPI_TOKEN=hunter2");
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    assert!(calls.contains(&format!("prepare_rollback {OLD}")));
    assert!(calls.contains(&"installer Rollback --restart --force-branch all".to_owned()));
    // Only the check after the rollback ran; the failed deploy was never checked or reloaded.
    assert_eq!(h.called("deploy_check"), 1);
    assert_eq!(h.called("restart_gateway"), 0);
    let post = &h.posts()[0];
    assert!(post.starts_with(
        "Deploy of 2222222 failed at installer; rolled back to 1111111; deploy check after the rollback: pass."
    ));
    assert!(post.contains("could not compile `iris-listen`"));
    assert!(
        !post.contains("hunter2"),
        "a secret reached the post: {post}"
    );
    assert!(s.state_text().contains(NEW));
    // The same commit is not tried again; a newer one is.
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("fast_forward"), 1);
    assert_eq!(h.posts().len(), 1);
    *h.origin.borrow_mut() = NEWER.to_owned();
    *h.real.borrow_mut() = ok(REAL_RUN);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("fast_forward"), 2);
    assert!(h.posts()[1].starts_with("Deployed 3333333"));
}

#[test]
fn a_failed_deploy_check_rolls_back_and_the_rollback_waits_out_the_listener_gap() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("listener READY missing");
    *h.rollback_check.borrow_mut() = Some(ok("all good"));
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let real = h.real_install_at();
    let rollback = h.position("installer Rollback");
    assert!(real < rollback);
    // Nothing took time, so the whole 60 s gap is slept before iris-listen could restart again.
    assert!(
        calls[real..rollback].contains(&"sleep 60".to_owned()),
        "{calls:?}"
    );
    let post = &h.posts()[0];
    assert!(post.starts_with(
        "Deploy of 2222222 failed at deploy check; rolled back to 1111111; deploy check after the rollback: pass."
    ));
    assert!(post.contains("listener READY missing"));
    // The gateway loaded the new plugins, so it is owed another restart.
    assert!(s.state_text().contains("\"gateway_restart_pending\": true"));
}

#[test]
fn the_rollback_does_not_wait_when_the_listener_was_not_restarted() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.plan.borrow_mut() = ok(PLAN_NO_LISTEN);
    *h.check.borrow_mut() = bad("nope");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("sleep"), 0);
    assert_eq!(h.called("installer Rollback"), 1);
}

#[test]
fn a_failed_dry_run_installs_and_rolls_back_nothing() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.plan.borrow_mut() = bad("error: no such component");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer"), 2);
    assert!(h.posts()[0].starts_with(
        "Deploy of 2222222 failed at installer dry run; nothing was installed, so there is nothing to roll back."
    ));
    assert!(s.state_text().contains(NEW));
}

#[test]
fn a_failed_rollback_says_so() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.real.borrow_mut() = bad("boom");
    *h.rollback.borrow_mut() = bad("error: cargo failed");
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[0].contains("ROLLBACK to 1111111 FAILED"));
    assert!(s.state_text().contains("rollback-failed"));
}

#[test]
fn with_no_earlier_deploy_there_is_nothing_to_roll_back_to() {
    let (s, h) = (Setup::new(), Fake::new());
    std::fs::remove_file(s.dir.join("deployed.json")).unwrap();
    *h.check.borrow_mut() = bad("nope");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer Rollback"), 0);
    assert!(h.posts()[0].contains("no earlier deploy is recorded"));
}

#[test]
fn the_gateway_waits_for_idle_and_restarts_once() {
    let (s, h) = (Setup::new(), Fake::new());
    // The gate, the look before the installer, then three busy looks, then idle.
    *h.idle.borrow_mut() = VecDeque::from([true, true, false, false, false, true]);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("sleep 10"), 3);
    assert_eq!(h.called("restart_gateway"), 1);
}

#[test]
fn a_gateway_that_stays_busy_is_left_pending_and_never_forced() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.idle.borrow_mut() = VecDeque::from([true, true]);
    h.idle_after.set(false);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("restart_gateway"), 0);
    assert_eq!(h.called("sleep 10"), 60);
    assert!(h.posts()[0].contains("The hermes-gateway restart is pending"));
    assert!(s.state_text().contains("\"gateway_restart_pending\": true"));
    // The next tick that finds the loop idle does the restart and posts it. The installer has
    // recorded the new commit by then.
    s.record(NEW);
    h.idle_after.set(true);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("restart_gateway"), 1);
    assert!(h.posts()[1].starts_with("Restarted hermes-gateway"));
    assert!(s
        .state_text()
        .contains("\"gateway_restart_pending\": false"));
}

#[test]
fn no_gateway_restart_when_only_other_components_changed() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.real.borrow_mut() = ok("== learn\ninstalled  /home/u/.local/bin/iris-learn\n");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("restart_gateway"), 0);
}

#[test]
fn a_failed_smoke_run_is_reported_loudly_and_does_not_roll_back() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.smoke.borrow_mut() = Smoke::Ran {
        ok: false,
        summary: "2/3".to_owned(),
    };
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer Rollback"), 0);
    assert!(h.posts()[0].contains("Smoke: FAILED (2/3); the deploy was not rolled back."));
}

#[test]
fn a_passing_smoke_run_reports_its_count() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.smoke.borrow_mut() = Smoke::Ran {
        ok: true,
        summary: "3/3".to_owned(),
    };
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[0].ends_with("Deploy check: pass. Smoke: 3/3."));
}

#[test]
fn many_pull_requests_list_five_titles_and_count_the_rest() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.titles.borrow_mut() = (1..=7).map(|n| format!("t{n}")).collect();
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[0].contains("(7 PRs: t1; t2; t3; t4; t5 and 2 more)"));
}

#[test]
fn a_dry_run_decides_and_changes_nothing() {
    let (s, h) = (Setup::new(), Fake::new());
    let line = tick(&h, &s.config(true)).unwrap();
    assert!(line.starts_with("would deploy 2222222 (1 PR: feat(lamp): dusk lamp)"));
    assert_eq!(h.changes(), 0);
    assert!(h.posts().is_empty());
    assert_eq!(s.state_text(), "");
}

#[test]
fn status_tells_the_story() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.real.borrow_mut() = bad("boom");
    tick(&h, &s.config(false)).unwrap();
    let page = status(&h, &s.config(false)).unwrap();
    assert!(
        page.contains(&format!("deployed:               {OLD}")),
        "{page}"
    );
    assert!(
        page.contains(&format!(
            "origin/master:          {NEW} (as of the last fetch)"
        )),
        "{page}"
    );
    assert!(page.contains("CI of origin/master:    passed"), "{page}");
    assert!(page.contains("paused:                 no"), "{page}");
    assert!(page.contains("rolled-back 2222222"), "{page}");
    assert!(
        page.contains(&format!("remembered failure:     {NEW}")),
        "{page}"
    );
    crate::state::pause(&s.config(false).paths.paused).unwrap();
    assert!(status(&h, &s.config(false))
        .unwrap()
        .contains("paused:                 yes"));
}

#[test]
fn iso_times_are_utc() {
    assert_eq!(iso_utc(0), "1970-01-01T00:00:00Z");
    assert_eq!(iso_utc(1_765_000_000), "2025-12-06T05:46:40Z");
    assert_eq!(iso_utc(951_782_400), "2000-02-29T00:00:00Z");
}

// ---- the restart-safety order and the review findings ----

#[test]
fn the_build_comes_first_so_a_rust_only_listener_change_is_seen_by_the_plan() {
    let (s, h) = (Setup::new(), Fake::new());
    // Before the build the installer sees the old binary and plans no listener restart; after it
    // does. The deploy must act on the second.
    *h.plan_before_build.borrow_mut() = Some(ok(PLAN_NO_LISTEN));
    s.listener_restarted_ago(&h, 10);
    tick(&h, &s.config(false)).unwrap();
    assert!(
        h.called("sleep 50") == 1,
        "the gap was skipped: {:?}",
        h.calls()
    );
    assert!(s.state_text().contains("\"last_listen_restart\": 10050"));
}

#[test]
fn a_failed_build_installs_nothing_rolls_nothing_back_and_remembers_the_commit() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.build.borrow_mut() = bad("error: could not compile `iris-listen`");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer"), 1, "only the build ran");
    assert_eq!(h.called("prepare_rollback"), 0);
    assert!(h.posts()[0].starts_with(
        "Deploy of 2222222 failed at build; nothing was installed, so there is nothing to roll back."
    ));
    assert!(s.state_text().contains(NEW));
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(
        h.called("fast_forward"),
        1,
        "the same commit is not retried"
    );
    assert_eq!(h.posts().len(), 1);
}

#[test]
fn a_busy_loop_at_install_time_installs_nothing_and_the_next_tick_deploys() {
    let (s, h) = (Setup::new(), Fake::new());
    // The gate sees idle; the loop is busy for the whole wait before the installer.
    *h.idle.borrow_mut() = VecDeque::from([true]);
    h.idle_after.set(false);
    let line = tick(&h, &s.config(false)).unwrap();
    assert!(line.contains("stayed busy"), "{line}");
    assert_eq!(h.called("installer Checkout --restart all"), 0);
    assert_eq!(h.called("sleep 10"), 60);
    assert!(h.posts().is_empty());
    assert!(
        !s.state_text().contains(NEW),
        "a busy loop is not a failed deploy"
    );
    h.idle_after.set(true);
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[0].starts_with("Deployed 2222222"));
}

#[test]
fn the_deploy_waits_for_the_listener_ready_line_before_the_check() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ready.borrow_mut() = VecDeque::from([false, false, true]);
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let real = h.real_install_at();
    let check = calls.iter().position(|c| c == "deploy_check").unwrap();
    assert_eq!(h.called("sleep 3"), 2);
    assert!(
        calls[real..check]
            .iter()
            .filter(|c| *c == "sleep 3")
            .count()
            == 2
    );
    assert!(h.posts()[0].starts_with("Deployed 2222222"));
}

#[test]
fn a_listener_that_never_says_ready_is_waited_for_a_bounded_time_and_then_rolled_back() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ready.borrow_mut() = VecDeque::from(vec![false; 100]);
    *h.check.borrow_mut() =
        bad("FAIL listener READY and HOTWORDS on: no READY line since the last start");
    *h.rollback_check.borrow_mut() = Some(ok("all good"));
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let check = calls.iter().position(|c| c == "deploy_check").unwrap();
    let looks = calls[..check].iter().filter(|c| *c == "sleep 3").count();
    assert_eq!(looks, 15, "45 seconds in 3 second looks: {calls:?}");
    assert!(h.posts()[0].contains("failed at deploy check; rolled back to 1111111"));
}

#[test]
fn a_listener_that_was_not_restarted_is_not_waited_for() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.plan.borrow_mut() = ok(PLAN_NO_LISTEN);
    *h.ready.borrow_mut() = VecDeque::from(vec![false; 100]);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("sleep"), 0);
    assert!(h.posts()[0].starts_with("Deployed 2222222"));
}

#[test]
fn the_check_waits_for_the_reloaded_gateway_to_be_a_new_process() {
    let (s, h) = (Setup::new(), Fake::new());
    h.drain_looks.set(4);
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let reload = calls.iter().position(|c| c == "restart_gateway").unwrap();
    let check = calls.iter().position(|c| c == "deploy_check").unwrap();
    assert_eq!(
        calls[reload..check]
            .iter()
            .filter(|c| *c == "sleep 3")
            .count(),
        4,
        "{calls:?}"
    );
    assert!(h.posts()[0].starts_with("Deployed 2222222"));
    assert!(!h.posts()[0].contains("gateway restart failed"));
}

#[test]
fn a_gateway_that_does_not_come_back_is_said_so_and_the_check_still_runs() {
    let (s, h) = (Setup::new(), Fake::new());
    h.gateway_stays.set(true);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("sleep 3"), 40);
    assert_eq!(h.called("deploy_check"), 1);
    assert!(h.posts()[0]
        .contains("The hermes-gateway restart failed: hermes-gateway was not running again"));
}

#[test]
fn a_rollback_enforces_the_listener_gap_even_when_the_deploy_did_not_restart_it() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.plan.borrow_mut() = ok(PLAN_NO_LISTEN);
    *h.check.borrow_mut() = bad("nope");
    *h.rollback_check.borrow_mut() = Some(ok("all good"));
    // Something else restarted the listener 20 seconds ago.
    s.listener_restarted_ago(&h, 20);
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let rollback = h.position("installer Rollback");
    assert!(
        calls[..rollback].contains(&"sleep 40".to_owned()),
        "{calls:?}"
    );
}

#[test]
fn a_rollback_looks_for_idle_right_before_it_installs() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("nope");
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let rollback = h.position("installer Rollback");
    assert_eq!(calls[rollback - 1], "is_idle", "{calls:?}");
}

#[test]
fn a_busy_loop_does_not_stop_a_rollback_but_the_post_says_so() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("nope");
    // Idle for the gate, the install and the gateway; busy from the rollback on.
    *h.idle.borrow_mut() = VecDeque::from([true, true, true]);
    h.idle_after.set(false);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer Rollback"), 1);
    assert!(h.posts()[0].contains("the voice loop was busy and the rollback ran anyway"));
}

#[test]
fn the_rollback_is_checked_and_the_result_is_in_the_post() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("FAIL unit iris-tts.service: failed/failed");
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("deploy_check"), 2);
    assert!(h.posts()[0].contains("the deploy check after the rollback FAILED"));
    assert!(s.state_text().contains("rollback-check-failed"));

    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("nope");
    *h.rollback_check.borrow_mut() = Some(ok("all good"));
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("deploy_check"), 2);
    assert!(h.posts()[0].contains("rolled back to 1111111; deploy check after the rollback: pass."));
}

#[test]
fn a_muted_microphone_alone_is_a_warning_not_a_rollback() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad(MIC_ONLY);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer Rollback"), 0);
    let post = &h.posts()[0];
    assert!(post.starts_with("Deployed 2222222"), "{post}");
    assert!(
        post.contains(
            "Deploy check: pass with a warning, not rolled back (microphone silent since"
        ),
        "{post}"
    );
    assert!(s.state_text().contains("\"outcome\": \"deployed\""));
}

#[test]
fn the_microphone_failing_with_another_check_still_rolls_back() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad(MIC_AND_UNIT);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("installer Rollback"), 1);
    assert!(h.posts()[0].contains("failed at deploy check"));
}

#[test]
fn a_muted_microphone_after_a_rollback_is_a_passing_rollback_check() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("nope");
    *h.rollback_check.borrow_mut() = Some(bad(MIC_ONLY));
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[0]
        .contains("deploy check after the rollback: pass with a warning (microphone silent"));
    assert!(s.state_text().contains("\"outcome\": \"rolled-back\""));
}

#[test]
fn a_problem_that_stays_is_posted_once_and_not_every_tick() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ff.borrow_mut() = Err("not possible to fast-forward".to_owned());
    for _ in 0..3 {
        tick(&h, &s.config(false)).unwrap();
    }
    assert_eq!(h.posts().len(), 1, "{:?}", h.posts());
    // Once it is gone a later tick forgets it, so it is posted again if it returns.
    *h.ff.borrow_mut() = Ok(());
    *h.ci.borrow_mut() = PENDING.to_owned();
    tick(&h, &s.config(false)).unwrap();
    *h.ci.borrow_mut() = GREEN.to_owned();
    *h.ff.borrow_mut() = Err("not possible to fast-forward".to_owned());
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 2);
}

#[test]
fn another_apps_check_run_alone_never_deploys() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ci.borrow_mut() = check_runs(1, "release-please");
    let line = tick(&h, &s.config(false)).unwrap();
    assert!(line.contains("CI is not finished"), "{line}");
    assert_eq!(h.changes(), 0);
}

#[test]
fn a_ci_reply_that_cannot_be_read_is_posted_once_not_a_silent_failure_every_tick() {
    let s = Setup::new();
    let h = Fake::new();
    *h.ci.borrow_mut() = check_runs(101, "rust");
    for _ in 0..2 {
        let line = tick(&h, &s.config(false)).unwrap();
        assert!(line.contains("cannot read its CI"), "{line}");
    }
    assert_eq!(h.posts().len(), 1);
    *h.required.borrow_mut() = Err("no job in ci.yml".to_owned());
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts()[1].contains("no job in ci.yml"), "{:?}", h.posts());
}

#[test]
fn ci_that_never_finishes_is_posted_once_after_the_stall_limit() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.ci.borrow_mut() = r#"{"total_count":0,"check_runs":[]}"#.to_owned();
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts().is_empty());
    h.clock.set(h.clock.get() + 3599);
    tick(&h, &s.config(false)).unwrap();
    assert!(h.posts().is_empty());
    h.clock.set(h.clock.get() + 2);
    tick(&h, &s.config(false)).unwrap();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 1);
    assert!(h.posts()[0].contains("its CI has not finished after 60 minutes"));
    // A newer commit starts the count again.
    *h.origin.borrow_mut() = NEWER.to_owned();
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.posts().len(), 1);
}

#[test]
fn the_rollback_waits_for_the_listener_ready_line_before_its_own_check() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.check.borrow_mut() = bad("nope");
    *h.rollback_check.borrow_mut() = Some(ok("all good"));
    // Ready after the deploy; one look short of ready after the rollback.
    *h.ready.borrow_mut() = VecDeque::from([true, false, true]);
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let rollback = h.position("installer Rollback");
    let last_check = calls.iter().rposition(|c| c == "deploy_check").unwrap();
    assert_eq!(
        calls[rollback..last_check]
            .iter()
            .filter(|c| *c == "sleep 3")
            .count(),
        1,
        "{calls:?}"
    );
}
