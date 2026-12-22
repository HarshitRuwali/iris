//! One request and what follows it around: his words and where they came from ([`Req`]), its
//! claim on `.pending` ([`Token`]), and the yes/no questions that may be put to him.

use std::hash::{Hash, Hasher};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Weak};

use iris_intents::{Intent, Origin};
use iris_spool::NameAt;
use serde_json::Value;

use crate::clock::{lock, log, Clock};
use crate::fault::io_kind;
use crate::hermes::HeldRun;
use crate::memory::Search;
use crate::text::same_words;

/// Whether speech of this origin came with her name or in the window after her reply.
pub fn is_wake(origin: Origin) -> bool {
    matches!(origin, Origin::Wake | Origin::Follow)
}

/// One wake or follow request in flight, counted by [`Pending`] until it is released.
#[derive(Debug)]
pub struct PendingToken {
    id: u64,
    pub born: f64,
    owner: Weak<Pending>,
    closed: AtomicBool,
    cancelled: AtomicBool,
}

/// Shared by every copy of the request.
pub type Token = Arc<PendingToken>;

impl PartialEq for PendingToken {
    fn eq(&self, other: &PendingToken) -> bool {
        self.id == other.id
    }
}
impl Eq for PendingToken {}
impl Hash for PendingToken {
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.id.hash(state);
    }
}

impl PendingToken {
    /// The request is over. Safe to call twice.
    pub fn release(&self) {
        self.closed.store(true, Ordering::SeqCst);
        if let Some(owner) = self.owner.upgrade() {
            owner.close(self.id);
        }
    }

    /// Released or expired: no longer a request in flight.
    pub fn closed(&self) -> bool {
        self.closed.load(Ordering::SeqCst)
    }

    /// He stopped the request: nothing more of it may be started, said, posted or remembered,
    /// wherever a thread of it still is.
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    pub fn cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }
}

/// The `.pending` file: there while any wake or follow request is in flight, so the listener
/// keeps the music down between the pieces of a reply.
#[derive(Debug)]
pub struct Pending {
    file: PathBuf,
    max_s: f64,
    tokens: Mutex<Vec<Token>>,
}

impl Pending {
    pub fn new(file: PathBuf, max_s: f64) -> Arc<Pending> {
        Arc::new(Pending {
            file,
            max_s,
            tokens: Mutex::new(Vec::new()),
        })
    }

    /// A request starts at `now`.
    pub fn claim(self: &Arc<Self>, now: f64) -> Token {
        static IDS: AtomicU64 = AtomicU64::new(1);
        let token = Arc::new(PendingToken {
            id: IDS.fetch_add(1, Ordering::Relaxed),
            born: now,
            owner: Arc::downgrade(self),
            closed: AtomicBool::new(false),
            cancelled: AtomicBool::new(false),
        });
        let mut tokens = lock(&self.tokens);
        tokens.push(Arc::clone(&token));
        self.write(&tokens);
        token
    }

    fn close(&self, id: u64) {
        let mut tokens = lock(&self.tokens);
        let before = tokens.len();
        tokens.retain(|t| t.id != id);
        if tokens.len() != before {
            self.write(&tokens);
        }
    }

    /// Drop the requests older than the limit: one whose end was never reached must not hold
    /// the music down for good.
    pub fn sweep(&self, now: f64) {
        let mut tokens = lock(&self.tokens);
        let old = |t: &Token| now - t.born > self.max_s;
        let expired: Vec<Token> = tokens.iter().filter(|t| old(t)).cloned().collect();
        if expired.is_empty() {
            return;
        }
        log(&format!(
            "pending: {} request(s) expired after {} s",
            expired.len(),
            self.max_s
        ));
        tokens.retain(|t| !old(t));
        self.write(&tokens);
        for token in expired {
            token.closed.store(true, Ordering::SeqCst);
        }
    }

    /// The file exists exactly while there are tokens.
    fn write(&self, tokens: &[Token]) {
        let done = if tokens.is_empty() {
            crate::files::remove(&self.file)
        } else {
            crate::files::touch(&self.file)
        };
        if let Err(e) = done {
            log(&format!("cannot update .pending: {}", io_kind(&e)));
        }
    }
}

