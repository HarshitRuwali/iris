//! The daemon's two halves and what they share. The [`Reader`] turns room files into queued
//! candidates; the [`Worker`] asks the model about the oldest and settles it.

use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use iris_core::text::{py_repr, trim};
use serde_json::Value;

use crate::config::{Config, Paths};
use crate::files::append_line;
use crate::model::{ask, Question};
use crate::pyfmt::{os_error, say, utf8_string, warn};
use crate::rules::{self, Line, Mode, Turn, Verdict};
use crate::spool;
use crate::time::{local_date, now_ms, utc_day, DAY_MS};

/// Candidates waiting for the model; the oldest is shed beyond this.
const QUEUE_MAX: usize = 3;
/// Quiet period after a connection error.
const BACKOFF: Duration = Duration::from_secs(30);
/// How long a json that does not parse is waited for.
const PARTIAL: Duration = Duration::from_secs(2);
const HISTORY_MAX: usize = 64;
const ANSWERED_MAX: usize = 64;

/// A room entry with what the daemon adds to it.
#[derive(Debug, Clone)]
pub struct Utterance {
    pub data: Value,
    pub text: String,
    pub heard_ms: i64,
    pub ms: i64,
    pub dir: PathBuf,
}

/// One candidate waiting for the model.
pub struct Job {
    pub utterance: Utterance,
    pub mode: Mode,
    pub context: Vec<Line>,
    /// The conversation, when he is in one.
    pub dialog: Option<Vec<Turn>>,
}

/// What became of a candidate.
struct Outcome {
    sent: bool,
    verdict: &'static str,
    latency_s: Option<f64>,
    spooled: bool,
}

impl Outcome {
    fn unsent(verdict: &'static str) -> Outcome {
        Outcome {
            sent: false,
            verdict,
            latency_s: None,
            spooled: false,
        }
    }
}

/// A candidate as the log names it.
struct Subject<'a> {
    utterance: &'a Utterance,
    mode: Mode,
    convo: bool,
}

pub struct Shared {
    pub config: Config,
    pub paths: Paths,
    /// heard_ms of wake, bare and follow talk, which the relay answers itself.
    answered: Mutex<VecDeque<i64>>,
    jobs: Mutex<VecDeque<Job>>,
    cond: Condvar,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Shared {
    pub fn new(config: Config, paths: Paths) -> Arc<Shared> {
        Arc::new(Shared {
            config,
            paths,
            answered: Mutex::default(),
            jobs: Mutex::default(),
            cond: Condvar::new(),
        })
    }

    /// One log line for a candidate, with its text only when it was sent to the model, and a
    /// journal line without the text when it was sent.
    fn record(&self, subject: &Subject, outcome: &Outcome) {
        let Outcome {
            sent,
            verdict,
            latency_s,
            spooled,
        } = *outcome;
        let text = &subject.utterance.text;
        let (words, mode) = (rules::word_count(text), subject.mode.as_str());
        let latency = latency_s.map_or("null".to_string(), |l| {
            format!("{:?}", format!("{l:.3}").parse::<f64>().unwrap_or(l))
        });
        let mut line = format!(
            "{{\"heard_ms\": {}, \"mode\": \"{mode}\", \"sent\": {sent}, \"verdict\": \
             \"{verdict}\", \"latency_s\": {latency}, \"words\": {words}, \"name_like\": {}, \
             \"spooled\": {spooled}",
            subject.utterance.heard_ms,
            rules::name_like(text),
        );
        if subject.convo {
            line.push_str(", \"convo\": true");
        }
        if sent {
            line.push_str(&format!(", \"text\": {}", utf8_string(text)));
        }
        line.push('}');
        append_line(&self.paths.judge.join("log.jsonl"), &line);
        if sent {
            let latency = latency_s.map_or("-".to_string(), |l| format!("{l:.2}s"));
            let convo = if subject.convo { " convo=1" } else { "" };
            say(&format!(
                "judge mode={mode} verdict={verdict} latency={latency} words={words} \
                 spooled={}{convo}",
                u8::from(spooled)
            ));
        }
    }

    /// Whether wake, bare or follow talk arrived after `heard` (within the age limit): the
    /// relay already has that, so a spooled yes would answer twice.
    fn superseded(&self, heard: i64) -> bool {
        let limit = heard.saturating_add((self.config.max_age_s * 1000.0) as i64);
        lock(&self.answered)
            .iter()
            .any(|&h| heard < h && h <= limit)
    }

    /// Add a job; beyond the queue's size the oldest is shed.
    fn enqueue(&self, job: Job) {
        let shed = {
            let mut jobs = lock(&self.jobs);
            jobs.push_back(job);
            let shed = (jobs.len() > QUEUE_MAX).then(|| jobs.pop_front()).flatten();
            self.cond.notify_one();
            shed
        };
        if let Some(job) = shed {
            let subject = Subject {
                utterance: &job.utterance,
                mode: job.mode,
                convo: job.dialog.is_some(),
            };
            self.record(&subject, &Outcome::unsent("shed"));
        }
    }

    /// The oldest queued job, waiting for one.
    pub fn next_job(&self) -> Job {
        let mut jobs = lock(&self.jobs);
        loop {
            if let Some(job) = jobs.pop_front() {
                return job;
            }
            jobs = self.cond.wait(jobs).unwrap_or_else(PoisonError::into_inner);
        }
    }
}

/// `str(value or "")`, stripped.
fn text_of(value: Option<&Value>) -> String {
    match value.filter(|v| iris_pyjson::truthy(v)) {
        None => String::new(),
        Some(Value::String(s)) => trim(s).to_string(),
        Some(Value::Bool(_)) => "True".into(),
        Some(other) => other.to_string(),
    }
}

/// The millisecond stamp a room json's name carries.
pub fn json_stamp(name: &str) -> Option<i64> {
    let stem = name.strip_suffix(".json")?;
    if stem.is_empty() || !stem.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    stem.parse().ok()
}

fn read_room_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| os_error(&e, path))?;
    serde_json::from_str(&text).map_err(|e| e.to_string())
}

