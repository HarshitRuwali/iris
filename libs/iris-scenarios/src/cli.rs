//! The command line: `iris-scenarios run | record | list`, and the hidden `shim` mode.
//!
//! ```text
//! iris-scenarios run    [--relay-cmd CMD] [--dir DIR] [--jobs N] [--repeat N] [--trace] [name...]
//! iris-scenarios record [--relay-cmd CMD] [--dir DIR] [--jobs N] [name...]
//! iris-scenarios list   [--dir DIR]
//! ```
//!
//! `run` runs the named scenarios (all of them with no name) against the relay that `CMD`
//! starts, each in a sandbox of its own, several at once, and exits 0 only when every one
//! matched its expected transcript. `--repeat N` runs each N times, which is how a scenario is
//! shown to be deterministic. `record` runs the scenarios once and writes what the relay did as
//! their expected transcript (a scenario whose transcript is already what the relay did is left
//! as it is, so a re-record does not reorder lanes that are compared as sets): use it against
//! the reference relay, then read the result.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Instant;

use crate::error::{with_context, Error, Result};
use crate::relay::RelayCmd;
use crate::runner::{run, Outcome, RunOptions};
use crate::scenario::{list, Scenario};
use crate::shim::run_shim;
use crate::transcript::splice_expect;

/// The scenario directory of this crate.
const SCENARIOS_DIR: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/scenarios");

/// The most scenarios run at once unless `--jobs` says otherwise.
const MAX_DEFAULT_JOBS: usize = 12;

const USAGE: &str = "usage:
  iris-scenarios run    [--relay-cmd CMD] [--dir DIR] [--jobs N] [--repeat N] [--trace] [--skip-slow] [name...]
  iris-scenarios record [--relay-cmd CMD] [--dir DIR] [--jobs N] [name...]
  iris-scenarios list   [--dir DIR]

CMD starts a relay (default: the Python relay of this repository, run with python3).";

/// The repository root, found from this crate's place in it.
pub fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(2)
        .map_or_else(|| PathBuf::from("."), Path::to_path_buf)
}

/// The folder of the Python relay, found at run time like [`default_relay_cmd`]'s script.
pub fn relay_dir() -> PathBuf {
    ["services", "iris-voice-relay"]
        .iter()
        .fold(repo_root(), |path, part| path.join(part))
}

/// The command that starts the Python relay of this repository. The relay is the program under
/// test, found at run time, not something this crate is built from. It runs isolated (`-I`) and
/// writes no bytecode (`-B`). It does not run with `-u` as the service does: unbuffered, every
/// piece of a journal line is its own write, and two threads logging at once then cut each
/// other's lines in two. The relay flushes every line itself, so nothing is delayed.
pub fn default_relay_cmd() -> String {
    let relay = relay_dir().join("iris_voice_relay.py");
    format!("python3 -I -B '{}'", relay.display())
}

/// Every option of `run` and `record`: the parser accepts these and no other, and the docs may
/// show these and no other (the crate's docs test checks both).
pub const FLAGS: &[&str] = &[
    "--relay-cmd",
    "--dir",
    "--jobs",
    "--repeat",
    "--trace",
    "--skip-slow",
];

/// What the command line asked for.
#[derive(Debug, Default)]
struct Args {
    command: String,
    relay_cmd: Option<String>,
    dir: Option<PathBuf>,
    jobs: Option<usize>,
    repeat: usize,
    trace: bool,
    skip_slow: bool,
    names: Vec<String>,
}

fn parse_args(args: &[String]) -> Result<Args> {
    let mut parsed = Args {
        repeat: 1,
        ..Args::default()
    };
    let mut it = args.iter();
    parsed.command = it.next().cloned().ok_or_else(|| Error::new("no command"))?;
    while let Some(arg) = it.next() {
        if arg.starts_with("--") {
            apply_flag(&mut parsed, arg, &mut it)?;
        } else {
            parsed.names.push(arg.clone());
        }
    }
    Ok(parsed)
}

fn apply_flag<'a>(
    parsed: &mut Args,
    flag: &str,
    it: &mut impl Iterator<Item = &'a String>,
) -> Result<()> {
    match flag {
        "--relay-cmd" => parsed.relay_cmd = Some(value(it, flag)?),
        "--dir" => parsed.dir = Some(PathBuf::from(value(it, flag)?)),
        "--jobs" => parsed.jobs = Some(number(&value(it, flag)?, flag)?),
        "--repeat" => parsed.repeat = number(&value(it, flag)?, flag)?.max(1),
        "--trace" => parsed.trace = true,
        "--skip-slow" => parsed.skip_slow = true,
        other => return Err(Error::new(format!("unknown option {other}"))),
    }
    Ok(())
}

fn value<'a>(it: &mut impl Iterator<Item = &'a String>, flag: &str) -> Result<String> {
    it.next()
        .cloned()
        .ok_or_else(|| Error::new(format!("{flag} needs a value")))
}

