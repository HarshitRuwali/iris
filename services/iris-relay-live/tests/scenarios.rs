//! Every scenario of `libs/iris-scenarios`, whose transcripts were recorded from the Python relay,
//! run against this relay: what it says, posts, runs and asks is the same, lane by lane.

mod common;

use iris_scenarios::cli::{check_all, load, repo_root};
use iris_scenarios::runner::RunOptions;

#[test]
fn every_scenario_recorded_from_the_python_relay_passes() {
    let dir = repo_root().join("libs/iris-scenarios/scenarios");
    let scenarios = load(&dir, &[], false).expect("the scenarios load");
    let relay = common::relay();
    let exe = common::shim();
    if let Err(failed) = check_all(&scenarios, &RunOptions { relay, exe }) {
        panic!("{failed}");
    }
}
