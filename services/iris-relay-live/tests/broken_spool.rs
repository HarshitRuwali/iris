//! A spool the relay cannot take a session from: the failure is said once, the file is left alone
//! after one try, and the relay goes on.

mod common;

use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::{Duration, Instant};

use iris_scenarios::inputs::Inputs;
use iris_scenarios::recorder::count_matching;
use iris_scenarios::relay::Relay;
use iris_scenarios::sandbox::{Sandbox, Setup};
use serde_json::json;

fn set_mode(dir: &Path, mode: u32) {
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(mode)).expect("mode");
}

fn count(sandbox: &Sandbox, lane: &str, needle: &str) -> usize {
    count_matching(&sandbox.recorder.events(), lane, needle)
}

#[test]
fn a_session_that_cannot_be_taken_is_tried_once_and_said_once() {
    let sandbox = Sandbox::new(&Setup::default(), &common::shim()).expect("a sandbox");
    let spool = sandbox.paths.spool.clone();
    let inputs = Inputs::new(&spool, &sandbox.paths.data);
    let lamp = json!({"text": "lamp on", "origin": "wake"});
    inputs.drop_session(&lamp, None, true).expect("drop");
    let relay = common::relay();
    // the relay finds the session in a directory it may read and not write
    set_mode(&spool, 0o555);
    let mut relay = Relay::start(
        &relay,
        sandbox.env(),
        &sandbox.paths.home,
        &sandbox.recorder,
        &sandbox.norm,
    )
    .expect("the relay starts");
    std::thread::sleep(Duration::from_millis(1500));
    let (errors, said) = (
        count(&sandbox, "journal", "error: "),
        count(&sandbox, "tts", "Sorry, something went wrong."),
    );
    set_mode(&spool, 0o755);
    assert_eq!((errors, said), (1, 1), "journal errors and apologies");
    // and it still serves: the next session is taken, the first one left where it is
    let began = Instant::now();
    inputs.drop_session(&lamp, None, true).expect("drop");
    let lit = sandbox.recorder.wait_for(Duration::from_secs(5), |events| {
        count_matching(events, "cmd", "iris-lamp") == 1
    });
    assert!(
        lit,
        "the next session was not served in {:?}",
        began.elapsed()
    );
    relay.stop().expect("a clean stop");
    assert_eq!(count(&sandbox, "journal", "skipping it"), 1);
}