fn number(text: &str, flag: &str) -> Result<usize> {
    text.parse::<usize>()
        .map_err(|_| Error::new(format!("{flag} needs a number, not `{text}`")))
}

/// The jobs to run at once: `requested`, else `IRIS_SCENARIOS_JOBS`, else the number of cores
/// up to [`MAX_DEFAULT_JOBS`]. A scenario mostly waits (for the relay to start, for its effects,
/// for the quiet that ends it), so more run at once than there are cores free.
pub fn jobs_of(requested: Option<usize>) -> usize {
    let from_env = std::env::var("IRIS_SCENARIOS_JOBS")
        .ok()
        .and_then(|v| v.parse().ok());
    requested.or(from_env).unwrap_or_else(|| {
        std::thread::available_parallelism()
            .map_or(2, std::num::NonZeroUsize::get)
            .min(MAX_DEFAULT_JOBS)
    })
}

/// Run the command line `args` (without the program name); returns the exit code.
pub fn main(args: &[String]) -> i32 {
    if args.first().map(String::as_str) == Some("shim") {
        return run_shim(&args[1..]);
    }
    if args.is_empty() || matches!(args[0].as_str(), "help" | "--help" | "-h") {
        println!("{USAGE}");
        return i32::from(args.is_empty()) * 2;
    }
    match parse_args(args).and_then(|a| dispatch(&a)) {
        Ok(code) => code,
        Err(e) => {
            eprintln!("iris-scenarios: {e}\n{USAGE}");
            2
        }
    }
}

fn dispatch(args: &Args) -> Result<i32> {
    let dir = args
        .dir
        .clone()
        .or_else(|| std::env::var_os("IRIS_SCENARIOS_DIR").map(PathBuf::from))
        .unwrap_or_else(|| PathBuf::from(SCENARIOS_DIR));
    match args.command.as_str() {
        "list" => {
            for name in list(&dir)? {
                println!("{name}");
            }
            Ok(0)
        }
        "run" | "record" => {
            let line = args
                .relay_cmd
                .clone()
                .or_else(|| std::env::var("IRIS_RELAY_CMD").ok())
                .unwrap_or_else(default_relay_cmd);
            let opts = RunOptions {
                relay: RelayCmd::parse(&line)?,
                exe: with_context(std::env::current_exe(), "finding this program")?,
            };
            let scenarios = load(&dir, &args.names, args.skip_slow)?;
            let jobs = jobs_of(args.jobs);
            if args.command == "record" {
                Ok(record_all(&scenarios, &opts, jobs))
            } else {
                Ok(run_all(&scenarios, &opts, jobs, args.repeat, args.trace))
            }
        }
        other => Err(Error::new(format!("unknown command `{other}`"))),
    }
}

/// The scenarios called `names` in `dir` (all of them for none), slow ones first.
pub fn load(dir: &Path, names: &[String], skip_slow: bool) -> Result<Vec<Scenario>> {
    let all = list(dir)?;
    let chosen: Vec<String> = if names.is_empty() {
        all
    } else {
        for name in names {
            if !all.contains(name) {
                return Err(Error::new(format!(
                    "no scenario named `{name}` in {}",
                    dir.display()
                )));
            }
        }
        names.to_vec()
    };
    let mut scenarios = chosen
        .iter()
        .map(|n| Scenario::load(&dir.join(format!("{n}.json"))))
        .collect::<Result<Vec<_>>>()?;
    if skip_slow {
        scenarios.retain(|s| !s.slow);
    }
    scenarios.sort_by_key(|s| !s.slow);
    Ok(scenarios)
}

/// Run every scenario of `scenarios` once, as a test does: `Err` holds the diff of each that does
/// not match its recording.
pub fn check_all(scenarios: &[Scenario], opts: &RunOptions) -> std::result::Result<(), String> {
    if scenarios.is_empty() {
        return Err("no scenario found".to_string());
    }
    let failures: Vec<String> = run_jobs(scenarios, opts, jobs_of(None), 1)
        .iter()
        .filter(|(_, outcome)| !outcome.passed())
        .map(|(_, outcome)| format!("{}:\n{}", outcome.name, outcome.report(false)))
        .collect();
    if failures.is_empty() {
        return Ok(());
    }
    Err(format!(
        "{} of {} scenario(s) failed:\n\n{}",
        failures.len(),
        scenarios.len(),
        failures.join("\n\n")
    ))
}

