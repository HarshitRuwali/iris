//! The relay's state and the life of a Hermes run: the slot it holds, the body it is given, how
//! it is started, and what is done with its reply.
//!
//! One lock guards the state and nothing else. What waits on the network or on a child process is
//! decided under it, queued ([`State::later`]) and done by [`Relay::locked`] once it is free. The
//! rules are those of "The relay lock" in `docs/voice/development.md`.

use std::collections::{HashSet, VecDeque};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, Weak};

use iris_core::text::trim;
use iris_intents::Origin;
use serde_json::{json, Map, Value};

use crate::background::{mark_mentioned, Job, Jobs};
use crate::clock::{lock, log, spawn, strftime};
use crate::fast::FastTier;
use crate::fault::{Fault, Outcome};
use crate::focus::Focus;
use crate::hermes::{Fate, Gateway, HeldRun, Watched, Watcher};
use crate::local::LocalState;
use crate::memory::Search;
use crate::prompt;
use crate::records::{Exchange, RECENT_S};
use crate::request::{is_wake, Asker, Question, Req, Token};
use crate::shared::Shared;
use crate::stream::{Owner, ReplyStream, RunFacts};
use crate::text::{cut, is_ignore};
use crate::timers::Timers;
use crate::voice::{Item, Room, Voice};
use crate::work::without_headers;

/// Runs at once, a held one counted.
pub const MAX_PARALLEL: usize = 4;
/// Exchanges kept, and how many are left when there are more: the history grows only at its end,
/// so the model's cache of it holds.
const HISTORY_MOST: usize = 12;
const HISTORY_KEEP: usize = 6;
/// Exchanges the desk session has not seen that are remembered, and told of.
const UNSEEN_MOST: usize = 24;
const MISSED_MOST: usize = 6;
/// No memory search is made for this long after one failed.
const MEMORY_BACKOFF_S: f64 = 300.0;

/// Said when a request she has spoken for gets an `[IGNORE]`.
pub const NOT_CAUGHT: &str = "Sorry, I didn't catch that.";

/// Work to do once the lock is free.
pub type Later = Box<dyn FnOnce(&Relay) -> Outcome<()> + Send>;

/// A run in progress, or one whose POST is not answered yet.
pub struct Run {
    /// The gateway's id; `starting-<seq>` until it answers, `fast-<ms>` for the fast tier's own.
    pub id: String,
    pub session: String,
    pub seq: u64,
    pub started: f64,
    /// When it last handed speech over.
    spoke: Option<f64>,
    pub req: Req,
    /// Its "You:" is still to be posted.
    you: bool,
    model: Option<String>,
    /// The repair Hermes was asked instead of his words, for a second try.
    ask: Option<String>,
    pub starting: bool,
}

impl Run {
    /// Whether it has a run at the gateway.
    pub fn is_hermes(&self) -> bool {
        !self.starting && !self.id.starts_with("fast-")
    }
}

/// A finished exchange in the history.
#[derive(Clone)]
pub struct Past {
    /// Names it, to say later how a question of hers ended.
    pub id: u64,
    pub exchange: Exchange,
    /// It held work content: never shown to the fast tier.
    work: bool,
    /// It began with a session checked against his voice.
    his: bool,
}

/// The warm session requests share, in which Hermes keeps the conversation itself.
pub struct DeskSession {
    pub id: String,
    /// Last used (unix seconds).
    at: f64,
    /// Its first run was started.
    ready: bool,
    turns: u64,
    chars: u64,
}

/// One request in flight and what follows it.
pub struct Flight {
    pub token: Token,
    pub watchers: Vec<Arc<Watcher>>,
    pub streams: Vec<Arc<ReplyStream>>,
    /// The Hermes sessions its runs were started in.
    pub sessions: HashSet<String>,
    /// It is more than a local command.
    pub work: bool,
}

/// A "yes" that waits a moment for a "but don't".
pub struct PendingYes {
    pub question: Arc<Question>,
    pub due: f64,
    pub pend: Option<Token>,
}

/// What the lock guards.
#[derive(Default)]
pub struct State {
    pub runs: Vec<Run>,
    /// Requests that wait for a slot.
    pub waiting: VecDeque<Req>,
    pub held: Vec<Arc<HeldRun>>,
    pub flights: Vec<Flight>,
    /// Requests a plain barge-in holds for a moment, and until when (steady seconds).
    pub settling: HashSet<Token>,
    pub settle_until: f64,
    /// When a hold last opened the follow window (steady seconds).
    pub follow_at: f64,
    pub history: Vec<Past>,
    /// What the desk session was not told of yet; an announcement has no words of his.
    unseen: Vec<Past>,
    /// Open yes/no questions, oldest first.
    pub questions: Vec<Arc<Question>>,
    pub guess: Option<crate::questions::Guess>,
    /// When the newest wake or follow session arrived.
    pub latest_at: f64,
    pub pending_yes: Option<PendingYes>,
    seq: u64,
    stamp: u64,
    pasts: u64,
    pub desk: Option<DeskSession>,
    memory_off_until: f64,
    /// Questions stopped lapsing because he is on a call.
    pub in_call: bool,
    later: Vec<Later>,
}

/// A run body built under the lock, without what has to be read from files or players.
struct Draft {
    body: Map<String, Value>,
    text: String,
    /// The notes of its input before and after the background note.
    head: Vec<String>,
    memory: String,
    /// A request of its own, which carries the notes.
    fresh: bool,
    how: &'static str,
}

/// A run whose slot is taken and whose POST is still to go out.
struct Launch {
    /// The reservation, `None` for a test run.
    key: Option<String>,
    req: Req,
    /// The session of an answer to her own question.
    session: Option<String>,
    test: bool,
    draft: Draft,
    /// It waited for a slot: a failure is logged and not said.
    queued: bool,
}

/// A run the gateway started.
pub struct Posted {
    pub id: String,
    pub model: Option<String>,
    pub session: String,
}

/// How a run is started.
#[derive(Clone, Default)]
pub struct Lane {
    /// The session that asked, when this is his answer.
    pub session: Option<String>,
    pub test: bool,
    /// The fast tier was asked already.
    pub decided: bool,
    /// What Hermes is asked instead of his words, and on which model.
    pub text: Option<String>,
    pub model: Option<String>,
    pub queued: bool,
}

