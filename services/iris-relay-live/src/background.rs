//! The background jobs of the iris-background skill: the short note a new request carries about
//! them, the ones whose worker died, and the ones a stop cancels. The note is data and says only
//! what the skill wrote about a job's state.

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use serde_json::{Map, Value};

use crate::clock::log;
use crate::effects::Commands;
use crate::fault::io_kind;
use crate::text::{clip, squash};

/// A job's record and its file.
pub type Job = (PathBuf, Map<String, Value>);

/// Jobs of each kind in a note.
const MOST: usize = 5;
/// The time budget of a record that names none, how long past it a job has died, and how young a
/// job is not judged by its worker's pid.
const BUDGET_S: f64 = 600.0;
const GRACE_S: f64 = 120.0;
const STARTUP_S: f64 = 30.0;

/// The readable records in `dir`, oldest start first.
fn read_jobs(dir: &Path) -> Vec<Job> {
    let files = std::fs::read_dir(dir).into_iter().flatten().flatten();
    let mut jobs: Vec<Job> = files
        .map(|f| f.path())
        .filter(|p| p.extension().is_some_and(|e| e == "json"))
        .filter_map(|path| {
            let text = std::fs::read_to_string(&path).ok()?;
            match serde_json::from_str(&text).ok()? {
                Value::Object(job) => Some((path, job)),
                _ => None,
            }
        })
        .collect();
    let started = |job: &Job| number(&job.1, "started_ts").unwrap_or(0.0);
    jobs.sort_by(|a, b| {
        started(a)
            .total_cmp(&started(b))
            .then_with(|| a.0.cmp(&b.0))
    });
    jobs
}

fn number(job: &Map<String, Value>, key: &str) -> Option<f64> {
    job.get(key)?.as_f64().filter(|n| n.is_finite())
}

/// A field as one short line, its square brackets (the note's own) made round.
fn line(job: &Map<String, Value>, key: &str, most: usize) -> String {
    let text = squash(job.get(key).and_then(Value::as_str).unwrap_or(""));
    clip(&text.replace('[', "(").replace(']', ")"), most).to_string()
}

fn stem(path: &Path) -> String {
    path.file_stem()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default()
}

fn id((path, job): &Job) -> String {
    match job.get("id") {
        Some(Value::String(id)) if !id.is_empty() => id.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => stem(path),
    }
}

/// The first of `candidates` that says something.
fn first(candidates: [String; 3]) -> String {
    let mut said = candidates.into_iter().filter(|c| !c.is_empty());
    said.next().unwrap_or_default()
}

fn title((path, job): &Job) -> String {
    first([line(job, "title", 80), line(job, "id", 60), stem(path)])
}

fn status(job: &Map<String, Value>) -> &str {
    job.get("status").and_then(Value::as_str).unwrap_or("")
}

/// `<title> (<id>`, for both kinds of line.
fn label(job: &Job) -> String {
    let id = first([line(&job.1, "id", 60), stem(&job.0), String::new()]);
    format!("{} ({id}", title(job))
}

fn running_line(job: &Job, now: f64) -> String {
    let mut out = label(job);
    if let Some(started) = number(&job.1, "started_ts") {
        let minutes = ((now - started) / 60.0).floor().max(0.0);
        out.push_str(&format!(", {minutes:.0} min so far"));
    }
    if let Some(steps) = number(&job.1, "steps") {
        let steps = steps.trunc();
        let s = if steps == 1.0 { "" } else { "s" };
        out.push_str(&format!(", {steps:.0} step{s}"));
    }
    out + ")"
}

fn spoken(job: &Job) -> String {
    line(&job.1, "spoken", 300)
}

/// Whether its ending is posted to Matrix and never spoken.
fn is_posted(job: &Job) -> bool {
    job.1.get("result").and_then(Value::as_str) == Some("matrix")
}

fn ended_line(job: &Job) -> String {
    let line = format!("{}, {})", label(job), line(&job.1, "status", 20));
    let said = spoken(job);
    if said.is_empty() {
        line
    } else {
        format!("{line}: {said}")
    }
}

/// Rewrite the record with `changes`; false (and logged) when it stays as it was.
fn update(job: &mut Job, changes: &[(&str, Value)]) -> bool {
    use std::os::unix::fs::PermissionsExt;
    let (path, record) = job;
    let mut next = record.clone();
    for (key, value) in changes {
        next.insert((*key).to_string(), value.clone());
    }
    let body = Value::Object(next.clone()).to_string();
    let mode = std::fs::metadata(&*path).map(|m| m.permissions().mode() & 0o777);
    let written = mode.and_then(|m| iris_core::atomic::write_mode(path, body.as_bytes(), m));
    if let Err(e) = written {
        log(&format!("background record not updated: {}", io_kind(&e)));
        return false;
    }
    *record = next;
    true
}