/// Run every `(scenario, repetition)` on `jobs` threads, and one more while a slow scenario is
/// among them (it waits for minutes of real time and uses no CPU, so it must not take a place
/// from the others); results come back in scenario order.
pub fn run_jobs(
    scenarios: &[Scenario],
    opts: &RunOptions,
    jobs: usize,
    repeat: usize,
) -> Vec<(usize, Outcome)> {
    let queue: Arc<Mutex<Vec<usize>>> = Arc::new(Mutex::new(
        (0..repeat)
            .flat_map(|_| (0..scenarios.len()).rev())
            .collect(),
    ));
    let results: Arc<Mutex<Vec<(usize, Outcome)>>> = Arc::new(Mutex::new(Vec::new()));
    let extra = usize::from(scenarios.iter().any(|s| s.slow));
    std::thread::scope(|scope| {
        for _ in 0..jobs.max(1) + extra {
            let queue = Arc::clone(&queue);
            let results = Arc::clone(&results);
            scope.spawn(move || loop {
                let next = queue.lock().unwrap_or_else(PoisonError::into_inner).pop();
                let Some(index) = next else {
                    break;
                };
                let outcome = run(&scenarios[index], opts);
                results
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .push((index, outcome));
            });
        }
    });
    let mut done = std::mem::take(&mut *results.lock().unwrap_or_else(PoisonError::into_inner));
    done.sort_by_key(|(index, _)| *index);
    done
}

fn run_all(
    scenarios: &[Scenario],
    opts: &RunOptions,
    jobs: usize,
    repeat: usize,
    trace: bool,
) -> i32 {
    let started = Instant::now();
    let done = run_jobs(scenarios, opts, jobs, repeat);
    let mut failed = 0;
    for (index, scenario) in scenarios.iter().enumerate() {
        let runs: Vec<&Outcome> = done
            .iter()
            .filter(|(i, _)| *i == index)
            .map(|(_, o)| o)
            .collect();
        let bad: Vec<&&Outcome> = runs.iter().filter(|o| !o.passed()).collect();
        if let Some(first) = bad.first() {
            failed += 1;
            println!(
                "FAIL {} ({} of {} run(s) failed)",
                scenario.name,
                bad.len(),
                runs.len()
            );
            println!("{}", first.report(trace));
        } else {
            println!("ok   {} ({} run(s))", scenario.name, runs.len());
        }
    }
    println!(
        "{} scenario(s), {} passed, {} failed, {:.1} s",
        scenarios.len(),
        scenarios.len() - failed,
        failed,
        started.elapsed().as_secs_f64()
    );
    i32::from(failed > 0)
}

fn record_all(scenarios: &[Scenario], opts: &RunOptions, jobs: usize) -> i32 {
    let done = run_jobs(scenarios, opts, jobs, 1);
    let mut failed = 0;
    for (index, outcome) in &done {
        let scenario = &scenarios[*index];
        if let Some(error) = &outcome.error {
            failed += 1;
            println!("FAIL {}: {error}", scenario.name);
            continue;
        }
        if scenario.expect.is_some() && outcome.diff.is_none() {
            println!("unchanged {}", scenario.name);
            continue;
        }
        match write_expect(scenario, outcome) {
            Ok(()) => println!(
                "recorded {} ({} lane(s))",
                scenario.name,
                outcome.actual.lanes.len()
            ),
            Err(e) => {
                failed += 1;
                println!("FAIL {}: {e}", scenario.name);
            }
        }
    }
    i32::from(failed > 0)
}

fn write_expect(scenario: &Scenario, outcome: &Outcome) -> Result<()> {
    let text = with_context(
        std::fs::read_to_string(&scenario.path),
        "reading the scenario",
    )?;
    let spliced = splice_expect(&text, &outcome.actual.render())?;
    with_context(
        std::fs::write(&scenario.path, spliced),
        "writing the scenario",
    )
}

#[cfg(test)]
mod cli_tests {
    use super::*;

    /// The words of a command line as owned strings.
    fn words(list: &[&str]) -> Vec<String> {
        list.iter().copied().map(String::from).collect()
    }

    #[test]
    fn options_and_names_are_told_apart() {
        let a = parse_args(&words(&[
            "run", "--jobs", "3", "--repeat", "20", "--trace", "skip", "timer",
        ]))
        .unwrap();
        assert_eq!(a.jobs, Some(3));
        assert_eq!(a.repeat, 20);
        assert!(a.trace);
        assert_eq!(a.names, vec!["skip", "timer"]);
    }

    #[test]
    fn every_listed_flag_is_accepted_by_the_parser_and_no_other() {
        for flag in FLAGS {
            assert!(
                parse_args(&words(&["run", flag, "1"])).is_ok(),
                "{flag} is listed but not parsed"
            );
        }
        assert!(parse_args(&words(&["run", "--not-a-flag"])).is_err());
    }

    #[test]
    fn bad_options_are_usage_errors() {
        assert!(parse_args(&words(&["run", "--jobs"])).is_err());
        assert!(parse_args(&words(&["run", "--jobs", "x"])).is_err());
        assert!(parse_args(&words(&["run", "--nope"])).is_err());
    }

    #[test]
    fn the_default_command_names_the_relay_script_in_this_repository() {
        let line = default_relay_cmd();
        assert!(line.starts_with("python3 -I -B '"));
        assert!(line.ends_with("iris_voice_relay.py'"));
    }

    #[test]
    fn no_arguments_is_a_usage_error_and_help_is_not() {
        assert_eq!(main(&[]), 2);
        assert_eq!(main(&words(&["help"])), 0);
    }
}