/// The relay.
pub struct Relay {
    me: Weak<Relay>,
    pub shared: Arc<Shared>,
    pub voice: Arc<Voice>,
    pub gateway: Gateway,
    pub timers: Arc<Timers>,
    pub focus: Focus,
    pub local: LocalState,
    pub fast: FastTier,
    state: Mutex<State>,
}

/// An exchange as a phrase, each part cut.
fn phrase(e: &Exchange, limit: usize) -> String {
    let reply = cut(&e.reply, limit);
    if e.said.is_empty() {
        return format!("Iris said aloud \"{reply}\"");
    }
    let said = cut(&e.said, limit);
    format!("he said \"{said}\", Iris replied \"{reply}\"")
}

impl State {
    /// Do `work` once the lock is free, on this thread.
    pub fn later(&mut self, work: impl FnOnce(&Relay) -> Outcome<()> + Send + 'static) {
        self.later.push(Box::new(work));
    }

    pub fn run(&self, id: &str) -> Option<&Run> {
        self.runs.iter().find(|r| r.id == id)
    }

    fn take_run(&mut self, id: &str) -> Option<Run> {
        let at = self.runs.iter().position(|r| r.id == id)?;
        Some(self.runs.remove(at))
    }

    fn slots_used(&self) -> usize {
        self.runs.len() + self.held.len()
    }

    /// Whether a run of the request `token` is going.
    fn has_runs(&self, token: &Token) -> bool {
        let of = |t: &Option<Token>| t.as_ref() == Some(token);
        self.runs.iter().any(|r| of(&r.req.pend)) || self.held.iter().any(|h| of(&h.pend))
    }

    // ---- the requests in flight ----

    /// The flight of `req`, made when there is none. `None` for a request that has no claim or
    /// is over.
    pub fn flight(&mut self, req: &Req) -> Option<&mut Flight> {
        let token = req.pend.as_ref()?;
        let known = self.flights.iter().position(|f| f.token == *token);
        if known.is_none() && token.closed() {
            return None;
        }
        let at = known.unwrap_or_else(|| {
            self.flights.push(Flight {
                token: Arc::clone(token),
                watchers: Vec::new(),
                streams: Vec::new(),
                sessions: HashSet::new(),
                work: false,
            });
            self.flights.len() - 1
        });
        self.flights.get_mut(at)
    }

    /// Whether a flight still counts: its request is not over, or a run of it is going.
    fn is_active(&self, flight: &Flight) -> bool {
        !flight.token.closed() || self.has_runs(&flight.token)
    }

    /// The requests in flight, oldest first, without `except`.
    pub fn active(&self, except: Option<&Token>) -> Vec<&Flight> {
        let counts = |f: &&Flight| Some(&f.token) != except && self.is_active(f);
        let mut flights: Vec<&Flight> = self.flights.iter().filter(counts).collect();
        flights.sort_by(|a, b| a.token.born.total_cmp(&b.token.born));
        flights
    }

    fn sweep_flights(&mut self) {
        let over: Vec<Token> = self
            .flights
            .iter()
            .filter(|f| !self.is_active(f))
            .map(|f| Arc::clone(&f.token))
            .collect();
        if !over.is_empty() {
            self.flights.retain(|f| !over.contains(&f.token));
        }
    }

    // ---- the desk session ----

    /// The next request gets a new desk session.
    pub fn roll_desk(&mut self, why: &str) {
        if self.desk.take().is_some() {
            log(&format!("desk session: rolled over ({why})"));
        }
    }

    pub fn is_desk(&self, session: &str) -> bool {
        self.desk.as_ref().is_some_and(|d| d.id == session)
    }

    /// A run was started in `session` with `sent` characters: when that is the desk session it
    /// knows the exchanges it was `told` of now (`None`: all).
    fn desk_started(&mut self, session: &str, sent: usize, told: Option<&[Exchange]>, now: f64) {
        let Some(desk) = self.desk.as_mut().filter(|d| d.id == session) else {
            return;
        };
        desk.at = now;
        desk.ready = true;
        desk.turns += 1;
        desk.chars += sent as u64;
        match told {
            None => self.unseen.clear(),
            Some(told) => self.unseen.retain(|p| !told.contains(&p.exchange)),
        }
    }

    /// A held run that went into the desk session is not adopted: Hermes keeps the turn it was
    /// given, so the session is left behind, unless nothing was ever sent.
    pub fn dirty_desk(&mut self, held: &HeldRun) {
        if self.is_desk(&held.sid) && !held.was_unsent() {
            self.roll_desk("held run stopped");
        }
    }

    /// An answer to a question asked in `session` may still come.
    fn is_asked_in(&self, session: &str) -> bool {
        let waiting = self.pending_yes.iter().map(|p| &p.question);
        self.questions
            .iter()
            .chain(waiting)
            .any(|q| q.asker == Asker::Confirm && q.session == session)
    }

    // ---- the conversation ----

    /// The recent exchanges, oldest first; for the fast tier without the work ones.
    pub fn recent(&self, now: f64, fast: bool) -> Vec<Exchange> {
        let fits = |p: &&Past| p.exchange.at >= now - RECENT_S && !(fast && p.work);
        let recent: Vec<Exchange> = self
            .history
            .iter()
            .filter(fits)
            .map(|p| p.exchange.clone())
            .collect();
        recent[recent.len().saturating_sub(HISTORY_MOST)..].to_vec()
    }

    fn miss(&mut self, past: Past) {
        self.unseen.push(past);
        let over = self.unseen.len().saturating_sub(UNSEEN_MOST);
        self.unseen.drain(..over);
    }

    /// He heard something the desk session did not say.
    pub fn announced(&mut self, text: &str, now: f64) {
        self.pasts += 1;
        let exchange = Exchange {
            at: now,
            said: String::new(),
            reply: text.to_string(),
        };
        self.miss(Past {
            id: self.pasts,
            exchange,
            work: false,
            his: false,
        });
    }

    /// The exchange `id` ended as `reply` after all.
    pub fn amend(&mut self, id: u64, reply: &str) {
        for past in self.history.iter_mut().chain(&mut self.unseen) {
            if past.id == id {
                past.exchange.reply = reply.to_string();
            }
        }
    }