/// The names of the two day directories that count: yesterday's and today's (UTC).
pub fn live_days() -> [String; 2] {
    let now = now_ms();
    [utc_day(now - DAY_MS), utc_day(now)]
}

pub struct Reader {
    shared: Arc<Shared>,
    last_ms: i64,
    /// Room jsons seen and not yet handled, oldest first.
    pending: BTreeMap<i64, PathBuf>,
    /// (heard_ms, text) of any route, the context.
    history: VecDeque<(i64, String)>,
    /// When the candidates of the last minute were accepted.
    recent: VecDeque<Instant>,
    first_failure: HashMap<PathBuf, Instant>,
}

impl Reader {
    pub fn new(shared: Arc<Shared>, start_ms: i64) -> Reader {
        Reader {
            shared,
            last_ms: start_ms,
            pending: BTreeMap::new(),
            history: VecDeque::new(),
            recent: VecDeque::new(),
            first_failure: HashMap::new(),
        }
    }

    /// Whether a file is waiting to become readable.
    pub fn waiting(&self) -> bool {
        !self.pending.is_empty()
    }

    /// A name that appeared in the day directory `dir`.
    pub fn offer(&mut self, dir: &Path, name: &str) {
        if let Some(ms) = json_stamp(name).filter(|&ms| ms > self.last_ms) {
            self.pending.insert(ms, dir.join(name));
        }
    }

    /// Offer everything today's and yesterday's directories hold.
    pub fn scan(&mut self) {
        for day in live_days() {
            let folder = self.shared.paths.room.join(day);
            let entries = match fs::read_dir(&folder) {
                Ok(entries) => entries,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => {
                    let shown = folder.display();
                    warn(&format!("cannot list {shown}: {}", os_error(&e, &folder)));
                    continue;
                }
            };
            for name in entries.flatten().map(|e| e.file_name()) {
                if let Some(name) = name.to_str() {
                    self.offer(&folder, name);
                }
            }
        }
    }

    /// Handle the pending files in time order; one that does not parse yet holds back the rest
    /// for two seconds and is then skipped.
    pub fn drain(&mut self) -> usize {
        let days = live_days();
        let mut handled = 0;
        while let Some((ms, path)) = self.pending.pop_first() {
            let day = path.parent().and_then(Path::file_name);
            if ms <= self.last_ms || !days.iter().any(|d| day.is_some_and(|n| n == d.as_str())) {
                continue;
            }
            let Some(entry) = self.read_entry(&path) else {
                self.pending.insert(ms, path);
                break;
            };
            self.last_ms = ms;
            handled += 1;
            if let Some(data) = entry {
                let dir = path.parent().map(Path::to_path_buf).unwrap_or_default();
                self.consider(data, ms, dir);
            }
        }
        handled
    }