/// What a session means as a local command.
#[derive(Clone, Debug, Default)]
pub struct LocalCommand {
    pub intent: Option<Intent>,
    /// One request said as several commands: his words for each and its intent.
    pub several: Vec<(String, Intent)>,
    /// The intent is the listener's own.
    pub listened: bool,
    /// The words the matcher read when they are not the words said, `""` otherwise.
    pub rewritten: String,
    /// The player's state when it was decided, read only for a rewrite.
    pub music: Music,
}

impl LocalCommand {
    pub fn is_local(&self) -> bool {
        self.intent.is_some() || !self.several.is_empty()
    }
}

/// What the player was doing.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Music {
    #[default]
    None,
    Paused,
    Playing,
}

impl Music {
    pub fn as_str(self) -> &'static str {
        match self {
            Music::None => "none",
            Music::Paused => "paused",
            Music::Playing => "playing",
        }
    }
}

/// How a repaired request ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Ended {
    Ran,
    Confirmed,
    Refused,
    NoAnswer,
    Failed,
}

/// Told once how the request ended.
pub type OnDone = Arc<dyn Fn(Ended) + Send + Sync>;

/// The one line said while Hermes works on a request.
#[derive(Debug)]
pub struct Bridge {
    pub line: String,
    used: AtomicBool,
}

impl Bridge {
    pub fn new(line: String) -> Bridge {
        Bridge {
            line,
            used: AtomicBool::new(false),
        }
    }

    /// True the first time only.
    pub fn take(&self) -> bool {
        !self.used.swap(true, Ordering::SeqCst)
    }
}

/// What became of the Hermes run held beside the fast tier.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Spec {
    Adopted,
    Stopped,
    Restarted,
}

/// One voice session as a request. Cheap to copy: the copies share the token, the held run, the
/// bridge line and the resolved command.
#[derive(Clone)]
pub struct Req {
    pub text: String,
    pub origin: Origin,
    pub wav: Option<PathBuf>,
    pub note: Option<PathBuf>,
    /// Unix seconds at which the session reached the relay, 0 when unknown.
    pub at: f64,
    /// The command after an acknowledged bare wake.
    pub bare: bool,
    /// What Hermes is asked when the fast tier repaired the transcript, and the model for it:
    /// kept while the request waits for a slot.
    pub ask: Option<String>,
    pub model: Option<String>,
    pub heard_ms: u64,
    /// Seconds the fast tier took, when it ran.
    pub fast_s: Option<f64>,
    /// `lookup` or `hermes`, where the fast tier sent it.
    pub route: &'static str,
    pub intent: Option<Value>,
    pub early: bool,
    pub memory: Option<Arc<Search>>,
    pub weak: bool,
    pub busy: u64,
    pub held: Option<Arc<HeldRun>>,
    pub spec: Option<Spec>,
    pub bridge: Option<Arc<Bridge>>,
    pub pend: Option<Token>,
    /// His words are in the room already.
    pub posted: bool,
    pub name_at: Option<NameAt>,
    /// What it means as a local command, resolved once for all copies of the same words.
    pub plan: Option<Arc<LocalCommand>>,
    /// Her question, when this is his answer to it.
    pub answers: String,
    /// A score said it is his voice.
    pub his: Arc<AtomicBool>,
    pub judged: bool,
    pub judge_mode: String,
    /// The request a confirmed "Did you mean ...?" runs as.
    pub confirmed: bool,
    /// The words acted on for a garbled session.
    pub acted: String,
    pub on_done: Option<OnDone>,
    /// The fast tier's repair, when it was used.
    pub repair: String,
}

