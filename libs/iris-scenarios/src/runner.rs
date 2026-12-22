//! The runner: one scenario, start to finish, in a sandbox of its own.
//!
//! The order is fixed: build the sandbox and its fakes, start the relay and wait until it is
//! ready, run the steps, wait until the recorder has been quiet for the scenario's settle time,
//! stop the relay (which must end cleanly), look at the files left behind (the `fs` lane), and
//! compare the transcript with the expected one. Whatever happens, the relay is stopped and the
//! sandbox is removed.

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::error::{Error, Result};
use crate::inputs::{expand_time, now_ms, Inputs};
use crate::recorder::{count_matching, Event, Recorder};
use crate::relay::{Relay, RelayCmd};
use crate::sandbox::{Paths, Sandbox};
use crate::scenario::{Cond, Scenario, Step, Wait, SETTLE_TIMEOUT_S};
use crate::transcript::Transcript;

/// How the runner is set up.
#[derive(Clone, Debug)]
pub struct RunOptions {
    /// The command that starts a relay.
    pub relay: RelayCmd,
    /// The program the shims run (this program).
    pub exe: PathBuf,
}

/// The result of running one scenario.
#[derive(Debug)]
pub struct Outcome {
    /// The scenario's name.
    pub name: String,
    /// What the relay did.
    pub actual: Transcript,
    /// The effects in arrival order, one line each, for a failure's account.
    pub trace: Vec<String>,
    /// A failure of the run itself: a wait that timed out, a relay that crashed.
    pub error: Option<String>,
    /// How the transcript differs from the expected one, when it does.
    pub diff: Option<String>,
    /// The scenario had no expected transcript.
    pub unrecorded: bool,
}

impl Outcome {
    /// True when the run succeeded and matched its expected transcript.
    pub fn passed(&self) -> bool {
        self.error.is_none() && self.diff.is_none() && !self.unrecorded
    }

    /// The failure as text for the person running the scenarios.
    pub fn report(&self, with_trace: bool) -> String {
        let mut parts = Vec::new();
        if let Some(error) = &self.error {
            parts.push(format!("error: {error}"));
        }
        if self.unrecorded {
            parts.push("no expected transcript yet: run `iris-scenarios record` once".to_string());
        }
        if let Some(diff) = &self.diff {
            parts.push(diff.clone());
        }
        if with_trace || self.error.is_some() {
            parts.push(format!("trace (arrival order):\n{}", self.trace.join("\n")));
        }
        parts.join("\n")
    }
}

/// Run `scenario` once.
pub fn run(scenario: &Scenario, opts: &RunOptions) -> Outcome {
    let mut outcome = Outcome {
        name: scenario.name.clone(),
        actual: Transcript::default(),
        trace: Vec::new(),
        error: None,
        diff: None,
        unrecorded: scenario.expect.is_none(),
    };
    let mut sandbox = match Sandbox::new(&scenario.setup, &opts.exe) {
        Ok(s) => s,
        Err(e) => {
            outcome.error = Some(e.to_string());
            return outcome;
        }
    };
    let result = drive(scenario, opts, &sandbox);
    sandbox.finish();
    let mut events = sandbox.recorder.events();
    events.push(snapshot_event(&sandbox.paths, events.len()));
    outcome.trace = events.iter().map(trace_line).collect();
    outcome.actual = Transcript::from_events(&events);
    if let Err(e) = result {
        outcome.error = Some(e.to_string());
    }
    if let Some(expect) = &scenario.expect {
        outcome.diff = expect.diff(&outcome.actual, &scenario.unordered);
    }
    outcome
}

/// Start the relay, run the steps, wait for quiet and stop it.
fn drive(scenario: &Scenario, opts: &RunOptions, sandbox: &Sandbox) -> Result<()> {
    let mut relay = Relay::start(
        &opts.relay,
        sandbox.env(),
        &sandbox.paths.root,
        &sandbox.recorder,
        &sandbox.norm,
    )
    .map_err(|e| e.context("starting the relay"))?;
    let inputs = Inputs::new(&sandbox.paths.spool, &sandbox.paths.data);
    let stepped = run_steps(scenario, sandbox, &inputs);
    let settled = match stepped {
        Ok(()) => settle(scenario, &sandbox.recorder),
        Err(e) => Err(e),
    };
    let stopped = relay.stop();
    settled.and(stopped)
}