    /// The note a new desk session starts with: the recent conversation.
    fn seed_note(&self, now: f64) -> String {
        let told = self.unseen.iter().filter(|p| p.exchange.said.is_empty());
        let mut recent: Vec<&Exchange> = self
            .history
            .iter()
            .chain(told)
            .map(|p| &p.exchange)
            .collect();
        recent.retain(|e| e.at >= now - RECENT_S);
        recent.sort_by(|a, b| a.at.total_cmp(&b.at));
        let recent = &recent[recent.len().saturating_sub(HISTORY_MOST)..];
        if recent.is_empty() {
            return String::new();
        }
        let list: Vec<String> = recent.iter().map(|e| phrase(e, 300)).collect();
        format!("[Recent conversation, oldest first: {}]", list.join(" | "))
    }

    /// The note on what the desk session missed since its last turn.
    fn missed_note(&self, now: f64) -> String {
        let fits = |e: &&Exchange| e.at >= now - RECENT_S;
        let recent: Vec<&Exchange> = self
            .unseen
            .iter()
            .map(|p| &p.exchange)
            .filter(fits)
            .collect();
        let recent = &recent[recent.len().saturating_sub(MISSED_MOST)..];
        if recent.is_empty() {
            return String::new();
        }
        let list: Vec<String> = recent.iter().map(|e| phrase(e, 200)).collect();
        format!(
            "[Handled without you since your last turn here: {}]",
            list.join(" | ")
        )
    }
}

impl Relay {
    pub fn new(shared: Arc<Shared>) -> Arc<Relay> {
        let voice = Voice::new(Arc::clone(&shared));
        let config = &shared.config;
        let focus = Focus::new(
            Arc::clone(&shared.fx.clock),
            config.sound.lamp_state.clone(),
            config.talk.context_s,
            config.talk.music_context_s,
        );
        Arc::new_cyclic(|me| Relay {
            me: Weak::clone(me),
            gateway: Gateway::new(config.agent.clone()),
            timers: Timers::new(Arc::clone(&shared), Arc::clone(&voice)),
            focus,
            local: LocalState::default(),
            fast: FastTier::default(),
            state: Mutex::default(),
            voice,
            shared: Arc::clone(&shared),
        })
    }

    /// This relay, to keep. It lives as long as the process.
    pub fn arc(&self) -> Arc<Relay> {
        match self.me.upgrade() {
            Some(relay) => relay,
            // a method runs, so somebody holds the relay
            None => unreachable!("the relay is gone while it runs"),
        }
    }

    /// Run `body` in a thread with this relay.
    pub fn aside(&self, name: &'static str, body: impl FnOnce(&Relay) + Send + 'static) {
        let relay = self.arc();
        spawn(name, move || body(&relay));
    }

    /// Do `body` under the lock, then what it queued. The first failure of the queued work is
    /// returned, the others are logged.
    pub fn locked<R>(&self, body: impl FnOnce(&mut State) -> R) -> Outcome<R> {
        let (out, work) = {
            let mut state = lock(&self.state);
            let out = body(&mut state);
            (out, std::mem::take(&mut state.later))
        };
        let mut first = None;
        for work in work {
            match work(self) {
                Err(e) if first.is_none() => first = Some(e),
                Err(e) => log(&format!("queued work failed: {e}")),
                Ok(()) => {}
            }
        }
        first.map_or(Ok(out), Err)
    }

    /// [`Relay::locked`] for a caller that has nobody to tell of a failure.
    pub fn under_lock(&self, body: impl FnOnce(&mut State)) {
        if let Err(e) = self.locked(body) {
            log(&format!("queued work failed: {e}"));
        }
    }

    // ---- the conversation ----

    /// Remember a finished exchange; its id. `seen` when the desk session took part in it.
    pub fn remember(
        &self,
        st: &mut State,
        said: &str,
        reply: &str,
        (seen, work, origin): (bool, bool, Option<Origin>),
    ) -> u64 {
        st.pasts += 1;
        let past = Past {
            id: st.pasts,
            exchange: Exchange {
                at: self.shared.now(),
                said: said.to_string(),
                reply: reply.to_string(),
            },
            work,
            his: origin.is_some_and(is_wake),
        };
        st.history.push(past.clone());
        if st.history.len() > HISTORY_MOST {
            let over = st.history.len() - HISTORY_KEEP;
            st.history.drain(..over);
        }
        if past.his {
            let shown = st.history.iter().filter(|p| p.his && !p.work);
            let shown = shown.map(|p| p.exchange.clone()).collect();
            self.shared.dialog.publish(shown);
        }
        if !seen {
            st.miss(past);
        }
        st.pasts
    }

    /// A request handled here goes into the history later runs get.
    pub fn record_local(&self, said: &str, reply: &str, origin: Origin) {
        self.under_lock(|st| {
            self.remember(st, said, reply, (false, false, Some(origin)));
        });
    }

    /// Post his words with the recording, once.
    pub fn post_you(&self, req: &Req, room: Room) {
        if !req.posted {
            self.voice.post_with(&req.you_line(), req.recording(), room);
        }
    }

    // ---- the memory search ----

    /// `req` with its memory search started, when searches are on.
    pub fn with_memory(&self, st: &State, mut req: Req) -> Req {
        let agent = &self.shared.config.agent;
        let off = agent.memory_url.is_empty() || self.shared.mono() < st.memory_off_until;
        if !off && !req.text.is_empty() {
            let clock = &*self.shared.fx.clock;
            let down = self.memory_down();
            req.memory = Some(Search::start(agent.clone(), req.text.clone(), clock, down));
        }
        req
    }

    /// Tells of a failed search once and stops searching for a while.
    fn memory_down(&self) -> crate::memory::OnDown {
        let relay = self.arc();
        Arc::new(move |why: &str| {
            let now = relay.shared.mono();
            relay.under_lock(|st| {
                if now >= st.memory_off_until {
                    st.memory_off_until = now + MEMORY_BACKOFF_S;
                    log(&format!("memory: {why}, no search for 300 s"));
                }
            });
        })
    }

    // ---- starting a run ----

