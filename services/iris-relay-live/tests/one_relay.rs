//! Two relays never act on the same spool file: whichever of the two (this one, the Python one)
//! has the spool keeps it, the other exits without touching a session, and when both are started
//! at the same moment every session is still acted on once.

mod common;

use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use iris_scenarios::cli::default_relay_cmd;
use iris_scenarios::inputs::Inputs;
use iris_scenarios::recorder::count_matching;
use iris_scenarios::relay::{resolve, RelayCmd};
use iris_scenarios::sandbox::{Sandbox, Setup};
use serde_json::json;

struct Running(Child);

impl Drop for Running {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

impl Running {
    fn ended_with(&mut self, within: Duration) -> Option<i32> {
        let deadline = Instant::now() + within;
        while Instant::now() < deadline {
            if let Ok(Some(status)) = self.0.try_wait() {
                return Some(status.code().unwrap_or(-1));
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        None
    }
}

fn start(cmd: &RelayCmd, sandbox: &Sandbox) -> Running {
    let child = Command::new(&cmd.program)
        .args(&cmd.args)
        .env_clear()
        .envs(sandbox.env().iter().map(|(k, v)| (k, v)))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
    Running(child.expect("the relay starts"))
}

/// The Python relay, `None` (said) where it cannot run.
fn python() -> Option<RelayCmd> {
    if resolve("python3").is_err() {
        println!("skipped: python3 is not on PATH");
        return None;
    }
    Some(RelayCmd::parse(&default_relay_cmd()).expect("the command parses"))
}

fn sandbox() -> Sandbox {
    Sandbox::new(&Setup::default(), &common::shim()).expect("a sandbox")
}

/// How often the lamp was switched.
fn lamps(sandbox: &Sandbox, wanted: usize) -> usize {
    let lamp = |n: usize| {
        sandbox
            .recorder
            .wait_for(Duration::from_secs(if n == 0 { 1 } else { 20 }), |events| {
                n > 0 && count_matching(events, "cmd", "iris-lamp") >= n
            })
    };
    lamp(wanted);
    sandbox
        .recorder
        .wait_quiet(Duration::from_millis(700), Duration::from_secs(10));
    count_matching(&sandbox.recorder.events(), "cmd", "iris-lamp")
}

fn is_locked(spool: &Path) -> bool {
    iris_relay_live::files::SpoolLock::take(spool)
        .expect("lock")
        .is_none()
}

/// `second` is started while `first` serves, and has to give up without touching a session.
fn the_second_gives_up(first: &RelayCmd, second: &RelayCmd) {
    let sandbox = sandbox();
    let mut serving = start(first, &sandbox);
    let deadline = Instant::now() + Duration::from_secs(20);
    while !is_locked(&sandbox.paths.spool) {
        assert!(
            Instant::now() < deadline,
            "the first relay never took the spool"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    let mut late = start(second, &sandbox);
    let inputs = Inputs::new(&sandbox.paths.spool, &sandbox.paths.data);
    let lamp = json!({"text": "lamp on", "origin": "wake"});
    inputs.drop_session(&lamp, None, true).expect("drop");
    let ended = late.ended_with(Duration::from_secs(20));
    assert!(
        ended.is_some_and(|code| code != 0),
        "the second relay: {ended:?}"
    );
    assert_eq!(lamps(&sandbox, 1), 1);
    assert_eq!(serving.ended_with(Duration::from_millis(50)), None);
}

#[test]
fn a_second_rust_relay_gives_up() {
    the_second_gives_up(&common::relay(), &common::relay());
}

#[test]
fn the_python_relay_gives_up_while_the_rust_one_serves() {
    if let Some(python) = python() {
        the_second_gives_up(&common::relay(), &python);
    }
}

#[test]
fn the_rust_relay_gives_up_while_the_python_one_serves() {
    if let Some(python) = python() {
        the_second_gives_up(&python, &common::relay());
    }
}

#[test]
fn both_started_at_once_act_on_every_session_once() {
    let Some(python) = python() else {
        return;
    };
    let sandbox = sandbox();
    let inputs = Inputs::new(&sandbox.paths.spool, &sandbox.paths.data);
    let lamp = json!({"text": "lamp on", "origin": "wake"});
    for _ in 0..10 {
        inputs.drop_session(&lamp, None, true).expect("drop");
    }
    let relays = [&common::relay(), &python, &common::relay()].map(|cmd| start(cmd, &sandbox));
    assert_eq!(lamps(&sandbox, 10), 10);
    drop(relays);
}

/// The Python relay before it took the lock claimed a session by its rename alone. That rename
/// and this relay's claim still leave one winner.
#[test]
fn a_relay_that_takes_no_lock_still_shares_no_session() {
    let dir = iris_core::scratch::Scratch::new("no-lock").expect("scratch");
    let mut acted = 0;
    for n in 0..200 {
        let file = dir.join(format!("{n}.json"));
        std::fs::write(&file, "{}").expect("write");
        let moved = dir.join(format!("{n}.kept"));
        let notes = dir.join("notes");
        std::fs::create_dir_all(&notes).expect("mkdir");
        std::thread::scope(|s| {
            let old = s.spawn(|| std::fs::rename(&file, &moved).is_ok());
            let new = iris_relay_live::files::claim(&file, &notes)
                .expect("claim")
                .is_some();
            acted += usize::from(old.join().expect("old")) + usize::from(new);
        });
    }
    assert_eq!(acted, 200);
}
