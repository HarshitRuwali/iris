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
    real: RefCell<Run>,
    rollback: RefCell<Run>,
    check: RefCell<Run>,
    smoke: RefCell<Smoke>,
    gateway: RefCell<Result<(), String>>,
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
            real: RefCell::new(ok(REAL_RUN)),
            rollback: RefCell::new(ok("== listen\n")),
            check: RefCell::new(ok("all good")),
            smoke: RefCell::new(Smoke::Skipped),
            gateway: RefCell::new(Ok(())),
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
        self.idle
            .borrow_mut()
            .pop_front()
            .unwrap_or(self.idle_after.get())
    }
    fn merged_prs(&self, _prev: Option<&str>, _new: &str) -> Vec<String> {
        self.titles.borrow().clone()
    }
    fn fast_forward(&self) -> Result<(), String> {
        self.log("fast_forward");
        self.ff.borrow().clone()
    }
    fn prepare_rollback(&self, sha: &str) -> Result<(), String> {
        self.log(&format!("prepare_rollback {sha}"));
        Ok(())
    }
    fn run_installer(&self, tree: Tree, args: &[&str]) -> Run {
        self.log(&format!("installer {tree:?} {}", args.join(" ")));
        match (tree, args.contains(&"--dry-run")) {
            (Tree::Rollback, _) => self.rollback.borrow().clone(),
            (_, true) => self.plan.borrow().clone(),
            (_, false) => self.real.borrow().clone(),
        }
    }
    fn restart_gateway(&self) -> Result<(), String> {
        self.log("restart_gateway");
        self.gateway.borrow().clone()
    }
    fn deploy_check(&self) -> Run {
        self.log("deploy_check");
        self.check.borrow().clone()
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
            "check_runs",
            "fast_forward",
            "installer Checkout --dry-run --restart all",
            // the fixture's dry run restarts iris-listen, and nothing was restarted before
            "installer Checkout --restart all",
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
    let recent = crate::state::State {
        last_listen_restart: Some(h.now() - 10),
        ..Default::default()
    };
    recent.save(&s.config(false).paths.state).unwrap();
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let real = h.real_install_at();
    assert_eq!(calls[real - 1], "sleep 50", "{calls:?}");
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
    assert_eq!(h.called("installer"), 2);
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
    assert_eq!(h.called("deploy_check") + h.called("restart_gateway"), 0);
    let post = &h.posts()[0];
    assert!(post.starts_with("Deploy of 2222222 failed at installer; rolled back to 1111111."));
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
    tick(&h, &s.config(false)).unwrap();
    let calls = h.calls();
    let real = h.real_install_at();
    let rollback = calls
        .iter()
        .position(|c| c.starts_with("installer Rollback"))
        .unwrap();
    assert!(real < rollback);
    // Nothing took time, so the whole 60 s gap is slept before iris-listen could restart again.
    assert!(
        calls[real..rollback].contains(&"sleep 60".to_owned()),
        "{calls:?}"
    );
    let post = &h.posts()[0];
    assert!(post.starts_with("Deploy of 2222222 failed at deploy check; rolled back to 1111111."));
    assert!(post.contains("listener READY missing"));
    // The gateway loaded the new plugins, so it is owed another restart.
    assert!(s.state_text().contains("\"gateway_restart_pending\": true"));
}

#[test]
fn the_rollback_does_not_wait_when_the_listener_was_not_restarted() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.plan.borrow_mut() = ok("== learn\n+ install -m 0755 /x/a /home/u/.local/bin/iris-learn\n+ sync\nDry run: nothing was changed.\n");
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
    assert_eq!(h.called("installer"), 1);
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
    // Gates (idle), then three busy looks, then idle.
    *h.idle.borrow_mut() = VecDeque::from([true, false, false, false, true]);
    tick(&h, &s.config(false)).unwrap();
    assert_eq!(h.called("sleep 10"), 3);
    assert_eq!(h.called("restart_gateway"), 1);
}

#[test]
fn a_gateway_that_stays_busy_is_left_pending_and_never_forced() {
    let (s, h) = (Setup::new(), Fake::new());
    *h.idle.borrow_mut() = VecDeque::from([true]);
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