    /// Hand a request to Hermes: a local handler declined it, or the fast tier decided. A session
    /// without her name may be the TV and is dropped.
    pub fn hand_to_hermes(&self, req: Req, text: Option<String>, model: Option<String>) {
        let text = text.or_else(|| req.ask.clone());
        if req.cancelled() {
            return log("hand-off to Hermes dropped: the request was stopped");
        }
        if !is_wake(req.origin) {
            return self.drop_session(&req, "declined");
        }
        if let Some(search) = &req.memory {
            search.wait(&*self.shared.fx.clock, &self.memory_down());
        }
        let lane = Lane {
            decided: true,
            text,
            model,
            ..Lane::default()
        };
        let mine = req.clone();
        if let Err(e) = self.locked(|st| self.start_run(st, mine, lane)) {
            self.say_failure(&e);
            req.release();
        }
    }

    /// Start a run for `req`. A fresh request is offered to the fast tier first; one for which
    /// there is no slot waits.
    pub fn start_run(&self, st: &mut State, req: Req, lane: Lane) {
        if req.cancelled() {
            return log("run not started: the request was stopped");
        }
        if let Some(flight) = st.flight(&req) {
            flight.work = true;
        }
        let fresh = !lane.test && lane.session.is_none();
        if fresh && !is_wake(req.origin) {
            return self.drop_session(&req, "no wake phrase, no run");
        }
        if fresh && !lane.decided && self.fast_takes(st, &req) {
            return;
        }
        if fresh && st.slots_used() >= MAX_PARALLEL {
            log(&format!(
                "queued ({} runs busy, origin {})",
                st.runs.len(),
                req.origin.as_str()
            ));
            st.waiting.push_back(Req {
                ask: lane.text,
                model: lane.model,
                ..req
            });
            return;
        }
        let search = req.memory.as_ref().filter(|_| fresh);
        if search.is_some_and(|m| m.pending(&*self.shared.fx.clock)) {
            return self.aside("memory", move |relay| {
                relay.hand_to_hermes(req, lane.text, lane.model);
            });
        }
        self.launch(st, req, lane);
    }

    /// What Hermes is asked: the repair or his words, behind a note when it came without her
    /// name or as a weak wake nobody judged.
    fn asked_of(&self, req: &Req, lane: &Lane) -> String {
        let least = self.shared.config.talk.busy_wake_min;
        let fresh = lane.session.is_none() && !lane.test;
        if lane.text.is_none() && fresh && req.weak_busy(least) {
            return format!("[{}]\n\n{}", prompt::weak_hermes_note(), req.text);
        }
        let text = lane.text.as_ref().unwrap_or(&req.text);
        if !req.answers.is_empty() {
            let question = crate::room::flat(&req.answers);
            return format!("[{}]\n\n{text}", prompt::answer_hermes_note(&question));
        }
        if req.origin == Origin::Follow {
            return format!("[{}]\n\n{text}", prompt::follow_hermes_note());
        }
        text.clone()
    }

    /// Take a slot for the run and queue its POST.
    fn launch(&self, st: &mut State, req: Req, lane: Lane) {
        let fresh = lane.session.is_none() && !lane.test;
        if fresh {
            self.focus.note("hermes", None);
        }
        let ask = self.asked_of(&req, &lane);
        let memory = req.memory.as_ref().filter(|_| fresh);
        let memory = memory.map(|m| m.block()).unwrap_or_default();
        let draft = self.draft(st, &ask, &lane, memory);
        let mut key = None;
        if !lane.test {
            let session = draft.session().to_string();
            let run = self.register(st, String::new(), session, req.clone(), fresh);
            run.id = format!("starting-{}", run.seq);
            run.starting = true;
            run.model.clone_from(&lane.model);
            run.ask.clone_from(&lane.text);
            key = Some(run.id.clone());
        }
        let launch = Launch {
            key,
            req,
            session: lane.session,
            test: lane.test,
            draft,
            queued: lane.queued,
        };
        st.later(move |relay| relay.send(launch));
    }