impl Req {
    /// A request of these words and nothing else.
    pub fn new(text: impl Into<String>, origin: Origin, at: f64) -> Req {
        Req {
            text: text.into(),
            origin,
            wav: None,
            note: None,
            at,
            bare: false,
            ask: None,
            model: None,
            heard_ms: 0,
            fast_s: None,
            route: "",
            intent: None,
            early: false,
            memory: None,
            weak: false,
            busy: 0,
            held: None,
            spec: None,
            bridge: None,
            pend: None,
            posted: false,
            name_at: None,
            plan: None,
            answers: String::new(),
            his: Arc::new(AtomicBool::new(false)),
            judged: false,
            judge_mode: String::new(),
            confirmed: false,
            acted: String::new(),
            on_done: None,
            repair: String::new(),
        }
    }

    pub fn words(&self) -> usize {
        self.text.split_whitespace().count()
    }

    /// The request is over: `.pending` no longer waits for it.
    pub fn release(&self) {
        if let Some(token) = &self.pend {
            token.release();
        }
    }

    /// He stopped the request.
    pub fn cancelled(&self) -> bool {
        self.pend.as_ref().is_some_and(|t| t.cancelled())
    }

    /// A sound-alike wake heard over other talk: probably other people.
    pub fn weak_busy(&self, least: u64) -> bool {
        self.origin == Origin::Wake && self.weak && self.busy >= least
    }

    /// The room post of his words, with the repair beside them when it says something else.
    pub fn you_line(&self) -> String {
        if self.text.is_empty() {
            return "You: (no words)".to_string();
        }
        if !self.repair.is_empty() && !same_words(&self.repair, &self.text) {
            return format!("You: heard: {} → understood: {}", self.text, self.repair);
        }
        format!("You: {}", self.text)
    }

    /// The recording, when it is there.
    pub fn recording(&self) -> Option<PathBuf> {
        self.wav.clone().filter(|w| w.is_file())
    }

    /// Delete the recording, and the json too.
    pub fn discard(&self) {
        for file in [&self.wav, &self.note].into_iter().flatten() {
            let _ = std::fs::remove_file(file);
        }
    }

    /// Delete the recording only.
    pub fn discard_audio(&self) {
        if let Some(wav) = &self.wav {
            let _ = std::fs::remove_file(wav);
        }
    }

    /// The id a test session's log lines carry, `""` without a session file.
    pub fn test_id(&self) -> String {
        let stem = self.note.as_ref().and_then(|n| n.file_stem());
        stem.map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default()
    }

    /// The end of a latency line. `path` overrides where the fast tier sent the request.
    pub fn latency_tags(&self, path: Option<&str>) -> String {
        let path = path.unwrap_or(if self.route.is_empty() {
            "hermes"
        } else {
            self.route
        });
        let mut tags = format!("path={path}");
        if self.heard_ms > 0 && self.at > 0.0 {
            let listen = (self.at - self.heard_ms as f64 / 1000.0).max(0.0);
            tags.push_str(&format!(" listen={listen:.2}"));
        }
        if let Some(fast) = self.fast_s {
            tags.push_str(&format!(" fast={fast:.2}"));
        }
        match self.spec {
            Some(Spec::Adopted) => tags.push_str(" spec=adopted"),
            Some(Spec::Stopped) => tags.push_str(" spec=stopped"),
            Some(Spec::Restarted) => tags.push_str(" spec=restarted"),
            None => {}
        }
        if self.early && path == "local" {
            tags.push_str(" early=yes");
        }
        tags
    }
}

/// Who asked a yes/no question.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Asker {
    /// Hermes wants an approval.
    Approval,
    /// Iris asked, in a Hermes session.
    Confirm,
    /// "Did you mean ...?"
    Guess,
}

#[derive(Clone, Copy, Debug, Default)]
struct Asked {
    spoken_at: Option<f64>,
    announced: bool,
    reminded: bool,
    closed: bool,
    posted: bool,
    since: f64,
}

/// A yes/no question put to him. Nothing can answer it before it was spoken.
#[derive(Debug)]
pub struct Question {
    pub asker: Asker,
    pub run: String,
    pub session: String,
    /// What is said to ask it.
    pub prompt: String,
    pub asked_at: f64,
    state: Mutex<Asked>,
}

