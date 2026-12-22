//! The scenario format: one JSON file per scenario, named for the behaviour it holds.
//!
//! ```json
//! {
//!   "about": "one sentence on the behaviour",
//!   "env": {"IRIS_WAIT_CLIPS": "1"},
//!   "files": {"work-room": "!work:sandbox.test\n"},
//!   "gateway": {"runs": [ ... ]},
//!   "fast": {"replies": [ ... ]},
//!   "tts": {...}, "voiceprint": {...}, "commands": {"soloist": [ ... ]},
//!   "steps": [ {"drop": {"session": {"text": "skip the song", "origin": "wake"}}},
//!              {"wait": {"lane": "matrix", "contains": "Iris:", "timeout_s": 10}} ],
//!   "settle_ms": 500,
//!   "unordered": [],
//!   "expect": { "matrix": [ ... ], ... }
//! }
//! ```
//!
//! The setup keys (`env`, `files`, `gateway`, `fast`, `tts`, `voiceprint`, `commands`, `watch`,
//! `phone`) are read by [`Setup`]. A step has exactly one verb:
//!
//! | verb | does |
//! |---|---|
//! | `drop` | publish a session into the spool (`session`, optional `name`, `wav` default true) |
//! | `announce` | publish an announcement file (`"text"`, or `{"text": ..., "test": true}`) |
//! | `drop_raw` | publish a file as it is (`name`, `content`) |
//! | `write` | write a control file (`file`, `content` with `{now+N}`, `in` = `spool` or `data`) |
//! | `remove` | remove a control file (`"file"`, or `{"file": ..., "in": ...}`) |
//! | `wait` | wait until an event or a file shows up, or fail (see [`Wait`]) |
//! | `quiet` | wait until nothing is recorded for `ms` (default 300), or fail after `timeout_s` |
//! | `phone` | send a request to the phone endpoint (see [`crate::phone`]) |
//! | `sleep_ms` | a pause of at most [`MAX_SLEEP_MS`], the documented settle time |
//!
//! `unordered` lists lanes compared as multisets (the `journal` always is, see
//! [`UNORDERED_BY_DEFAULT`]; `ordered` takes a lane out of that set).
//!
//! Every wait reads "until X or fail after N s": N is `timeout_s`, [`DEFAULT_WAIT_S`] when not
//! given. After the last step the runner waits until the recorder is quiet for `settle_ms`
//! ([`DEFAULT_SETTLE_MS`]) and then stops the relay.

use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::Value;

use crate::error::{with_context, Error, Result};
use crate::jv::{as_obj, opt_bool, opt_str, opt_u64, str_list, unknown_keys, Obj};
use crate::phone::Call;
use crate::sandbox::Setup;
use crate::transcript::Transcript;

/// The longest `sleep_ms`: the documented settle time. Waiting longer than this for something
/// to happen is a `wait` for the thing.
pub const MAX_SLEEP_MS: u64 = 500;
/// How long a `wait` lasts when it names no `timeout_s`.
pub const DEFAULT_WAIT_S: u64 = 10;
/// How long nothing must be recorded before a scenario is over, when it names no `settle_ms`.
pub const DEFAULT_SETTLE_MS: u64 = 500;
/// How long the end of a scenario waits for the recorder to go quiet.
pub const SETTLE_TIMEOUT_S: u64 = 20;
/// Lanes compared as multisets unless a scenario lists them under `ordered`: the journal is
/// written by every thread of the relay, so the order of its lines across threads is not part of
/// the contract (see [`crate::transcript`]).
pub const UNORDERED_BY_DEFAULT: &[&str] = &["journal"];

/// What a `wait` waits for.
#[derive(Clone, Debug)]
pub enum Cond {
    /// The `n`th event on `lane` whose line holds `contains`.
    Event {
        /// The lane.
        lane: String,
        /// Text the event's line must hold.
        contains: String,
        /// How many such events.
        n: usize,
    },
    /// A file to exist or to be gone.
    File {
        /// The file's name.
        name: String,
        /// Whether it should exist.
        exists: bool,
        /// In the data directory rather than the spool.
        in_data: bool,
    },
}

/// A wait: a condition and how long to give it.
#[derive(Clone, Debug)]
pub struct Wait {
    /// The condition.
    pub cond: Cond,
    /// How long to wait.
    pub timeout: Duration,
}

impl Wait {
    /// The wait as a sentence: "until X or fail after N s".
    pub fn describe(&self) -> String {
        let what = match &self.cond {
            Cond::Event { lane, contains, n } => {
                format!("{n} event(s) on lane {lane} holding {contains:?}")
            }
            Cond::File { name, exists, .. } => {
                format!("{name} to {}", if *exists { "exist" } else { "be gone" })
            }
        };
        format!("until {what} or fail after {} s", self.timeout.as_secs())
    }
}