    /// `None` when the file may still appear whole, `Some(None)` when it is given up on.
    fn read_entry(&mut self, path: &Path) -> Option<Option<Value>> {
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        match read_room_json(path) {
            Ok(data) if data.is_object() => {
                self.first_failure.remove(path);
                Some(Some(data))
            }
            Ok(_) => {
                warn(&format!("skipping {name}: not an object"));
                Some(None)
            }
            Err(e) => {
                let now = Instant::now();
                let first = *self.first_failure.entry(path.to_path_buf()).or_insert(now);
                if now.duration_since(first) < PARTIAL {
                    return None;
                }
                self.first_failure.remove(path);
                warn(&format!("skipping {name}: {e}"));
                Some(None)
            }
        }
    }

    /// One utterance: queue it when it is a candidate, then remember it as context. Her own
    /// speech is neither.
    fn consider(&mut self, data: Value, ms: i64, dir: PathBuf) {
        if data.get("speaking") == Some(&Value::Bool(true)) {
            return;
        }
        let text = text_of(data.get("text"));
        let heard = data.get("heard_ms").and_then(Value::as_i64);
        let heard_ms = heard.filter(|&h| h > 0).unwrap_or(ms);
        if text.is_empty() {
            return;
        }
        let route = data.get("route").and_then(Value::as_str);
        if matches!(route, Some("wake" | "bare" | "follow")) {
            let mut answered = lock(&self.shared.answered);
            answered.push_back(heard_ms);
            while answered.len() > ANSWERED_MAX {
                answered.pop_front();
            }
        }
        if route == Some("ignored") {
            let utterance = Utterance {
                data,
                text: text.clone(),
                heard_ms,
                ms,
                dir,
            };
            self.judge_candidate(utterance);
        }
        self.history.push_back((heard_ms, text));
        while self.history.len() > HISTORY_MAX {
            self.history.pop_front();
        }
    }

    /// The earlier utterances inside the window. In a conversation the ones said to her are
    /// marked.
    fn context_for(&self, heard_ms: i64, mark: bool) -> Vec<Line> {
        let config = &self.shared.config;
        let limit = config.context_s * 1000.0;
        let answered = lock(&self.shared.answered);
        let inside: Vec<Line> = self
            .history
            .iter()
            .filter(|(h, _)| {
                let age = heard_ms.saturating_sub(*h);
                age >= 0 && age as f64 <= limit
            })
            .map(|(h, t)| Line {
                age_s: heard_ms.saturating_sub(*h) as f64 / 1000.0,
                text: if mark && answered.contains(h) {
                    format!("(to Iris) {t}")
                } else {
                    t.clone()
                },
            })
            .collect();
        let skip = inside.len().saturating_sub(config.context_n);
        inside.into_iter().skip(skip).collect()
    }

    /// The conversation an utterance heard at `heard_ms` is part of, if any: a recent exchange
    /// of the relay's, or a line of his to her in the room.
    fn conversation(&self, heard_ms: i64) -> Option<Vec<Turn>> {
        let config = &self.shared.config;
        let window = config.convo_s * 1000.0;
        let room = config.convo_room_s * 1000.0;
        let mut dialog = rules::load_dialog(&self.shared.paths.dialog);
        dialog.retain(|e| {
            let age = heard_ms.saturating_sub(e.at_ms);
            age >= -rules::DIALOG_SLACK_MS && age as f64 <= window
        });
        let said_to_her = lock(&self.shared.answered).iter().any(|&h| {
            let age = heard_ms.saturating_sub(h);
            age >= 0 && age as f64 <= room
        });
        if dialog.is_empty() && !said_to_her {
            return None;
        }
        let skip = dialog.len().saturating_sub(rules::DIALOG_SHOWN);
        let turns = dialog.into_iter().skip(skip).map(|e| Turn {
            age_s: heard_ms.saturating_sub(e.at_ms).max(0) as f64 / 1000.0,
            said: e.said,
            reply: e.reply,
        });
        Some(turns.collect())
    }

    /// Whether a candidate goes over the rate cap; a name-like one may go on up to twice it.
    /// One that is let through is counted.
    fn over_cap(&mut self, like: bool) -> bool {
        let (now, cap) = (Instant::now(), self.shared.config.max_per_min);
        let minute = Duration::from_secs(60);
        while self
            .recent
            .front()
            .is_some_and(|&t| now.duration_since(t) > minute)
        {
            self.recent.pop_front();
        }
        let count = self.recent.len();
        if count < cap || (like && count < cap.saturating_mul(2)) {
            self.recent.push_back(now);
            return false;
        }
        true
    }