    /// Record a run of `req`; `you` when his words are still to be posted with its reply.
    fn register<'a>(
        &self,
        st: &'a mut State,
        id: String,
        session: String,
        req: Req,
        you: bool,
    ) -> &'a mut Run {
        if let Some(flight) = st.flight(&req) {
            flight.sessions.insert(session.clone());
        }
        st.seq += 1;
        st.runs.push(Run {
            id,
            session,
            seq: st.seq,
            started: self.shared.now(),
            spoke: None,
            req,
            you,
            model: None,
            ask: None,
            starting: false,
        });
        let last = st.runs.len() - 1;
        &mut st.runs[last]
    }

    /// A stamp for a session id, never the same twice.
    fn stamp(&self, st: &mut State) -> u64 {
        st.stamp = ((self.shared.now() * 1000.0) as u64).max(st.stamp + 1);
        st.stamp
    }

    /// [`Relay::stamp`] for a caller without the lock.
    pub fn next_stamp(&self) -> u64 {
        self.stamp(&mut lock(&self.state))
    }

    /// The conversation of the last minutes, for the fast tier without what was work.
    pub fn recent(&self, fast: bool) -> Vec<Exchange> {
        lock(&self.state).recent(self.shared.now(), fast)
    }

    /// The part of a run's body that needs the state.
    fn draft(&self, st: &mut State, text: &str, lane: &Lane, memory: String) -> Draft {
        let agent = &self.shared.config.agent;
        let now = self.shared.now();
        let mut head = Vec::new();
        let mut instructions = self.instructions();
        let mut note = |line: String| {
            if agent.warm {
                head.push(format!("[{line}]"));
            } else {
                instructions.push_str(&format!(" {line}"));
            }
        };
        note(prompt::now_note(&strftime("%A %d %B %Y, %H:%M %Z", now)));
        let others: Vec<&str> = st.runs.iter().map(|r| r.req.text.as_str()).collect();
        if !others.is_empty() {
            note(format!(
                "Other requests from him are being handled in parallel right now, do not do \
                 them here: {}",
                others.join(" | ")
            ));
        }
        let mut body = Map::new();
        body.insert("instructions".into(), json!(instructions));
        if let Some(model) = &lane.model {
            body.insert("model".into(), json!(model));
            let provider = &self.shared.config.fast.lookup_provider;
            if !provider.is_empty() {
                body.insert("provider".into(), json!(provider));
            }
        }
        if !agent.reasoning.is_empty() {
            let effort = json!({"reasoning": {"effort": agent.reasoning}});
            body.insert("model_options".into(), effort);
        }
        let stamp = self.stamp(st);
        let fresh = !lane.test && lane.session.is_none();
        let (session, how) = match &lane.session {
            _ if lane.test => (format!("iris-voice-test-{stamp}"), ""),
            Some(session) => (session.clone(), ""),
            None => self.pick_session(st, stamp, lane.model.is_some()),
        };
        body.insert("session_id".into(), json!(session));
        if fresh {
            let past = match how {
                "new" => st.seed_note(now),
                "reused" => st.missed_note(now),
                _ => {
                    // a session of its own remembers nothing
                    let recent = st.recent(now, false);
                    body.insert("conversation_history".into(), messages(&recent));
                    String::new()
                }
            };
            head.extend(Some(past).filter(|p| !p.is_empty()));
        }
        Draft {
            body,
            text: text.to_string(),
            head,
            memory: if fresh { memory } else { String::new() },
            fresh,
            how,
        }
    }

    /// The instructions, with the desk speaker's Spotify device. The id is read each time: it may
    /// appear after the start. It is never logged.
    fn instructions(&self) -> String {
        let agent = &self.shared.config.agent;
        self.instructions_with(agent.warm || !agent.memory_url.is_empty())
    }

    /// The same, with or without what is said of the notes in brackets.
    pub fn instructions_with(&self, notes: bool) -> String {
        match self.device_id() {
            Some(id) => prompt::instructions(&format!("with id {id}"), &id, notes),
            None => prompt::instructions(
                "named Iris",
                "<id of the device named Iris, from spotify_devices>",
                notes,
            ),
        }
    }

    /// The desk speaker's Spotify Connect id, `None` when its file holds no plain token.
    pub fn device_id(&self) -> Option<String> {
        let text = std::fs::read_to_string(&self.shared.config.sound.device_id).ok()?;
        let id = trim(&text);
        crate::text::covers(crate::rx!(r"[A-Za-z0-9_.-]{1,128}"), id).then(|| id.to_string())
    }

    /// The session of a new request and how it came to it: the warm desk session when it is free,
    /// else one of its own (`""` not warm, `lookup`, `busy`, `asked`).
    fn pick_session(&self, st: &mut State, stamp: u64, lookup: bool) -> (String, &'static str) {
        let own = format!("iris-voice-{stamp}");
        let agent = &self.shared.config.agent;
        if !agent.warm {
            return (own, "");
        }
        if lookup {
            return (own, "lookup"); // the warm cache is per model
        }
        let now = self.shared.now();
        let stale = st.desk.as_ref().and_then(|d| {
            if now - d.at > RECENT_S {
                Some("idle")
            } else if d.turns >= agent.warm_turns {
                Some("turns")
            } else {
                (d.chars >= agent.warm_chars).then_some("size")
            }
        });
        if let Some(why) = stale {
            st.roll_desk(why);
        }
        let desk = st.desk.get_or_insert_with(|| DeskSession {
            id: format!("iris-voice-desk-{stamp}"),
            at: now,
            ready: false,
            turns: 0,
            chars: 0,
        });
        let (id, how) = (desk.id.clone(), if desk.ready { "reused" } else { "new" });
        let taken = st.runs.iter().any(|r| r.session == id) || st.held.iter().any(|h| h.sid == id);
        if taken {
            return (own, "busy");
        }
        if st.is_asked_in(&id) {
            return (own, "asked");
        }
        (id, how)
    }

    /// The background jobs' note and the ended ones it names. Reads files and may start a
    /// process: never under the lock.
    pub fn background(&self) -> (String, Vec<Job>) {
        let carried: HashSet<PathBuf> = {
            let state = lock(&self.state);
            let named = state.held.iter().flat_map(|h| h.ended());
            named.map(|(path, _)| path).collect()
        };
        let died = |sentence: &str| {
            log("background job died");
            self.voice
                .post_spoken(&format!("Iris: {sentence}"), sentence, Room::Notes);
            self.voice.tell(sentence);
        };
        self.jobs().report(self.shared.now(), &died, &carried)
    }

    pub fn jobs(&self) -> Jobs<'_> {
        let stores = &self.shared.config.stores;
        Jobs {
            dir: &stores.background,
            script: &stores.bg_task,
            commands: &*self.shared.fx.commands,
        }
    }

    /// The whole body of `draft`: the background note, the player's line and `lead` before his
    /// words. Reads files and players: never under the lock.
    fn complete(&self, draft: Draft, lead: &str) -> (Value, Vec<Job>) {
        let (note, ended) = if draft.fresh {
            self.background()
        } else {
            Default::default()
        };
        let mut body = draft.body;
        let mut notes = draft.head;
        if self.shared.config.agent.warm {
            notes.push(note);
        } else if !note.is_empty() {
            if let Some(Value::String(text)) = body.get_mut("instructions") {
                text.push_str(&format!(" {note}"));
            }
        }
        if draft.fresh {
            let music = self.music_line();
            notes.extend((!music.is_empty()).then(|| format!("[{music}]")));
        }
        notes.push(draft.memory);
        notes.push(format!("{lead}{}", draft.text));
        notes.retain(|n| !n.is_empty());
        body.insert("input".into(), json!(notes.join("\n\n")));
        (Value::Object(body), ended)
    }

    /// Send a queued start: finish the body, POST it, follow the run. A POST that fails frees
    /// the slot and is returned, unless the request had waited: that is only logged.
    fn send(&self, launch: Launch) -> Outcome<()> {
        let Launch {
            key,
            req,
            session,
            test,
            draft,
            queued,
        } = launch;
        if req.cancelled() {
            self.under_lock(|st| self.free(st, key.as_deref()));
            log("run not started: the request was stopped");
            return Ok(());
        }
        let own = session.is_some();
        let lead = if own || test {
            String::new()
        } else {
            crate::room::note(&self.shared.config.stores, &req, self.shared.now())
        };
        let how = draft.how;
        let (body, ended) = self.complete(draft, &lead);
        let sent = body["input"].as_str().map_or(0, |t| t.chars().count());
        let run = match self.post_run(body) {
            Ok(run) => run,
            Err(e) => return self.start_failed(&req, key.as_deref(), own, queued, e),
        };
        mark_mentioned(ended); // the run exists, so Hermes has the note
        let how = if own { "" } else { how };
        let watched =
            self.locked(|st| self.started(st, key.as_deref(), &req, &run, (how, test, sent, own)))?;
        match watched {
            Some(watched) => {
                let watcher = Watcher::new(self.arc(), watched, None);
                let known = Arc::clone(&watcher);
                self.under_lock(|st| {
                    if let Some(flight) = st.flight(&req) {
                        flight.watchers.push(known);
                    }
                });
                if req.cancelled() {
                    watcher.cancel(); // stopped before anyone knew of it
                }
                watcher.start();
            }
            None => self.aside("stop", move |relay| relay.stop_runs(&[run.id])),
        }
        Ok(())
    }

    /// Free a slot and let a waiting request have it.
    fn free(&self, st: &mut State, id: Option<&str>) {
        if let Some(id) = id {
            st.take_run(id);
        }
        self.drain(st);
    }

    fn start_failed(
        &self,
        req: &Req,
        key: Option<&str>,
        own: bool,
        queued: bool,
        e: Fault,
    ) -> Outcome<()> {
        self.under_lock(|st| self.free(st, key));
        if own || queued {
            req.release();
        }
        if queued {
            log(&format!("queued request not started: {e}"));
            return Ok(());
        }
        Err(e)
    }

    /// The gateway started `run`: its reservation takes the run's id. `None` when he stopped the
    /// request while the POST was out, so the run has to be stopped too.
    fn started(
        &self,
        st: &mut State,
        key: Option<&str>,
        req: &Req,
        run: &Posted,
        (how, test, sent, own): (&str, bool, usize, bool),
    ) -> Option<Watched> {
        if req.cancelled() {
            self.free(st, key);
            log("run not started: the request was stopped");
            return None;
        }
        let now = self.shared.now();
        if !own && !test {
            st.desk_started(&run.session, sent, None, now);
        }
        let mut seq = 0;
        if let Some(entry) = key.and_then(|k| st.runs.iter_mut().find(|r| r.id == k)) {
            entry.id.clone_from(&run.id);
            entry.session.clone_from(&run.session);
            entry.model.clone_from(&run.model);
            entry.started = now;
            entry.starting = false;
            seq = entry.seq;
        }
        let on = run
            .model
            .as_ref()
            .map(|m| format!(" on {m}"))
            .unwrap_or_default();
        let how = if how.is_empty() {
            String::new()
        } else {
            format!(" (session {how})")
        };
        log(&format!(
            "run {} ({} in parallel){on}{how}",
            run.id,
            st.runs.len()
        ));
        let stream = (!test).then(|| self.stream_of(st, &run.id)).flatten();
        Some(Watched {
            run: run.id.clone(),
            session: run.session.clone(),
            seq,
            req: Some(req.clone()),
            stream,
        })
    }

    /// The stream that speaks the run `id`.
    fn stream_of(&self, st: &mut State, id: &str) -> Option<Arc<ReplyStream>> {
        let run = st.run(id)?;
        let req = run.req.clone();
        let facts = RunFacts {
            seq: run.seq,
            t0: if req.at > 0.0 { req.at } else { run.started },
            tags: req.latency_tags(None),
            pend: req.pend.clone(),
            text: req.text.clone(),
            repair: req.repair.clone(),
            session: run.session.clone(),
        };
        let (relay, touched) = (Weak::clone(&self.me), id.to_string());
        let touch = Box::new(move || {
            if let Some(relay) = relay.upgrade() {
                relay.touch(&touched);
            }
        });
        let stream = ReplyStream::new(&self.voice, &self.shared, touch, facts);
        if let Some(flight) = st.flight(&req) {
            flight.streams.push(Arc::clone(&stream));
        }
        Some(stream)
    }

    /// A run handed a sentence to the speaker: a later reply waits for it a while longer.
    fn touch(&self, id: &str) {
        let now = self.shared.now();
        let mut state = lock(&self.state);
        if let Some(run) = state.runs.iter_mut().find(|r| r.id == id) {
            run.spoke = Some(now);
        }
    }

    /// The runs in progress for the speaker: order number, and when it started or last spoke.
    pub fn active_runs(&self) -> Vec<(u64, f64)> {
        let state = lock(&self.state);
        let runs = state.runs.iter();
        runs.map(|r| (r.seq, r.spoke.unwrap_or(r.started)))
            .collect()
    }

    /// POST a run. One with a model of its own that cannot start is started once more without it,
    /// in a session of its own again.
    pub fn post_run(&self, mut body: Value) -> Outcome<Posted> {
        let of = |body: &Value, key: &str| body[key].as_str().map(str::to_string);
        let first = self.gateway.start(&body);
        let model = of(&body, "model");
        let session = of(&body, "session_id").unwrap_or_default();
        let (id, model, session) = match (first, model) {
            (Ok(id), model) => (id, model, session),
            (Err(e), None) => return Err(e),
            (Err(e), Some(model)) => {
                log(&format!(
                    "lookup: start on {model} failed ({}), default model",
                    e.kind
                ));
                let mut session = session;
                if let Some(plain) = body.as_object_mut() {
                    plain.remove("model");
                    plain.remove("provider");
                    if plain.contains_key("conversation_history") {
                        // a timeout may have come after Hermes made the first run
                        let stamp = self.stamp(&mut lock(&self.state));
                        session = format!("iris-voice-{stamp}");
                        plain.insert("session_id".into(), json!(session));
                    }
                }
                (self.gateway.start(&body)?, None, session)
            }
        };
        Ok(Posted { id, model, session })
    }

    /// Start waiting requests while there is a slot. Each was offered to the fast tier already.
    pub fn drain(&self, st: &mut State) {
        while st.slots_used() < MAX_PARALLEL {
            let Some(mut req) = st.waiting.pop_front() else {
                return;
            };
            let lane = Lane {
                decided: true,
                text: req.ask.take(),
                model: req.model.take(),
                queued: true,
                ..Lane::default()
            };
            self.start_run(st, req, lane);
        }
    }

    // ---- the run held beside the fast tier ----

    /// `req` with a run held for it: only for an explicit wake, since a held run may start a tool
    /// before it is stopped.
    pub fn hold_run(&self, st: &mut State, mut req: Req) -> Req {
        let config = &self.shared.config;
        let wanted = config.agent.parallel
            && req.held.is_none()
            && req.origin == Origin::Wake
            && !req.weak_busy(config.talk.busy_wake_min)
            && config.agent.memory_url.is_empty()
            && st.slots_used() < MAX_PARALLEL;
        if !wanted {
            return req;
        }
        let draft = self.draft(st, &req.text, &Lane::default(), String::new());
        let sid = draft.session().to_string();
        let told = if st.is_desk(&sid) {
            st.unseen.iter().map(|p| p.exchange.clone()).collect()
        } else {
            Vec::new()
        };
        let held = HeldRun::new(req.pend.clone(), self.shared.now(), sid, told);
        st.held.push(Arc::clone(&held));
        req.held = Some(Arc::clone(&held));
        self.aside("held", move |relay| {
            let body = crate::clock::guarded("held run", || relay.complete(draft, ""));
            match body {
                Some((body, ended)) => held.launch(relay, body, ended),
                None => held.unsent(),
            }
        });
        req
    }

    /// Settle a held run and free its slot; false when it was settled already.
    pub fn settle_held(&self, st: &mut State, held: &Arc<HeldRun>, fate: Fate) -> bool {
        let first = held.settle(fate);
        if first {
            st.held.retain(|h| !Arc::ptr_eq(h, held));
        }
        first
    }

    /// The request does not need its held run: stop it, unheard. True when there was one.
    pub fn stop_held(&self, req: &Req) -> bool {
        let Some(held) = &req.held else {
            return false;
        };
        let mut mine = false;
        self.under_lock(|st| {
            mine = self.settle_held(st, held, Fate::Stopped);
            if mine {
                st.dirty_desk(held);
                self.drain(st);
            }
        });
        if !mine || held.failed() {
            return false;
        }
        log("held run stopped");
        let held = Arc::clone(held);
        self.aside("stop", move |relay| held.stop(relay));
        true
    }

    /// The request is Hermes's after all: its held run becomes its run, and what it buffered is
    /// replayed from the start. False when it never started.
    pub fn adopt_held(&self, req: &Req) -> bool {
        let Some(held) = &req.held else {
            return false;
        };
        let running = held.running(); // waits for the start: not under the lock
        let mut watcher = None;
        self.under_lock(|st| match &running {
            Some((id, session, sent)) if self.settle_held(st, held, Fate::Adopted) => {
                let run = self.register(st, id.clone(), session.clone(), req.clone(), true);
                let seq = run.seq;
                let now = self.shared.now();
                st.desk_started(session, *sent, Some(&held.taken), now);
                log(&format!(
                    "run {id} ({} in parallel) (adopted)",
                    st.runs.len()
                ));
                let watched = Watched {
                    run: id.clone(),
                    session: session.clone(),
                    seq,
                    req: Some(req.clone()),
                    stream: self.stream_of(st, id),
                };
                let made = Watcher::new(self.arc(), watched, Some(held));
                if let Some(flight) = st.flight(req) {
                    flight.watchers.push(Arc::clone(&made));
                }
                watcher = Some(made);
            }
            _ => {
                if self.settle_held(st, held, Fate::Stopped) {
                    st.dirty_desk(held);
                    self.drain(st);
                    let held = Arc::clone(held);
                    self.aside("stop", move |relay| held.stop(relay));
                }
            }
        });
        let Some(watcher) = watcher else {
            return false;
        };
        mark_mentioned(held.ended());
        watcher.start();
        true
    }

    // ---- the fast tier's own replies ----

    /// The fast tier answers `req` itself: a run entry and the stream that speaks it.
    pub fn register_fast(&self, req: &Req) -> Option<(String, Arc<ReplyStream>)> {
        let mut made = None;
        self.under_lock(|st| {
            let id = format!("fast-{}", self.stamp(st));
            let session = format!("iris-voice-{id}");
            self.register(st, id.clone(), session, req.clone(), true);
            made = self.stream_of(st, &id).map(|stream| (id, stream));
        });
        made
    }

    /// Drop what a stopped request still has in the list of runs.
    pub fn forget_runs(&self, req: &Req) {
        self.under_lock(|st| {
            st.runs
                .retain(|r| r.starting || r.req.pend.is_none() || r.req.pend != req.pend);
            self.drain(st);
        });
    }

    // ---- when a run ends ----

    /// A test run ended: only logged.
    pub fn finish_test_run(&self, id: &str, session: &str, test: &str, reply: &str) {
        self.shared.markers.clear(session);
        self.shared.terms.found(&[reply]); // a terms file that is unusable shows here too
        self.under_lock(|st| self.free(st, Some(id)));
        let tag = if test.is_empty() {
            String::new()
        } else {
            format!("[{test}] ")
        };
        log(&format!(
            "test reply: {tag}{}",
            crate::text::clip(reply, 200)
        ));
    }

    /// A run ended with `reply`: free its slot, post his words and the reply, and speak what was
    /// not said while it streamed in.
    pub fn finish_run(
        &self,
        id: &str,
        session: &str,
        reply: &str,
        seq: u64,
        stream: &Arc<ReplyStream>,
        spoke: bool,
    ) {
        if stream.pend.as_ref().is_some_and(|t| t.cancelled()) {
            self.shared.markers.clear(session);
            self.under_lock(|st| self.free(st, Some(id)));
            return log("run ended after stop: nothing said, posted or remembered");
        }
        let work = stream.is_work(Some(reply), "");
        let shown = if work {
            without_headers(reply)
        } else {
            reply.to_string()
        };
        let ignored = is_ignore(reply);
        let late = stream.late();
        let (mut run, mut question) = (None, None);
        self.under_lock(|st| {
            run = st.take_run(id);
            if !st.runs.iter().any(|r| r.session == session) {
                self.shared.markers.clear(session);
            }
            if ignored {
                if st.is_desk(session) {
                    st.roll_desk("ignored"); // it left the TV's words in the transcript
                }
            } else {
                question = self.record_reply(st, run.as_ref(), &shown, work, !late);
            }
            self.drain(st);
        });
        let you = run.as_ref().filter(|r| r.you).map(|r| &r.req);
        if run.as_ref().is_some_and(|r| r.req.origin == Origin::Follow) {
            stream.mark_follow();
        }
        let room = if work { Room::Work } else { Room::Notes };
        if ignored {
            return self.ignored(you, seq, stream, spoke, room);
        }
        if let Some(req) = you {
            self.shared.outcomes.note(req, "handled");
            self.post_you(req, room);
        }
        if self.voice.is_paused(&Owner::Reply(Arc::clone(stream))) {
            stream.defer(shown.clone(), room);
        } else if !stream.is_held_posted() {
            self.voice
                .post_spoken(&format!("Iris: {shown}"), &shown, room);
        }
        stream.finish(reply, question);
    }

    /// A real reply joins the history; the yes/no question it ends with is queued.
    fn record_reply(
        &self,
        st: &mut State,
        run: Option<&Run>,
        reply: &str,
        work: bool,
        ask: bool,
    ) -> Option<Arc<Question>> {
        let run = run?;
        let seen = st.is_desk(&run.session);
        let origin = Some(run.req.origin);
        self.remember(st, &run.req.text, reply, (seen, work, origin));
        if let Some(desk) = st.desk.as_mut().filter(|_| seen) {
            desk.at = self.shared.now();
            desk.chars += reply.chars().count() as u64;
        }
        if !ask || !trim(reply).to_lowercase().ends_with("yes or no?") {
            return None;
        }
        let question = Question::new(
            Asker::Confirm,
            &run.id,
            &run.session,
            reply.to_string(),
            self.shared.now(),
        );
        self.add_question(st, Arc::clone(&question));
        Some(question)
    }

    /// Hermes found the input was not meant for her. As a rule nothing is said or posted and the
    /// recording goes; when she has spoken for it already, or it was plainly said to her, she
    /// says she did not catch it.
    fn ignored(
        &self,
        req: Option<&Req>,
        seq: u64,
        stream: &Arc<ReplyStream>,
        spoke: bool,
        room: Room,
    ) {
        stream.barged();
        let release = || {
            if let Some(token) = &stream.pend {
                token.release();
            }
        };
        if let Some(req) = req {
            self.shared.outcomes.note(req, "ignored");
        }
        let why = req.map_or("", |r| self.not_caught_why(r, spoke));
        let Some(req) = req.filter(|_| !why.is_empty()) else {
            log("ignored as background audio");
            if let Some(req) = req {
                req.discard_audio();
            }
            return release();
        };
        self.post_you(req, room);
        let line = format!("Iris: {NOT_CAUGHT}");
        if stream.late() {
            self.voice.post(&line, room);
            log(&format!("ignored after {why}: too late to say so"));
            return release();
        }
        self.voice.post_spoken(&line, NOT_CAUGHT, room);
        log(&format!("ignored after {why}: said not caught"));
        let owner = Owner::plain(&self.shared, stream.pend.clone());
        self.voice
            .say(Item::new(NOT_CAUGHT, seq, None, Some(owner)));
    }

    /// Why an `[IGNORE]` to `req` is not silent, `""` when it is.
    fn not_caught_why(&self, req: &Req, spoke: bool) -> &'static str {
        let addressed = || {
            req.origin == Origin::Wake
                && req.name_at.is_some()
                && req.words() >= 2
                && self.shared.gate.his_voice(req)
        };
        let told = [
            (req.bare, "a bare wake"),
            (spoke, "a clip"),
            (!req.answers.is_empty(), "an answer"),
            (req.confirmed, "a confirmed guess"),
        ];
        let known = told.iter().find(|(is, _)| *is).map(|(_, why)| *why);
        // the scorer is asked last
        known.unwrap_or_else(|| {
            if addressed() {
                "an addressed request"
            } else {
                ""
            }
        })
    }

    /// A run on the lookup model failed before it said anything: start the request once more on
    /// the default model. False when that is not possible, and the failure is reported as usual.
    pub fn retry_lookup(&self, id: &str, stream: &ReplyStream) -> bool {
        if stream.handed() > 0 {
            return false;
        }
        let mut failed = None;
        let started = self.locked(|st| {
            let fits = |r: &Run| r.id == id && r.model.is_some() && r.you;
            let Some(at) = st.runs.iter().position(fits) else {
                return;
            };
            let run = st.runs.remove(at);
            let model = run.model.as_deref().unwrap_or_default();
            log(&format!("lookup: run on {model} failed, default model"));
            let lane = Lane {
                decided: true,
                // without the note it carried: that is added again
                text: run.ask.clone(),
                ..Lane::default()
            };
            self.start_run(st, run.req.clone(), lane);
            failed = Some(run);
        });
        let Some(run) = failed else {
            return false;
        };
        if let Err(e) = started {
            log(&format!(
                "lookup: default model run not started: {}",
                e.kind
            ));
            // the failed run is the request's again, and is reported like any other
            self.under_lock(|st| st.runs.push(run));
            return false;
        }
        stream.barged();
        true
    }

    // ---- small things of the serve loop ----

    /// Forget the requests that are over.
    pub fn sweep(&self) {
        self.shared.pending.sweep(self.shared.now());
        lock(&self.state).sweep_flights();
    }

    /// A request or a step of the serve loop failed: say so. Only a gateway or network failure
    /// says it was Hermes.
    pub fn say_failure(&self, e: &Fault) {
        log(&format!("error: {e}"));
        self.voice.apologise(if e.is_gateway() {
            "Sorry, something went wrong reaching Hermes."
        } else {
            "Sorry, something went wrong."
        });
    }

    /// Forget a session without a wake phrase that was no command: nothing is said, posted or
    /// kept.
    pub fn drop_session(&self, req: &Req, why: &str) {
        log(&format!(
            "{} session dropped ({why}, {} words)",
            req.origin.as_str(),
            req.words()
        ));
        req.discard();
        req.release();
    }
}

impl Draft {
    fn session(&self) -> &str {
        self.body["session_id"].as_str().unwrap_or("")
    }
}

/// The exchanges as chat messages.
pub fn messages(exchanges: &[Exchange]) -> Value {
    let pairs = exchanges.iter().flat_map(|e| {
        [
            json!({"role": "user", "content": e.said}),
            json!({"role": "assistant", "content": e.reply}),
        ]
    });
    Value::Array(pairs.collect())
}