/// A later reply waits this long for an earlier request, and a prompt that was never spoken gets
/// this much longer.
pub const HOLD_S: f64 = 20.0;

impl Question {
    pub fn new(asker: Asker, run: &str, session: &str, prompt: String, now: f64) -> Arc<Question> {
        Arc::new(Question {
            asker,
            run: run.to_string(),
            session: session.to_string(),
            prompt,
            asked_at: now,
            state: Mutex::new(Asked::default()),
        })
    }

    pub fn spoken_at(&self) -> Option<f64> {
        lock(&self.state).spoken_at
    }

    /// It has just been said. False (and nothing changes) when it was closed meanwhile.
    pub fn said(&self, clock: &dyn Clock) -> bool {
        let mut state = lock(&self.state);
        if state.closed {
            return false;
        }
        state.spoken_at = Some(clock.now());
        true
    }

    pub fn closed(&self) -> bool {
        lock(&self.state).closed
    }

    /// Answered, lapsed or stopped: a prompt still waiting to be spoken is skipped.
    pub fn close(&self) {
        lock(&self.state).closed = true;
    }

    pub fn announced(&self) -> bool {
        lock(&self.state).announced
    }

    pub fn announce(&self) {
        lock(&self.state).announced = true;
    }

    pub fn reminded(&self) -> bool {
        lock(&self.state).reminded
    }

    /// True the first time: he is reminded of a question once.
    pub fn remind(&self) -> bool {
        !std::mem::replace(&mut lock(&self.state).reminded, true)
    }

    /// True the first time: one answer goes to the gateway.
    pub fn post(&self) -> bool {
        !std::mem::replace(&mut lock(&self.state).posted, true)
    }

    /// The gateway still holds the approval: the question is open again.
    pub fn reopen(&self) {
        let mut state = lock(&self.state);
        state.closed = false;
        state.announced = true;
        state.posted = false;
    }

    /// Its time starts over at `now` (the end of a call).
    pub fn restart(&self, now: f64) {
        lock(&self.state).since = now;
    }

    /// When it lapses as "no".
    pub fn lapse_at(&self, lapse_s: f64) -> f64 {
        let state = lock(&self.state);
        match state.spoken_at {
            Some(at) => at.max(state.since) + lapse_s,
            None => self.asked_at.max(state.since) + lapse_s + HOLD_S,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    #[test]
    fn the_pending_file_goes_with_the_last_request_and_an_old_one_expires() {
        let dir = Scratch::new("pending").expect("scratch");
        let pending = Pending::new(dir.join(".pending"), 120.0);
        let (a, b) = (pending.claim(0.0), pending.claim(100.0));
        a.release();
        a.release();
        assert!(a.closed() && !b.closed() && dir.join(".pending").exists());
        pending.sweep(219.0);
        assert!(!b.closed());
        pending.sweep(221.0);
        assert!(b.closed() && !dir.join(".pending").exists());
        assert_ne!(a, b);
    }

    #[test]
    fn a_question_lapses_from_when_it_was_said_and_later_when_it_never_was() {
        let q = Question::new(Asker::Confirm, "r", "s", "Sure?".into(), 10.0);
        assert_eq!(q.lapse_at(120.0), 150.0);
        q.restart(40.0);
        assert_eq!(q.lapse_at(120.0), 180.0);
        assert!(q.remind() && !q.remind() && q.post() && !q.post());
    }

    #[test]
    fn the_latency_tags_are_what_iris_latency_reads() {
        let mut req = Req::new("x", Origin::Wake, 12.5);
        assert_eq!(req.latency_tags(None), "path=hermes");
        req.heard_ms = 11_250;
        req.early = true;
        assert_eq!(
            req.latency_tags(Some("local")),
            "path=local listen=1.25 early=yes"
        );
        req.route = "lookup";
        req.fast_s = Some(0.5);
        req.spec = Some(Spec::Restarted);
        assert_eq!(
            req.latency_tags(None),
            "path=lookup listen=1.25 fast=0.50 spec=restarted"
        );
    }
}