fn run_steps(scenario: &Scenario, sandbox: &Sandbox, inputs: &Inputs) -> Result<()> {
    for (i, step) in scenario.steps.iter().enumerate() {
        execute(step, sandbox, inputs)
            .map_err(|e| e.context(format!("step {} ({})", i + 1, step.verb())))?;
    }
    Ok(())
}

fn settle(scenario: &Scenario, recorder: &Recorder) -> Result<()> {
    if recorder.wait_quiet(scenario.settle, Duration::from_secs(SETTLE_TIMEOUT_S)) {
        Ok(())
    } else {
        Err(Error::new(format!(
            "the relay was still doing things {SETTLE_TIMEOUT_S} s after the last step (no {} ms of quiet)",
            scenario.settle.as_millis()
        )))
    }
}

fn execute(step: &Step, sandbox: &Sandbox, inputs: &Inputs) -> Result<()> {
    match step {
        Step::Drop { session, name, wav } => {
            inputs.drop_session(session, name.as_deref(), *wav)?;
            Ok(())
        }
        Step::DropRaw { name, content } => inputs.drop_raw(name, content.as_bytes()),
        Step::Write {
            file,
            content,
            in_data,
        } => {
            let text = expand_time(content, now_ms() / 1000);
            if *in_data {
                inputs.write_file(file, &text, true)
            } else {
                sandbox.write_control_file(inputs, file, &text)
            }
        }
        Step::Remove { file, in_data } => inputs.remove_file(file, *in_data),
        Step::Wait(wait) => wait_for(wait, &sandbox.recorder, inputs),
        Step::Quiet { quiet, timeout } => {
            if sandbox.recorder.wait_quiet(*quiet, *timeout) {
                Ok(())
            } else {
                Err(Error::new(format!(
                    "no {} ms of quiet within {} s",
                    quiet.as_millis(),
                    timeout.as_secs()
                )))
            }
        }
        Step::Phone(call) => call.send(sandbox.phone_port, &sandbox.recorder, &sandbox.norm),
        Step::Sleep { ms } => {
            std::thread::sleep(Duration::from_millis(*ms));
            Ok(())
        }
    }
}

fn wait_for(wait: &Wait, recorder: &Recorder, inputs: &Inputs) -> Result<()> {
    let met = match &wait.cond {
        Cond::Event { lane, contains, n } => recorder.wait_for(wait.timeout, |events| {
            count_matching(events, lane, contains) >= *n
        }),
        Cond::File {
            name,
            exists,
            in_data,
        } => {
            let deadline = Instant::now() + wait.timeout;
            loop {
                if inputs.exists(name, *in_data) == *exists {
                    break true;
                }
                if Instant::now() >= deadline {
                    break false;
                }
                std::thread::sleep(Duration::from_millis(5));
            }
        }
    };
    if met {
        Ok(())
    } else {
        Err(Error::new(format!("timed out: {}", wait.describe())))
    }
}

/// The files left in the spool, the notes and the data directory, as one event of lane `fs`.
fn snapshot_event(paths: &Paths, seq: usize) -> Event {
    let mut data = json!({
        "spool": names_in(&paths.spool),
        "voice-notes": names_in(&paths.notes),
        "data": names_in(&paths.data),
    });
    let jobs = jobs_in(&paths.bg);
    if jobs.as_object().is_some_and(|m| !m.is_empty()) {
        data["background"] = jobs;
    }
    Event {
        seq: seq as u64 + 1,
        lane: "fs".to_string(),
        data,
        at: Instant::now(),
    }
}

fn names_in(dir: &Path) -> Value {
    let mut names: Vec<String> = std::fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(std::result::Result::ok)
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default();
    names.sort();
    json!(names)
}

/// The background-job records in `dir` by file name, as JSON (a record that is not JSON as text).
fn jobs_in(dir: &Path) -> Value {
    let mut jobs = serde_json::Map::new();
    let entries = std::fs::read_dir(dir).into_iter().flatten().flatten();
    for entry in entries {
        let name = entry.file_name().to_string_lossy().into_owned();
        if name.starts_with('.') {
            continue;
        }
        let text = std::fs::read_to_string(entry.path()).unwrap_or_default();
        let value = serde_json::from_str(&text).unwrap_or(Value::String(text));
        jobs.insert(name, value);
    }
    Value::Object(jobs)
}

fn trace_line(event: &Event) -> String {
    format!("  {:>4} {:<16} {}", event.seq, event.lane, event.line())
}
