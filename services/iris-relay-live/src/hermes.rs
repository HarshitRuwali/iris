//! The agent gateway: its runs API, a run held beside the fast tier, and the thread that follows
//! a run to its end.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, PoisonError};
use std::time::Duration;

use iris_core::text::trim;
use serde_json::{json, Value};

use crate::background::Job;
use crate::clock::{lock, log, span, spawn, Cancel};
use crate::config::Agent;
use crate::fault::Outcome;
use crate::http::{request, Lines};
use crate::records::Exchange;
use crate::relay::Relay;
use crate::request::{Asker, Ended, Question, Req, Token};
use crate::rx;
use crate::stream::{BridgeMark, Owner, ReplyStream};
use crate::text::{has, is_ignore};
use crate::voice::{Item, Room};

/// Said when a run's end was never seen.
pub const LOST_REPLY: &str = "I lost track of that run. Check the voice notes room.";
const SLOW_NOTICE: &str = "Hermes is slow right now; I'll post the answer when it comes.";
/// Ends a spoken approval prompt. Never her name followed by yes: her own voice could be heard.
pub const APPROVE_HINT: &str = "To approve, say my name, then yes.";
/// A run without text by now is slow, one working this long gets the "on it" clip, and a tool
/// running this long the clip of its kind.
const SLOW_S: f64 = 40.0;
const WORKING_S: f64 = 3.5;
const PROGRESS_S: f64 = 1.0;
/// The fast tier's decision waits this long for a held run to start.
const HELD_START: Duration = Duration::from_secs(35);

/// The runs API.
pub struct Gateway {
    agent: Agent,
}

impl Gateway {
    pub fn new(agent: Agent) -> Gateway {
        Gateway { agent }
    }

    fn send(
        &self,
        method: &str,
        path: &str,
        body: Option<&Value>,
        wait: u64,
    ) -> Outcome<crate::http::Answer> {
        let key = format!("Bearer {}", self.agent.key.expose());
        let url = format!("{}{path}", self.agent.api);
        let wait = Duration::from_secs(wait);
        request(method, &url, &[("Authorization", &key)], body, wait)
    }

    /// Start a run; its id.
    pub fn start(&self, body: &Value) -> Outcome<String> {
        let answer = self.send("POST", "/v1/runs", Some(body), 30)?.json()?;
        let id = answer.get("run_id").and_then(Value::as_str);
        id.map(str::to_string)
            .ok_or_else(|| crate::fault::Fault::new("KeyError", "'run_id'"))
    }

    pub fn stop(&self, run: &str) -> Outcome<()> {
        let path = format!("/v1/runs/{run}/stop");
        self.send("POST", &path, None, 30)?.json().map(drop)
    }

    /// Give the gateway his answer to an approval.
    pub fn approve(&self, run: &str, yes: bool) -> Outcome<()> {
        let choice = json!({"choice": if yes { "once" } else { "deny" }});
        let path = format!("/v1/runs/{run}/approval");
        self.send("POST", &path, Some(&choice), 30)?
            .json()
            .map(drop)
    }

    pub fn status(&self, run: &str) -> Outcome<Value> {
        self.send("GET", &format!("/v1/runs/{run}"), None, 30)?
            .json()
    }

    fn events(&self, run: &str) -> Outcome<Lines> {
        let answer = self.send("GET", &format!("/v1/runs/{run}/events"), None, 3600)?;
        if !(200..300).contains(&answer.status) {
            return Err(crate::fault::Fault::http(answer.status));
        }
        Ok(answer.lines())
    }
}

/// The events of a run, in order: read by one thread, followed by another. For a held run it is
/// also the buffer.
#[derive(Default)]
pub struct Events {
    state: Mutex<Buffer>,
    more: Condvar,
}

#[derive(Default)]
struct Buffer {
    events: VecDeque<Value>,
    /// When the first text came (unix seconds).
    first_text: Option<f64>,
    closed: bool,
}

impl Events {
    fn put(&self, event: Value, now: f64) {
        let mut state = lock(&self.state);
        if state.closed {
            return;
        }
        if name_of(&event) == "message.delta" {
            state.first_text.get_or_insert(now);
        }
        state.events.push_back(event);
        self.more.notify_all();
    }

