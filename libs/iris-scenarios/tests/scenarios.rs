//! Every scenario, run against the Python relay: `cargo test -p iris-scenarios`.
//!
//! The scenarios are in `libs/iris-scenarios/scenarios`, each with the transcript recorded from the
//! Python relay. This test runs them all, in parallel sandboxes, and fails with the diff of every
//! one that no longer matches. It skips with a message when `python3` is not on PATH. Set
//! `IRIS_SCENARIOS_SKIP_SLOW=1` to leave out the scenarios that need minutes of real time (the
//! approval that lapses after 120 seconds).

use std::path::PathBuf;

use iris_scenarios::cli::{default_relay_cmd, load, relay_dir, run_jobs};
use iris_scenarios::relay::{resolve, RelayCmd};
use iris_scenarios::runner::RunOptions;

fn scenario_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("scenarios")
}

#[test]
fn every_scenario_matches_its_recording_on_the_python_relay() {
    if resolve("python3").is_err() {
        eprintln!(
            "iris-scenarios: skipped, python3 is not on PATH (the scenarios run the Python relay)"
        );
        return;
    }
    if !relay_dir().join("iris_voice_relay.py").is_file() {
        eprintln!("iris-scenarios: skipped, the Python relay is not in this checkout");
        return;
    }
    let skip_slow = std::env::var("IRIS_SCENARIOS_SKIP_SLOW").is_ok_and(|v| v == "1");
    let scenarios = load(&scenario_dir(), &[], skip_slow).expect("the scenarios load");
    assert!(!scenarios.is_empty(), "no scenario found");
    let opts = RunOptions {
        relay: RelayCmd::parse(&default_relay_cmd()).expect("the relay command parses"),
        exe: PathBuf::from(env!("CARGO_BIN_EXE_iris-scenarios")),
    };
    let jobs = std::thread::available_parallelism()
        .map_or(2, std::num::NonZeroUsize::get)
        .min(8);
    let done = run_jobs(&scenarios, &opts, jobs, 1);
    let failures: Vec<String> = done
        .iter()
        .filter(|(_, outcome)| !outcome.passed())
        .map(|(_, outcome)| format!("{}:\n{}", outcome.name, outcome.report(false)))
        .collect();
    assert!(
        failures.is_empty(),
        "{} of {} scenario(s) failed:\n\n{}",
        failures.len(),
        scenarios.len(),
        failures.join("\n\n")
    );
}

#[test]
fn every_scenario_file_is_recorded_and_named_for_its_file() {
    let scenarios = load(&scenario_dir(), &[], false).expect("the scenarios load");
    for scenario in &scenarios {
        assert!(
            scenario.expect.is_some(),
            "{} has no recorded transcript",
            scenario.name
        );
        assert!(
            !scenario.about.is_empty(),
            "{} has no `about`",
            scenario.name
        );
    }
    assert!(
        scenarios.len() >= 30,
        "at least thirty scenarios, found {}",
        scenarios.len()
    );
}