/// One step of a scenario.
#[derive(Clone, Debug)]
pub enum Step {
    /// Publish a session.
    Drop {
        /// The session's json.
        session: Value,
        /// Its name, or the next fixed one.
        name: Option<String>,
        /// Publish a recording with it.
        wav: bool,
    },
    /// Publish a file as it is.
    DropRaw {
        /// Its name in the spool.
        name: String,
        /// Its content.
        content: String,
    },
    /// Write a control file.
    Write {
        /// Its name.
        file: String,
        /// Its content, `{now+N}` expanded.
        content: String,
        /// In the data directory rather than the spool.
        in_data: bool,
    },
    /// Remove a control file.
    Remove {
        /// Its name.
        file: String,
        /// In the data directory rather than the spool.
        in_data: bool,
    },
    /// Wait for something.
    Wait(Wait),
    /// Wait for quiet.
    Quiet {
        /// How long nothing may be recorded.
        quiet: Duration,
        /// How long to wait for that.
        timeout: Duration,
    },
    /// Send a request to the phone endpoint.
    Phone(Call),
    /// A short pause.
    Sleep {
        /// Milliseconds, at most [`MAX_SLEEP_MS`].
        ms: u64,
    },
}

impl Step {
    /// The verb, for messages.
    pub fn verb(&self) -> &'static str {
        match self {
            Step::Drop { .. } => "drop",
            Step::DropRaw { .. } => "drop_raw",
            Step::Write { .. } => "write",
            Step::Remove { .. } => "remove",
            Step::Wait(_) => "wait",
            Step::Quiet { .. } => "quiet",
            Step::Phone(_) => "phone",
            Step::Sleep { .. } => "sleep_ms",
        }
    }
}

/// A scenario, ready to run.
#[derive(Clone, Debug)]
pub struct Scenario {
    /// The name: the file's name without `.json`.
    pub name: String,
    /// One sentence on the behaviour.
    pub about: String,
    /// What the sandbox is asked for.
    pub setup: Setup,
    /// The steps.
    pub steps: Vec<Step>,
    /// How long the recorder must be quiet before the scenario is over.
    pub settle: Duration,
    /// The scenario takes minutes of real time (a lapse of 120 s): it is started first and
    /// `--skip-slow` leaves it out.
    pub slow: bool,
    /// Lanes compared as multisets: [`UNORDERED_BY_DEFAULT`] and the scenario's `unordered`,
    /// less its `ordered`.
    pub unordered: Vec<String>,
    /// The expected transcript; `None` for a scenario not recorded yet.
    pub expect: Option<Transcript>,
    /// The scenario's file.
    pub path: PathBuf,
}

impl Scenario {
    /// Read the scenario in `path`.
    pub fn load(path: &Path) -> Result<Scenario> {
        let name = path
            .file_stem()
            .map_or_else(String::new, |s| s.to_string_lossy().into_owned());
        let text = with_context(
            std::fs::read_to_string(path),
            format!("reading {}", path.display()),
        )?;
        let value: Value = with_context(
            serde_json::from_str(&text),
            format!("parsing {}", path.display()),
        )?;
        Scenario::parse(&name, &value, path).map_err(|e| e.context(format!("scenario {name}")))
    }

    fn parse(name: &str, value: &Value, path: &Path) -> Result<Scenario> {
        let o = as_obj(value, "scenario")?;
        let mut known: Vec<&str> = Setup::keys().to_vec();
        known.extend([
            "about",
            "steps",
            "settle_ms",
            "slow",
            "unordered",
            "ordered",
            "expect",
        ]);
        unknown_keys(o, &known, "scenario")?;
        let steps = crate::jv::arr(o, "steps")?
            .iter()
            .enumerate()
            .map(|(i, s)| parse_step(s).map_err(|e| e.context(format!("step {}", i + 1))))
            .collect::<Result<Vec<_>>>()?;
        Ok(Scenario {
            name: name.to_string(),
            about: opt_str(o, "about")?.unwrap_or_default(),
            setup: Setup::parse(o)?,
            steps,
            settle: Duration::from_millis(opt_u64(o, "settle_ms")?.unwrap_or(DEFAULT_SETTLE_MS)),
            slow: opt_bool(o, "slow")?.unwrap_or(false),
            unordered: unordered_lanes(o)?,
            expect: o.get("expect").map(Transcript::parse).transpose()?,
            path: path.to_path_buf(),
        })
    }
}