    /// The next event, or `None` after a second without one.
    fn next(&self) -> Option<Value> {
        self.next_within(Duration::from_secs(1))
    }

    /// The next event, or `None` when there is none within `wait`.
    pub fn next_within(&self, wait: Duration) -> Option<Value> {
        let state = lock(&self.state);
        let empty = |b: &mut Buffer| b.events.is_empty();
        let waited = self.more.wait_timeout_while(state, wait, empty);
        let mut state = waited.unwrap_or_else(PoisonError::into_inner).0;
        state.events.pop_front()
    }

    /// Forget what is here and take nothing more.
    fn discard(&self) {
        let mut state = lock(&self.state);
        state.closed = true;
        state.events.clear();
    }
}

pub fn name_of(event: &Value) -> &str {
    event.get("event").and_then(Value::as_str).unwrap_or("")
}

/// Whether nothing more comes after an event of this name.
pub fn ends_run(name: &str) -> bool {
    [
        "run.completed",
        "run.failed",
        "run.cancelled",
        "run.interrupted",
        "relay.stream_closed",
        "relay.stream_error",
    ]
    .contains(&name)
}

/// Whether a run in this state still has something to say: the stream can close a moment before.
pub fn is_unsettled(status: &str) -> bool {
    ["running", "queued", "stopping", "waiting_for_approval"].contains(&status)
}

/// The event in one line of the stream.
fn parse_sse(line: &str) -> Option<Value> {
    let data = trim(line).strip_prefix("data:")?;
    let event: Value = serde_json::from_str(trim(data)).ok()?;
    event.is_object().then_some(event)
}

/// Follow a run's stream into `events`; it always ends with `relay.stream_closed`.
fn read_events(relay: &Relay, run: &str, events: &Events) {
    let now = || relay.shared.now();
    let pumped = relay.gateway.events(run).and_then(|mut lines| {
        while let Some(line) = lines.next_line()? {
            if let Some(event) = parse_sse(&line) {
                events.put(event, now());
            }
        }
        Ok(())
    });
    if let Err(e) = pumped {
        let error = json!({"event": "relay.stream_error", "error": e.to_string()});
        events.put(error, now());
    }
    events.put(json!({"event": "relay.stream_closed"}), now());
}

/// Read a run's events in a thread.
pub fn follow_events(relay: &Relay, run: &str, events: &Arc<Events>) {
    let (relay, run, events) = (relay.arc(), run.to_string(), Arc::clone(events));
    spawn("events", move || read_events(&relay, &run, &events));
}

/// What became of a held run.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Fate {
    #[default]
    Held,
    Adopted,
    Stopped,
}

#[derive(Default)]
struct HeldState {
    /// Settled once, under the relay's lock.
    fate: Fate,
    /// The start was tried.
    ready: bool,
    run: Option<String>,
    session: String,
    stop_sent: bool,
    abandoned: bool,
    /// Characters of input it was given.
    sent: usize,
    /// It failed before anything was sent: Hermes never saw it.
    unsent: bool,
    ended: Vec<Job>,
}

/// A Hermes run started beside the fast tier, so its deciding time is not wasted when the request
/// is Hermes's anyway. Nothing of it reaches him until it is adopted.
pub struct HeldRun {
    pub events: Arc<Events>,
    pub pend: Option<Token>,
    pub started: f64,
    /// The session its body asks for.
    pub sid: String,
    /// The exchanges its note tells the desk session of.
    pub taken: Vec<Exchange>,
    state: Mutex<HeldState>,
    ready: Condvar,
}

impl HeldRun {
    pub fn new(
        pend: Option<Token>,
        started: f64,
        sid: String,
        taken: Vec<Exchange>,
    ) -> Arc<HeldRun> {
        Arc::new(HeldRun {
            events: Arc::default(),
            pend,
            started,
            sid,
            taken,
            state: Mutex::default(),
            ready: Condvar::new(),
        })
    }

    /// The start could not even be tried.
    pub fn unsent(&self) {
        let mut state = lock(&self.state);
        state.unsent = true;
        state.ready = true;
        self.ready.notify_all();
    }