    /// Queue a line the rule ignored when the mode or a conversation says it goes to the model;
    /// log the others.
    fn judge_candidate(&mut self, utterance: Utterance) {
        let yday = local_date(now_ms() / 1000).yday;
        let paths = &self.shared.paths;
        let mode = rules::load_mode(&paths.mode_file, &self.shared.config.env_mode, yday);
        if mode == Mode::Off {
            return;
        }
        let dialog = self.conversation(utterance.heard_ms);
        let convo = dialog.is_some();
        let context = self.context_for(utterance.heard_ms, convo);
        if !(convo || rules::eligible(mode, &utterance.text)) {
            let subject = Subject {
                utterance: &utterance,
                mode,
                convo: false,
            };
            self.shared.record(&subject, &Outcome::unsent("skipped"));
            return;
        }
        if self.over_cap(rules::name_like(&utterance.text)) {
            let subject = Subject {
                utterance: &utterance,
                mode,
                convo,
            };
            self.shared.record(&subject, &Outcome::unsent("shed"));
            return;
        }
        self.shared.enqueue(Job {
            utterance,
            mode,
            context,
            dialog,
        });
    }
}

pub struct Worker {
    shared: Arc<Shared>,
    backoff_until: Option<Instant>,
}

impl Worker {
    pub fn new(shared: Arc<Shared>) -> Worker {
        Worker {
            shared,
            backoff_until: None,
        }
    }

    /// Ask the model about `job` and spool it on a timely yes.
    pub fn settle(&mut self, job: &Job) {
        let shared = Arc::clone(&self.shared);
        let (utterance, config) = (&job.utterance, &shared.config);
        let subject = Subject {
            utterance,
            mode: job.mode,
            convo: job.dialog.is_some(),
        };
        if rules::is_late(utterance.heard_ms, now_ms(), config.max_age_s) {
            shared.record(&subject, &Outcome::unsent("late"));
            return;
        }
        let backing_off = self.backoff_until.is_some_and(|t| Instant::now() < t);
        if config.url.is_empty() || backing_off {
            shared.record(&subject, &Outcome::unsent("error"));
            return;
        }
        let started = Instant::now();
        let answer = ask(&Question {
            url: &config.url,
            model: &config.model,
            context: &job.context,
            text: &utterance.text,
            dialog: job.dialog.as_deref(),
            timeout_s: config.timeout_s,
        });
        let latency_s = Some(started.elapsed().as_secs_f64());
        let (verdict, spooled) = match answer {
            Ok(reply) => self.act(job, &reply),
            Err(e) => {
                if e.connection {
                    self.backoff_until = Some(Instant::now() + BACKOFF);
                }
                warn(&format!("model error: {}", e.message));
                ("error", false)
            }
        };
        let outcome = Outcome {
            sent: true,
            verdict,
            latency_s,
            spooled,
        };
        shared.record(&subject, &outcome);
    }

    /// The verdict on a reply, and whether it was spooled.
    fn act(&self, job: &Job, reply: &str) -> (&'static str, bool) {
        let utterance = &job.utterance;
        let max_age = self.shared.config.max_age_s;
        match rules::parse_verdict(reply) {
            Verdict::No => ("no", false),
            Verdict::Unparsed => ("unparsed", false),
            Verdict::Yes if rules::is_late(utterance.heard_ms, now_ms(), max_age) => {
                ("late", false)
            }
            Verdict::Yes if self.shared.superseded(utterance.heard_ms) => ("superseded", false),
            Verdict::Yes => ("yes", self.spool_yes(job)),
        }
    }

    fn spool_yes(&self, job: &Job) -> bool {
        let utterance = &job.utterance;
        let named = utterance.data.get("wav").filter(|v| iris_pyjson::truthy(v));
        let wav = match named {
            Some(Value::String(name)) => name.clone(),
            Some(other) => py_repr(&other.to_string()),
            None => format!("{}.wav", utterance.ms),
        };
        let session = spool::Session {
            text: &utterance.text,
            heard_ms: utterance.heard_ms,
            mode: job.mode.as_str(),
            reason: job.dialog.is_some().then_some("conversation"),
        };
        let spool_dir = &self.shared.paths.spool;
        match spool::publish(spool_dir, &utterance.dir.join(wav), &session, None) {
            Ok(_) => true,
            Err(e) => {
                warn(&format!("cannot spool: {e}"));
                false
            }
        }
    }
}