fn unordered_lanes(o: &Obj) -> Result<Vec<String>> {
    let ordered = str_list(o, "ordered")?;
    let mut lanes: Vec<String> = UNORDERED_BY_DEFAULT
        .iter()
        .map(|s| (*s).to_string())
        .filter(|lane| !ordered.contains(lane))
        .collect();
    lanes.extend(str_list(o, "unordered")?);
    Ok(lanes)
}

/// The names of the scenarios in `dir` (files `<name>.json`, not starting with `_`), sorted.
pub fn list(dir: &Path) -> Result<Vec<String>> {
    let entries = with_context(std::fs::read_dir(dir), format!("reading {}", dir.display()))?;
    let mut names: Vec<String> = entries
        .filter_map(std::result::Result::ok)
        .filter_map(|e| {
            let file = e.file_name().to_string_lossy().into_owned();
            let stem = file.strip_suffix(".json")?;
            (!stem.starts_with('_')).then(|| stem.to_string())
        })
        .collect();
    names.sort();
    Ok(names)
}

fn parse_step(value: &Value) -> Result<Step> {
    let o = as_obj(value, "step")?;
    let verbs = [
        "drop", "announce", "drop_raw", "write", "remove", "wait", "quiet", "phone", "sleep_ms",
    ];
    let mut found = o.keys().filter(|k| verbs.contains(&k.as_str()));
    let (Some(verb), None) = (found.next(), found.next()) else {
        return Err(Error::new(format!(
            "a step has exactly one of: {}",
            verbs.join(", ")
        )));
    };
    unknown_keys(o, &[verb.as_str(), "note"], "step")?;
    let body = &o[verb];
    match verb.as_str() {
        "drop" => parse_drop(body),
        "announce" => parse_announce(body),
        "drop_raw" => {
            let b = as_obj(body, "drop_raw")?;
            unknown_keys(b, &["name", "content"], "drop_raw")?;
            Ok(Step::DropRaw {
                name: crate::jv::req_str(b, "name")?,
                content: crate::jv::req_str(b, "content")?,
            })
        }
        "write" => parse_write(body),
        "remove" => parse_remove(body),
        "wait" => parse_wait(body).map(Step::Wait),
        "phone" => Call::parse(body).map(Step::Phone),
        _ => parse_pause(verb, body),
    }
}

/// A step that only waits: `quiet` or `sleep_ms`.
fn parse_pause(verb: &str, body: &Value) -> Result<Step> {
    if verb == "quiet" {
        return parse_quiet(body);
    }
    parse_sleep(body)
}

fn parse_drop(body: &Value) -> Result<Step> {
    let b = as_obj(body, "drop")?;
    unknown_keys(b, &["session", "name", "wav"], "drop")?;
    let session = b
        .get("session")
        .cloned()
        .ok_or_else(|| Error::new("drop: key `session` is missing"))?;
    Ok(Step::Drop {
        session,
        name: opt_str(b, "name")?,
        wav: opt_bool(b, "wav")?.unwrap_or(true),
    })
}

fn parse_announce(body: &Value) -> Result<Step> {
    let session = match body {
        Value::String(text) => serde_json::json!({"announce": text}),
        other => {
            let b = as_obj(other, "announce")?;
            unknown_keys(b, &["text", "test"], "announce")?;
            let mut json = serde_json::Map::new();
            json.insert(
                "announce".to_string(),
                b.get("text").cloned().unwrap_or(Value::Null),
            );
            if let Some(test) = opt_bool(b, "test")? {
                json.insert("test".to_string(), Value::Bool(test));
            }
            Value::Object(json)
        }
    };
    Ok(Step::Drop {
        session,
        name: None,
        wav: false,
    })
}

fn place_of(b: &Obj) -> Result<bool> {
    match opt_str(b, "in")?.as_deref() {
        None | Some("spool") => Ok(false),
        Some("data") => Ok(true),
        Some(other) => Err(Error::new(format!(
            "`in` is `spool` or `data`, not `{other}`"
        ))),
    }
}

fn parse_write(body: &Value) -> Result<Step> {
    let b = as_obj(body, "write")?;
    unknown_keys(b, &["file", "content", "in"], "write")?;
    Ok(Step::Write {
        file: crate::jv::req_str(b, "file")?,
        content: opt_str(b, "content")?.unwrap_or_default(),
        in_data: place_of(b)?,
    })
}

fn parse_remove(body: &Value) -> Result<Step> {
    if let Some(file) = body.as_str() {
        return Ok(Step::Remove {
            file: file.to_string(),
            in_data: false,
        });
    }
    let b = as_obj(body, "remove")?;
    unknown_keys(b, &["file", "in"], "remove")?;
    Ok(Step::Remove {
        file: crate::jv::req_str(b, "file")?,
        in_data: place_of(b)?,
    })
}