    pub fn was_unsent(&self) -> bool {
        lock(&self.state).unsent
    }

    /// The ended background jobs its note names.
    pub fn ended(&self) -> Vec<Job> {
        lock(&self.state).ended.clone()
    }

    /// Post the run and buffer its events. A start that fails is logged, and the request goes the
    /// normal way.
    pub fn launch(&self, relay: &Relay, body: Value, ended: Vec<Job>) {
        {
            let mut state = lock(&self.state);
            state.ended = ended;
            state.sent = body["input"].as_str().map_or(0, |t| t.chars().count());
        }
        let posted = relay.post_run(body);
        let abandoned = {
            let mut state = lock(&self.state);
            match &posted {
                Ok(run) => {
                    state.run = Some(run.id.clone());
                    state.session.clone_from(&run.session);
                }
                Err(e) => log(&format!("held run not started: {}", e.kind)),
            }
            state.ready = true;
            self.ready.notify_all();
            state.abandoned
        };
        if let Ok(run) = posted {
            follow_events(relay, &run.id, &self.events);
            log(&format!("held run {} started", run.id));
        }
        if abandoned {
            self.stop(relay); // stopped while the start was in flight
        }
    }

    /// Settle it; false when it was settled already.
    pub fn settle(&self, fate: Fate) -> bool {
        let mut state = lock(&self.state);
        let first = state.fate == Fate::Held;
        if first {
            state.fate = fate;
        }
        first
    }

    /// Whether it is undecided and its start has not failed.
    pub fn is_live(&self) -> bool {
        let state = lock(&self.state);
        state.fate == Fate::Held && !(state.ready && state.run.is_none())
    }

    /// Whether its start was tried and no run exists.
    pub fn failed(&self) -> bool {
        let state = lock(&self.state);
        state.ready && state.run.is_none()
    }

    /// Its run id, session and input length, once it exists; waits for the start. Never with the
    /// relay's lock held.
    pub fn running(&self) -> Option<(String, String, usize)> {
        let state = lock(&self.state);
        let waited = self
            .ready
            .wait_timeout_while(state, HELD_START, |s| !s.ready);
        let state = waited.unwrap_or_else(PoisonError::into_inner).0;
        let run = state.run.clone()?;
        Some((run, state.session.clone(), state.sent))
    }

    /// Interrupt it and drop what it buffered. A start still in flight stops itself when it
    /// lands.
    pub fn stop(&self, relay: &Relay) {
        lock(&self.state).abandoned = true;
        self.events.discard();
        let Some((run, _, _)) = self.running() else {
            return;
        };
        if std::mem::replace(&mut lock(&self.state).stop_sent, true) {
            return;
        }
        if let Err(e) = relay.gateway.stop(&run) {
            log(&format!("held run {run} stop failed: {}", e.kind));
        }
    }
}

/// The kind of work a tool call is, `None` when it is not known yet.
fn progress_kind(tool: Option<&str>, preview: &str) -> Option<&'static str> {
    let tool = tool?;
    let name = trim(tool).to_lowercase();
    if ["tool_search", "tool_describe", "skill_view"].contains(&name.as_str()) {
        return None; // it only looks another tool up
    }
    let text = format!("{tool} {preview}");
    let kinds = [
        (
            rx!(r"(?i)web_search|web_extract|perplexity|browser|\bnews\b"),
            "web",
        ),
        (rx!(r"(?i)mail|gmail|imap|inbox"), "mail"),
        (rx!(r"(?i)calendar|\bevent\b"), "calendar"),
        (rx!(r"(?i)cron|remind|schedule"), "schedule"),
        (
            rx!(r"(?i)spotify|playback|player|volume|\bsong\b|music"),
            "music",
        ),
        (
            rx!(r"(?i)read_file|write_file|search_files|patch|\bfile\b"),
            "files",
        ),
        (rx!(r"(?i)memory|session_search"), "memory"),
        (
            rx!(r"(?i)homeassistant|home_assistant|\blight|thermostat"),
            "home",
        ),
        (rx!(r"(?i)terminal|\bbash\b|execute"), "terminal"),
    ];
    kinds.iter().find(|(p, _)| has(*p, &text)).map(|(_, k)| *k)
}