/// Whether process `pid` exists.
fn is_alive(pid: Option<&Value>) -> bool {
    let pid = pid
        .and_then(Value::as_i64)
        .and_then(|p| i32::try_from(p).ok());
    let Some(pid) = pid.filter(|p| *p > 0) else {
        return false; // 0 and below would name a whole process group
    };
    // SAFETY: signal 0 only checks that the process exists.
    let there = unsafe { libc::kill(pid, 0) } == 0;
    there || std::io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

/// Whether a running job's worker is gone, or long past its budget.
fn worker_died(job: &Map<String, Value>, now: f64) -> bool {
    let started = number(job, "started_ts");
    let young = started.is_some_and(|s| now - s < STARTUP_S);
    if !young && !is_alive(job.get("pid")) {
        return true;
    }
    let budget = number(job, "budget_s")
        .filter(|b| *b > 0.0)
        .unwrap_or(BUDGET_S);
    started.is_some_and(|s| now > s + budget + GRACE_S)
}

/// The skill, as this module needs it.
pub struct Jobs<'a> {
    pub dir: &'a Path,
    pub script: &'a Path,
    pub commands: &'a dyn Commands,
}

impl Jobs<'_> {
    /// Record a running job whose worker died as failed. `died` is told the sentence to say, for
    /// a job whose ending is spoken; a posted one has its post started.
    fn reap(&self, job: &mut Job, now: f64, died: &dyn Fn(&str)) {
        if status(&job.1) != "running" || !worker_died(&job.1, now) {
            return;
        }
        let said = format!(
            "Your background job {} stopped without a result.",
            title(job)
        );
        let changes = [
            ("status", Value::from("failed")),
            ("error", Value::from("worker died")),
            ("spoken", Value::from(said.as_str())),
            ("mentioned", Value::from(false)),
        ];
        if !update(job, &changes) {
            return; // it stays running and is not reported
        }
        let is = |key: &str| job.1.get(key).is_some_and(iris_pyjson::truthy);
        if !is_posted(job) {
            died(&said);
        }
        if (is_posted(job) || is("deliver")) && !is("delivered") {
            let script = self.script.to_string_lossy();
            let start = ["python3", &script, "deliver", &id(job)];
            if let Err(e) = self.commands.detach(&start) {
                log(&format!("background delivery not started: {}", e.kind));
            }
        }
    }

    /// The note on the jobs, `""` when there is nothing to say, and the ended ones it names.
    /// Those in `carried` are left out: another run names them already.
    pub fn report(
        &self,
        now: f64,
        died: &dyn Fn(&str),
        carried: &HashSet<PathBuf>,
    ) -> (String, Vec<Job>) {
        let mut jobs = read_jobs(self.dir);
        for job in &mut jobs {
            self.reap(job, now, died);
        }
        let running: Vec<&Job> = jobs
            .iter()
            .filter(|j| status(&j.1) == "running")
            .take(MOST)
            .collect();
        let ended: Vec<Job> = jobs
            .iter()
            .filter(|j| ["done", "failed", "stopped"].contains(&status(&j.1)))
            .filter(|j| j.1.get("mentioned") != Some(&Value::Bool(true)))
            .filter(|j| !carried.contains(&j.0))
            .take(MOST)
            .cloned()
            .collect();
        if running.is_empty() && ended.is_empty() {
            return (String::new(), Vec::new());
        }
        let lines = |wanted: &dyn Fn(&&Job) -> bool| -> Vec<String> {
            ended.iter().filter(wanted).map(ended_line).collect()
        };
        let quiet = |j: &&Job| spoken(j).is_empty();
        let groups = [
            (
                "Running",
                running.iter().map(|j| running_line(j, now)).collect(),
            ),
            (
                "Ended, result already announced aloud",
                lines(&|j| !quiet(j) && !is_posted(j)),
            ),
            (
                "Ended, result posted to Matrix and not spoken (say it only if asked)",
                lines(&|j| !quiet(j) && is_posted(j)),
            ),
            ("Ended", lines(&|j| quiet(j))),
        ];
        let sentences: Vec<String> = groups
            .iter()
            .filter(|(_, lines)| !lines.is_empty())
            .map(|(name, lines)| {
                let text = format!("{name}: {}", lines.join(" | "));
                let stop = if text.ends_with(['.', '!', '?']) {
                    ""
                } else {
                    "."
                };
                text + stop
            })
            .collect();
        let note = format!(
            "{}{}]",
            crate::prompt::background_head(),
            sentences.join(" ")
        );
        (note, ended)
    }

    /// Cancel the running jobs that one of `sessions` started at or after `since`.
    pub fn cancel(&self, sessions: &HashSet<String>, since: f64) {
        let mine = |job: &Job| {
            let session = job.1.get("session").and_then(Value::as_str);
            ["running", "starting"].contains(&status(&job.1))
                && session.is_some_and(|s| sessions.contains(s))
                && number(&job.1, "started_ts").unwrap_or(0.0) >= since - 1.0
        };
        let found: Vec<Job> = read_jobs(self.dir).into_iter().filter(mine).collect();
        let script = self.script.to_string_lossy();
        for job in &found {
            let ran = self
                .commands
                .run(&["python3", &script, "cancel", &id(job)], 60.0);
            if let Err(e) = ran {
                log(&format!("background job cancel failed: {}", e.kind));
            }
        }
        if !found.is_empty() {
            log(&format!(
                "stop: {} background job(s) cancelled",
                found.len()
            ));
        }
    }
}

/// Hermes has been told of `ended`.
pub fn mark_mentioned(ended: Vec<Job>) {
    for mut job in ended {
        update(&mut job, &[("mentioned", Value::from(true))]);
    }
}