fn timeout_of(b: &Obj) -> Result<Duration> {
    Ok(Duration::from_secs(
        opt_u64(b, "timeout_s")?.unwrap_or(DEFAULT_WAIT_S),
    ))
}

fn parse_wait(body: &Value) -> Result<Wait> {
    let b = as_obj(body, "wait")?;
    unknown_keys(
        b,
        &[
            "lane",
            "contains",
            "n",
            "journal",
            "file",
            "exists",
            "in",
            "timeout_s",
        ],
        "wait",
    )?;
    let timeout = timeout_of(b)?;
    if let Some(name) = opt_str(b, "file")? {
        return Ok(Wait {
            cond: Cond::File {
                name,
                exists: opt_bool(b, "exists")?.unwrap_or(true),
                in_data: place_of(b)?,
            },
            timeout,
        });
    }
    let (lane, contains) = match opt_str(b, "journal")? {
        Some(text) => ("journal".to_string(), text),
        None => (
            crate::jv::req_str(b, "lane")?,
            opt_str(b, "contains")?.unwrap_or_default(),
        ),
    };
    Ok(Wait {
        cond: Cond::Event {
            lane,
            contains,
            n: opt_u64(b, "n")?.unwrap_or(1) as usize,
        },
        timeout,
    })
}

fn parse_quiet(body: &Value) -> Result<Step> {
    let b = as_obj(body, "quiet")?;
    unknown_keys(b, &["ms", "timeout_s"], "quiet")?;
    Ok(Step::Quiet {
        quiet: Duration::from_millis(opt_u64(b, "ms")?.unwrap_or(DEFAULT_SETTLE_MS)),
        timeout: timeout_of(b)?,
    })
}

fn parse_sleep(body: &Value) -> Result<Step> {
    let ms = body
        .as_u64()
        .ok_or_else(|| Error::new("sleep_ms: expected a whole number of milliseconds"))?;
    if ms > MAX_SLEEP_MS {
        return Err(Error::new(format!(
            "sleep_ms: at most {MAX_SLEEP_MS} ms (the settle time); wait for the effect instead"
        )));
    }
    Ok(Step::Sleep { ms })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn scenario(v: &Value) -> Result<Scenario> {
        Scenario::parse("t", v, Path::new("t.json"))
    }

    #[test]
    fn a_scenario_with_every_verb_parses() {
        let s = scenario(&json!({
            "about": "x",
            "steps": [
                {"drop": {"session": {"text": "skip"}}},
                {"announce": "hello"},
                {"drop_raw": {"name": "a.json", "content": "{"}},
                {"write": {"file": ".call", "content": "{now+3}", "in": "spool"}},
                {"remove": ".follow"},
                {"wait": {"lane": "matrix", "contains": "Iris", "timeout_s": 3}},
                {"wait": {"file": ".speaking", "exists": false}},
                {"quiet": {"ms": 100}},
                {"sleep_ms": 100}
            ],
            "expect": {"matrix": []}
        }))
        .unwrap();
        let verbs: Vec<&str> = s.steps.iter().map(Step::verb).collect();
        assert_eq!(
            verbs,
            ["drop", "drop", "drop_raw", "write", "remove", "wait", "wait", "quiet", "sleep_ms"]
        );
        assert!(s.expect.is_some());
    }

    #[test]
    fn mistakes_are_named_with_their_step() {
        let two = scenario(&json!({"steps": [{"drop": {"session": {}}, "wait": {}}]}));
        assert!(two.unwrap_err().message().contains("step 1"));
        let long = scenario(&json!({"steps": [{"sleep_ms": 5000}]}));
        assert!(long.unwrap_err().message().contains("at most"));
        let typo = scenario(&json!({"stepz": []}));
        assert!(typo.unwrap_err().message().contains("unknown key"));
        let bad_in = scenario(&json!({"steps": [{"write": {"file": "x", "in": "home"}}]}));
        assert!(bad_in.is_err());
    }

    #[test]
    fn a_wait_describes_itself_as_until_or_fail() {
        let w = parse_wait(&json!({"lane": "audio", "contains": "Hello", "n": 2, "timeout_s": 4}))
            .unwrap();
        assert_eq!(
            w.describe(),
            "until 2 event(s) on lane audio holding \"Hello\" or fail after 4 s"
        );
    }

    #[test]
    fn the_journal_form_is_a_wait_on_the_journal_lane() {
        let w = parse_wait(&json!({"journal": "timer due"})).unwrap();
        assert!(matches!(w.cond, Cond::Event { ref lane, .. } if lane == "journal"));
        assert_eq!(w.timeout, Duration::from_secs(DEFAULT_WAIT_S));
    }
}