#[derive(Default)]
struct Watch {
    /// A clip was played, the slow notice was said.
    clipped: bool,
    said_slow: bool,
    bridge_timer: Option<Cancel>,
    bridge: Option<Arc<BridgeMark>>,
    /// The tool whose clip waits, and its timer.
    pending_clip: Option<(Option<String>, Cancel)>,
    approval_asked: bool,
}

/// Follows one run to its end and hands the reply to the relay.
pub struct Watcher {
    relay: Arc<Relay>,
    pub run: String,
    session: String,
    seq: u64,
    req: Option<Req>,
    /// `None` for a test run, which is never spoken.
    stream: Option<Arc<ReplyStream>>,
    events: Arc<Events>,
    /// An adopted run's events are read already.
    adopted: bool,
    started: f64,
    cancelled: AtomicBool,
    watch: Mutex<Watch>,
}

/// What a watcher follows.
pub struct Watched {
    pub run: String,
    pub session: String,
    pub seq: u64,
    pub req: Option<Req>,
    pub stream: Option<Arc<ReplyStream>>,
}

impl Watcher {
    /// The watcher of a run; `held` when it was held first, whose buffer it then replays.
    pub fn new(relay: Arc<Relay>, run: Watched, held: Option<&HeldRun>) -> Arc<Watcher> {
        if let (Some(held), Some(stream)) = (held, &run.stream) {
            if let Some(at) = lock(&held.events.state).first_text {
                stream.text_came_at(at);
            }
        }
        let now = relay.shared.now();
        Arc::new(Watcher {
            relay,
            run: run.run,
            session: run.session,
            seq: run.seq,
            req: run.req,
            stream: run.stream,
            events: held.map_or_else(Arc::default, |h| Arc::clone(&h.events)),
            adopted: held.is_some(),
            started: held.map_or(now, |h| h.started),
            cancelled: AtomicBool::new(false),
            watch: Mutex::default(),
        })
    }

    /// Follow the run in a thread of its own.
    pub fn start(self: Arc<Self>) {
        spawn("run", move || self.follow());
    }

    fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }

    /// He said stop: nothing more of this run is said. It is still followed to its end, which is
    /// cut short at Hermes.
    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
        let mut watch = lock(&self.watch);
        for timer in [
            watch.bridge_timer.take(),
            watch.pending_clip.take().map(|(_, t)| t),
        ]
        .into_iter()
        .flatten()
        {
            timer.cancel();
        }
        drop(watch);
        if let Some(stream) = &self.stream {
            stream.barged();
        }
    }

    fn follow(self: &Arc<Self>) {
        if !self.adopted {
            follow_events(&self.relay, &self.run, &self.events);
        }
        self.arm_bridge();
        let ended = self.wait_for_reply().unwrap_or_else(|e| {
            log(&format!("run {} watcher error: {e}", self.run));
            (LOST_REPLY.to_string(), false)
        });
        if let Some(timer) = lock(&self.watch).bridge_timer.take() {
            timer.cancel();
        }
        self.finish(&ended.0, ended.1);
    }

    /// The run is over with `reply`. One that failed on a lookup model is started again on the
    /// default one and says nothing.
    fn finish(&self, reply: &str, failed: bool) {
        let relay = &self.relay;
        let Some(stream) = &self.stream else {
            let test = self.req.as_ref().map(Req::test_id).unwrap_or_default();
            return relay.finish_test_run(&self.run, &self.session, &test, reply);
        };
        if failed && !self.is_cancelled() && relay.retry_lookup(&self.run, stream) {
            return;
        }
        if let Some(done) = self.req.as_ref().and_then(|r| r.on_done.clone()) {
            if !self.is_cancelled() {
                done(match (failed, is_ignore(reply)) {
                    (true, _) => Ended::Failed,
                    (false, true) => Ended::NoAnswer,
                    (false, false) => Ended::Ran,
                });
            }
        }
        let spoke = {
            let watch = lock(&self.watch);
            watch.clipped || watch.bridge.as_ref().is_some_and(|b| b.played())
        };
        relay.finish_run(&self.run, &self.session, reply, self.seq, stream, spoke);
    }

    // ---- the bridge line ----

    /// Say the fast tier's one line about the request when no reply text has come soon after the
    /// hand-off.
    fn arm_bridge(self: &Arc<Self>) {
        let talk = &self.relay.shared.config.talk;
        let allowed = self.req.as_ref().is_some_and(|r| {
            r.bridge.is_some()
                && r.origin == iris_intents::Origin::Wake
                && !r.weak_busy(talk.busy_wake_min)
                && !r.judged
        });
        if self.stream.is_none() || !talk.bridge || !allowed {
            return;
        }
        let mine = Arc::clone(self);
        let say = Box::new(move || mine.say_bridge());
        let alarms = &self.relay.shared.fx.alarms;
        lock(&self.watch).bridge_timer = Some(alarms.after(talk.bridge_after_s, say));
    }

    fn say_bridge(&self) {
        let (Some(stream), Some(req)) = (&self.stream, &self.req) else {
            return;
        };
        let voice = &self.relay.voice;
        if self.is_cancelled() || voice.is_paused(&Owner::Reply(Arc::clone(stream))) {
            return;
        }
        if stream.handed() > 0 || stream.is_cut() || stream.has_text() {
            return; // the reply is on its way
        }
        let waits = {
            let watch = lock(&self.watch);
            watch.approval_asked || watch.clipped
        };
        if waits || voice.call_until().is_some() || self.relay.shared.fx.sink.silent() {
            return;
        }
        let Some(bridge) = req.bridge.as_ref().filter(|b| b.take()) else {
            return;
        };
        log("bridge line said");
        let mark = BridgeMark::new(Arc::clone(stream));
        lock(&self.watch).bridge = Some(Arc::clone(&mark));
        let owner = Some(Owner::Bridge(mark));
        voice.say(Item::new(bridge.line.clone(), self.seq, None, owner));
    }

    // ---- the events ----

    /// The reply and whether the run failed.
    fn wait_for_reply(self: &Arc<Self>) -> Outcome<(String, bool)> {
        loop {
            let event = self.events.next();
            self.look_at_the_time();
            let Some(event) = event else {
                continue;
            };
            if self.handle(&event) {
                return self.final_reply(&event);
            }
        }
    }

    /// Whether she must keep quiet about the run: stopped, held, or a test.
    fn hushed(&self) -> bool {
        let paused =
            |s: &Arc<ReplyStream>| self.relay.voice.is_paused(&Owner::Reply(Arc::clone(s)));
        self.is_cancelled() || self.stream.as_ref().is_none_or(paused)
    }

    /// Whether anything was said for the run, or a clip played.
    fn has_spoken(&self, watch: &Watch) -> bool {
        let handed = self.stream.as_ref().is_some_and(|s| s.handed() > 0);
        watch.clipped || watch.bridge.is_some() || handed
    }

    fn look_at_the_time(&self) {
        let Some(stream) = self.stream.as_ref().filter(|_| !self.hushed()) else {
            return;
        };
        let age = self.relay.shared.now() - self.started;
        let mut watch = lock(&self.watch);
        let clips = self.relay.shared.config.talk.wait_clips;
        if clips && age > WORKING_S && !self.has_spoken(&watch) {
            watch.clipped = true;
            let voice = Arc::clone(&self.relay.voice);
            spawn("clip", move || voice.play_working());
        }
        if !watch.said_slow && age > SLOW_S && !stream.has_text() {
            watch.said_slow = true;
            log(&format!("run {}: no text after 40 s", self.run));
            self.relay.voice.tell(SLOW_NOTICE);
        }
    }

    /// React to one event; true when the run has ended.
    fn handle(self: &Arc<Self>, event: &Value) -> bool {
        let name = name_of(event);
        let quiet = ["message.delta", "reasoning.available", "reasoning.delta"];
        if !quiet.contains(&name) {
            log(&format!("event {name}"));
        }
        if ends_run(name) {
            return true;
        }
        let Some(stream) = self.stream.as_ref().filter(|_| !self.is_cancelled()) else {
            return false;
        };
        match name {
            "message.delta" => {
                let delta = event.get("delta").or_else(|| event.get("text"));
                stream.feed(delta.and_then(Value::as_str).unwrap_or(""));
            }
            "tool.started" => {
                stream.boundary();
                self.tool_started(event);
            }
            "tool.completed" => self.tool_done(event),
            "approval.request" => self.ask_approval(event, stream),
            _ => {}
        }
        false
    }

    fn tool_name(event: &Value) -> Option<String> {
        let named = |key: &str| event.get(key)?.as_str().filter(|t| !t.is_empty());
        named("tool")
            .or_else(|| named("tool_name"))
            .map(str::to_string)
    }

    /// A tool starts: the first of a known kind gets that kind's clip when it is still running a
    /// moment later and nothing has been said for the run.
    fn tool_started(self: &Arc<Self>, event: &Value) {
        if !self.relay.shared.config.talk.wait_clips || self.hushed() {
            return;
        }
        let tool = Watcher::tool_name(event);
        let preview = event.get("preview").and_then(Value::as_str).unwrap_or("");
        let Some(kind) = progress_kind(tool.as_deref(), preview) else {
            return;
        };
        let mut watch = lock(&self.watch);
        if self.has_spoken(&watch)
            || watch.pending_clip.is_some()
            || self.relay.voice.progress_clip(kind).is_none()
        {
            return;
        }
        let mine = Arc::clone(self);
        let play = Box::new(move || mine.play_progress(kind));
        let timer = self.relay.shared.fx.alarms.after(PROGRESS_S, play);
        watch.pending_clip = Some((tool, timer));
    }

    fn tool_done(&self, event: &Value) {
        let tool = Watcher::tool_name(event);
        let mut watch = lock(&self.watch);
        let same = |w: &(Option<String>, Cancel)| tool.is_none() || tool == w.0;
        if let Some((_, timer)) = watch.pending_clip.take_if(|w| same(w)) {
            timer.cancel();
        }
    }

    fn play_progress(&self, kind: &str) {
        {
            let mut watch = lock(&self.watch);
            watch.pending_clip = None;
            if self.hushed() || self.has_spoken(&watch) {
                return;
            }
            watch.clipped = true;
        }
        log(&format!("progress {kind}"));
        self.relay.voice.play_progress(kind);
    }

    /// Hermes wants an approval: posted like the reply would be, then put to him.
    fn ask_approval(&self, event: &Value, stream: &ReplyStream) {
        let of = |key: &str| event.get(key)?.as_str().filter(|t| !t.is_empty());
        let what = of("description").or_else(|| of("command"));
        let what = what.unwrap_or("a protected action");
        {
            let mut watch = lock(&self.watch);
            watch.approval_asked = true;
            watch.said_slow = true; // it waits for him, it is not slow
        }
        let prompt =
            format!("Hermes needs your approval to run: {what}. Yes or no? {APPROVE_HINT}");
        let now = self.relay.shared.now();
        let question = Question::new(
            Asker::Approval,
            &self.run,
            &self.session,
            prompt.clone(),
            now,
        );
        let room = if stream.is_work(None, what) {
            Room::Work
        } else {
            Room::Notes
        };
        let post = format!("Iris (approval needed): {what}. Yes or no?");
        self.relay.voice.post_spoken(&post, &prompt, room);
        self.relay.ask(question, self.seq);
    }

    /// The run's output, once its status has settled: the stream can close a moment before.
    fn final_reply(&self, last: &Value) -> Outcome<(String, bool)> {
        if name_of(last) == "relay.stream_error" {
            let why = last.get("error").and_then(Value::as_str).unwrap_or("");
            log(&format!("event stream error: {why}"));
        }
        for _ in 0..60 {
            let state = self.relay.gateway.status(&self.run)?;
            let status = state
                .get("status")
                .and_then(Value::as_str)
                .unwrap_or("None");
            if !is_unsettled(status) {
                let output = state.get("output").and_then(Value::as_str).unwrap_or("");
                let reply = match trim(output) {
                    "" => format!("The run ended as {status}."),
                    output => output.to_string(),
                };
                return Ok((reply, status == "failed"));
            }
            std::thread::sleep(span(1.0));
        }
        Ok((LOST_REPLY.to_string(), false))
    }
}
