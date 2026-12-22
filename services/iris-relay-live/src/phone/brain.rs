//! What answers a phone request: a yes or no to her question, the plain commands, the fast tier,
//! then Hermes. It is the desk's order, run in the thread of the request. A phone run takes none
//! of the desk's run slots, and an approval it asks for is refused.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use iris_core::text::trim;
use iris_intents::phrases::{filler_words, is_filler_only, Answer};
use iris_intents::Origin;
use serde_json::{json, Map, Value};

use crate::background::{mark_mentioned, Job};
use crate::chat;
use crate::clock::{lock, log, spawn, strftime};
use crate::fault::Outcome;
use crate::header::{after_stall, parse_header, Route, Stall};
use crate::hermes::{ends_run, follow_events, is_unsettled, name_of, Events, LOST_REPLY};
use crate::local::{failure_reply, Reply};
use crate::prompt;
use crate::questions::spoken_answer;
use crate::records::Exchange;
use crate::relay::{messages, Relay, NOT_CAUGHT};
use crate::repair::{is_repair_local, repaired_text};
use crate::rx;
use crate::stream::MAX_SENTENCES;
use crate::text::{covers, is_ignore, speech_text, split_sentences, squash, without_question_tail};
use crate::voice::Room;
use crate::work::{is_work_reply, without_headers, HEADER_FRILLS};

/// A run that outlived the wait is followed this long for the room.
const LATE: Duration = Duration::from_secs(1800);
/// How often the state of a run is looked at once its stream ended, a second apart.
const LOOKS: u32 = 60;
const STILL_WORKING: &str = "Still working on it; the answer will go to the voice notes room.";
const HERMES_DOWN: &str = "Sorry, something went wrong reaching Hermes.";
/// The answers to a yes and a no that came without a press while a question waits.
const NEEDS_PRESS: &str = "A yes needs a press: press to talk, then say it again.";
const NOT_DONE: &str = "Okay, I won't do it.";

/// An answer and who gave it.
struct Said {
    text: String,
    path: &'static str,
    /// It holds work content.
    work: bool,
    /// The Hermes session it came from, `""` for none.
    session: String,
}

impl Said {
    fn new(text: impl Into<String>, path: &'static str) -> Said {
        Said {
            text: text.into(),
            path,
            work: false,
            session: String::new(),
        }
    }
}

/// A request on its way to Hermes.
struct Handoff {
    ask: String,
    /// The model for a lookup.
    model: Option<String>,
    /// The session whose question it answers.
    session: Option<String>,
    /// The conversation it gets holds her "Yes or no?" questions.
    asked: bool,
}

/// What becomes of a yes or no while a question waits.
enum Consent {
    /// It answers the question of this session.
    Given(String),
    /// It is answered here and starts nothing.
    Refused(Said),
}

/// What a tier made of a request.
enum Verdict {
    Said(Said),
    Hermes(Handoff),
}

/// A run that is followed: its events until they end, then its state until it settles.
struct Followed {
    id: String,
    body: Map<String, Value>,
    events: Arc<Events>,
    ended: bool,
    failed: bool,
    /// What the approval was for that was refused.
    refused: Option<String>,
}

/// The brain.
pub struct Brain {
    relay: Arc<Relay>,
    /// The device a "Yes or no?" was put to: the session that asked, and when.
    asked: Mutex<HashMap<String, (String, f64)>>,
}

/// The desk's instructions for the phone: held to talk, so no `[IGNORE]`, no TV and no rule
/// against waking herself.
fn instructions(desk: &str) -> String {
    const HEAD: &str = "Voice request from the owner on his phone or watch, held to talk; the \
        reply is read aloud, so answer in one to three short plain sentences: no markdown, lists, \
        code, URLs or emoji. Every request is meant for you: act on it. ";
    const CUT: &str = "act only on the part meant for her.";
    const SELF_WAKE: &str = "Iris; Friday is another name he calls you, and a reply must never \
        start with the word Friday (your own voice could wake you). ";
    let rest = desk.split_once(CUT).map_or(desk, |(_, rest)| rest);
    let rest = rest.trim_start();
    HEAD.to_string() + &rest.replace(SELF_WAKE, "Iris; Friday is another name he calls you. ")
}

/// The part of a reply that is read out.
fn spoken(reply: &str) -> String {
    if covers(rx!(r"(?i)\s*done[.!]?\s*"), reply) {
        return "Done.".to_string();
    }
    let mut sentences = split_sentences(&speech_text(reply));
    sentences.truncate(MAX_SENTENCES);
    sentences.join(" ")
}

impl Brain {
    pub fn new(relay: Arc<Relay>) -> Brain {
        Brain {
            relay,
            asked: Mutex::new(HashMap::new()),
        }
    }

    /// The answer to what `device` said. Only a `press`, a person's own action, can answer a
    /// question of hers.
    pub fn ask(&self, device: &str, text: &str, press: bool) -> Value {
        let started = Instant::now();
        let text = trim(text);
        let said = if is_filler_only(&filler_words(text)) {
            Said::new(NOT_CAUGHT, "none")
        } else {
            let said = self.in_its_room(self.route(device, text, press), text);
            self.remember(device, text, &said);
            said
        };
        let count = |t: &str| t.chars().count();
        log(&format!(
            "phone: {device} {} in {} chars, out {} chars, {} ms",
            said.path,
            count(text),
            count(&said.text),
            started.elapsed().as_millis()
        ));
        json!({
            "transcript": text,
            "reply": said.text,
            "spoken": spoken(&said.text),
            "path": said.path,
            "asks_yes_no": lock(&self.asked).contains_key(device),
        })
    }

    /// Her voice saying `text`, as a WAV.
    pub fn say(&self, text: &str) -> Option<Vec<u8>> {
        static NUMBER: AtomicU64 = AtomicU64::new(0);
        let n = NUMBER.fetch_add(1, Ordering::SeqCst);
        let name = format!("iris-phone-{}-{n}", std::process::id());
        let dir = self.relay.shared.config.phone.runtime.join(name);
        let made = self.synthesize(text, &dir);
        let _ = std::fs::remove_dir_all(&dir);
        made.unwrap_or_else(|e| {
            log(&format!("phone: speech failed: {}", e.kind));
            None
        })
    }

    fn synthesize(&self, text: &str, dir: &std::path::Path) -> Outcome<Option<Vec<u8>>> {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(dir)?;
        let wav = dir.join("reply.wav");
        let speech = &self.relay.shared.fx.speech;
        Ok(match speech.synthesize(text, &wav)? {
            true => Some(std::fs::read(&wav)?),
            false => None,
        })
    }

    /// `said`, marked as work and without its header when the desk's rule says it holds any. A
    /// plain command's answer never does.
    fn in_its_room(&self, mut said: Said, text: &str) -> Said {
        if !matches!(said.path, "fast" | "hermes") {
            return said;
        }
        let shared = &self.relay.shared;
        let marked = !said.session.is_empty() && shared.markers.marked(&said.session);
        if marked {
            shared.markers.clear(&said.session);
        }
        said.work = is_work_reply(&said.text) || marked || shared.terms.found(&[text, &said.text]);
        if said.work {
            said.text = without_headers(&said.text);
        }
        said
    }

    fn remember(&self, device: &str, text: &str, said: &Said) {
        self.relay.under_lock(|st| {
            self.relay
                .remember(st, text, &said.text, (false, said.work, None));
        });
        let room = if said.work { Room::Work } else { Room::Notes };
        let voice = &self.relay.voice;
        voice.post(&format!("You (phone, {device}): {text}"), room);
        voice.post(&format!("Iris: {}", said.text), room);
    }

    fn route(&self, device: &str, text: &str, press: bool) -> Said {
        // A yes or no that is no answer here (too late, or another device's question), and any
        // words without a press, are not shown the questions she asked: no model can take them
        // for the consent then.
        let asked = press && spoken_answer(&self.relay, text).is_none();
        let handoff = |ask: &str, session| Handoff {
            ask: ask.to_string(),
            model: None,
            session,
            asked,
        };
        match self.consent(device, text, press) {
            Some(Consent::Given(session)) => {
                return self.hermes(device, handoff(text, Some(session)));
            }
            Some(Consent::Refused(said)) => return said,
            None => {}
        }
        let matcher = &self.relay.shared.matcher;
        if let Some(intent) = matcher.matches(text, Origin::Wake, false) {
            // a command its handler declined is Hermes's at once, as at the desk
            let said = self.command(&intent);
            return said.unwrap_or_else(|| self.hermes(device, handoff(text, None)));
        }
        let verdict = self.relay.fast_available().then(|| self.fast(text, asked));
        match verdict.flatten() {
            Some(Verdict::Said(said)) => said,
            Some(Verdict::Hermes(sent)) => self.hermes(device, sent),
            None => self.hermes(device, handoff(text, None)),
        }
    }

    /// What becomes of `text` when it is a yes or no to the question `device` was asked: only a
    /// press answers it. Without one it starts nothing: a yes is told so, and the question stays
    /// open for a press; a no cancels it. A plain command that reads like an answer ("cancel the
    /// timer") is one. Any other request clears the question.
    fn consent(&self, device: &str, text: &str, press: bool) -> Option<Consent> {
        let (session, at) = lock(&self.asked).remove(device)?;
        let answer = spoken_answer(&self.relay, text)?;
        let shared = &self.relay.shared;
        if shared.now() - at > shared.config.talk.yesno_lapse_s {
            return None;
        }
        if press {
            return Some(Consent::Given(session));
        }
        if shared.matcher.matches(text, Origin::Wake, false).is_some() {
            return None;
        }
        let refused = |text: &str| Some(Consent::Refused(Said::new(text, "local")));
        if answer == Answer::No {
            return refused(NOT_DONE);
        }
        lock(&self.asked).insert(device.to_string(), (session, at));
        refused(NEEDS_PRESS)
    }

    /// The conversation of the last minutes for a model, `fast` without what was work; without
    /// the exchanges that ended in a "Yes or no?" unless the request was `asked`.
    fn recent(&self, fast: bool, asked: bool) -> Vec<Exchange> {
        let mut recent = self.relay.recent(fast);
        recent.retain(|e| asked || !without_question_tail(&e.reply).1);
        recent
    }

    /// The answer of a plain command, `None` when its handler declined.
    fn command(&self, intent: &iris_intents::Intent) -> Option<Said> {
        let text = match self.relay.handle(intent) {
            Ok(Reply::Say(text) | Reply::Quiet(text)) => text,
            Ok(Reply::Silent) => "Done.".to_string(),
            Ok(Reply::Decline) => return None,
            Err(e) => {
                log(&format!("phone: local {} failed: {}", intent.name, e.kind));
                failure_reply(&e).to_string()
            }
        };
        Some(Said::new(text, "local"))
    }

    // ---- the fast tier ----

    /// What the fast tier makes of `text`, `None` for Hermes with his words. A failure switches
    /// the tier off for a while, as at the desk.
    fn fast(&self, text: &str, asked: bool) -> Option<Verdict> {
        match self.fast_text(text, asked) {
            Ok(raw) => self.decide(text, &raw, asked),
            Err(e) => {
                self.relay.trip_fast(&e);
                None
            }
        }
    }

    /// The model's whole reply.
    fn fast_text(&self, text: &str, asked: bool) -> Outcome<String> {
        let relay = &self.relay;
        let recent = self.recent(true, asked);
        let body = relay.plain_fast_body(text, &recent);
        let mut reply = chat::ask(&relay.shared.config.fast, &body, chat::FIRST)?;
        let mut whole = String::new();
        while let Some(more) = reply.next_text()? {
            whole.push_str(&more);
        }
        Ok(whole)
    }

    fn decide(&self, text: &str, raw: &str, asked: bool) -> Option<Verdict> {
        let head = raw.trim_start();
        let marked = head.trim_start_matches(|c| HEADER_FRILLS.contains(c));
        if !marked.starts_with("=>") {
            let elsewhere = head.is_empty() || head.to_uppercase().starts_with("ESCALATE");
            return (!elsewhere).then(|| self.answer(head)).flatten();
        }
        let (line, rest) = head.split_once('\n').unwrap_or((head, ""));
        let header = parse_header(line);
        log(&format!("phone: fast route {}", header.route.as_str()));
        match (header.route, header.request.as_str()) {
            (Route::Answer, "") => self.answer(rest),
            (Route::Answer, first) => self.answer(&format!("{first}\n{rest}")),
            // held to talk is always meant for her: a drop is not honoured
            (Route::Lookup | Route::Hermes, request) => {
                let lookup = header.route == Route::Lookup;
                Some(self.send_on(text, lookup, request, asked))
            }
            _ => None,
        }
    }

    /// The answer without header lines and a leading stall, `None` when nothing is left.
    fn answer(&self, body: &str) -> Option<Verdict> {
        let body = without_headers(body);
        let text = match after_stall(&body, true) {
            Stall::Wait | Stall::Only => return None,
            Stall::Rest(rest) => without_headers(&rest),
            Stall::None => body,
        };
        (!text.is_empty()).then(|| Verdict::Said(Said::new(text, "fast")))
    }

    fn send_on(&self, text: &str, lookup: bool, request: &str, asked: bool) -> Verdict {
        let shared = &self.relay.shared;
        let ask = repaired_text(&shared.matcher, text, request, Origin::Wake, None);
        if ask.is_some() && !lookup {
            if let Some(said) = self.repaired_command(&squash(request)) {
                return Verdict::Said(said);
            }
        }
        let model = &shared.config.fast.lookup_model;
        Verdict::Hermes(Handoff {
            ask: ask.unwrap_or_else(|| text.to_string()),
            model: (lookup && !model.is_empty()).then(|| model.clone()),
            session: None,
            asked,
        })
    }

    fn repaired_command(&self, repair: &str) -> Option<Said> {
        let matcher = &self.relay.shared.matcher;
        let intent = matcher.matches(repair, Origin::Wake, false)?;
        if !is_repair_local(intent.name) {
            return None;
        }
        let name = intent.name;
        log(&format!("phone: repair is a local command ({name})"));
        self.command(&intent)
    }

    // ---- Hermes ----

    fn new_session(&self) -> String {
        format!("iris-voice-phone-{}", self.relay.next_stamp())
    }

    /// The body of a run, and the ended background jobs its note names.
    fn body(&self, sent: Handoff) -> (Map<String, Value>, Vec<Job>) {
        let relay = &self.relay;
        let config = &relay.shared.config;
        let now = strftime("%A %d %B %Y, %H:%M %Z", relay.shared.now());
        let (background, ended) = relay.background();
        let mut told = instructions(&relay.instructions_with(false));
        for note in [prompt::now_note(&now), background] {
            if !note.is_empty() {
                told.push_str(&format!(" {note}"));
            }
        }
        let mut body = Map::new();
        body.insert("input".into(), json!(sent.ask));
        body.insert("instructions".into(), json!(told));
        if let Some(session) = sent.session {
            body.insert("session_id".into(), json!(session)); // it has the conversation
        } else {
            body.insert("session_id".into(), json!(self.new_session()));
            let recent = messages(&self.recent(false, sent.asked));
            body.insert("conversation_history".into(), recent);
        }
        if let Some(model) = sent.model {
            body.insert("model".into(), json!(model));
            if !config.fast.lookup_provider.is_empty() {
                body.insert("provider".into(), json!(config.fast.lookup_provider));
            }
        }
        if !config.agent.reasoning.is_empty() {
            let effort = json!({"reasoning": {"effort": config.agent.reasoning}});
            body.insert("model_options".into(), effort);
        }
        (body, ended)
    }

    /// `body` on the default model; a new request in a session of its own again, since the first
    /// start may have reached Hermes.
    fn on_default_model(&self, body: &Map<String, Value>) -> Map<String, Value> {
        let mut plain = body.clone();
        plain.retain(|key, _| key != "model" && key != "provider");
        if plain.contains_key("conversation_history") {
            plain.insert("session_id".into(), json!(self.new_session()));
        }
        plain
    }

    /// Start a run and follow its events. A lookup that cannot start gets the default model.
    fn start_run(&self, body: Map<String, Value>) -> Outcome<Followed> {
        let gateway = &self.relay.gateway;
        let post = |body: &Map<String, Value>| gateway.start(&Value::Object(body.clone()));
        let (id, body) = match (post(&body), body.get("model").and_then(Value::as_str)) {
            (Err(e), Some(model)) => {
                log(&format!(
                    "phone: lookup start on {model} failed ({}), default model",
                    e.kind
                ));
                let plain = self.on_default_model(&body);
                (post(&plain)?, plain)
            }
            (started, _) => (started?, body),
        };
        let events = Arc::new(Events::default());
        follow_events(&self.relay, &id, &events);
        Ok(Followed {
            id,
            body,
            events,
            ended: false,
            failed: false,
            refused: None,
        })
    }

    /// Run the request on Hermes. One that takes too long is answered by saying so, and its reply
    /// goes to the room later.
    fn hermes(&self, device: &str, sent: Handoff) -> Said {
        let wait = self.relay.shared.config.phone.run_wait;
        let end = Instant::now() + wait;
        let (body, ended) = self.body(sent);
        let mut run = match self.start_run(body) {
            Ok(run) => run,
            Err(e) => {
                log(&format!("phone: Hermes run not started: {}", e.kind));
                return Said::new(HERMES_DOWN, "hermes");
            }
        };
        mark_mentioned(ended); // Hermes has the note now
        let Some(reply) = self.settle(&mut run, end) else {
            let late = Brain::new(Arc::clone(&self.relay));
            spawn("phone late", move || late.post_late(run));
            return Said::new(STILL_WORKING, "hermes");
        };
        let said = self.cleaned(&run, &reply);
        if without_question_tail(&said.text).1 {
            let asked = (said.session.clone(), self.relay.shared.now());
            lock(&self.asked).insert(device.to_string(), asked);
        }
        said
    }

    /// The reply of `run`, `None` at `end`. A lookup that failed runs once more on the default
    /// model: nothing was said yet, so nothing is lost.
    fn settle(&self, run: &mut Followed, end: Instant) -> Option<String> {
        let reply = self.finish(run, end)?;
        let Some(model) = run.body.get("model").filter(|_| run.failed) else {
            return Some(reply);
        };
        let model = model.as_str().unwrap_or("");
        log(&format!(
            "phone: lookup run on {model} failed, default model"
        ));
        match self.start_run(self.on_default_model(&run.body)) {
            Ok(again) => *run = again,
            Err(e) => {
                log(&format!("phone: default model run not started: {}", e.kind));
                return Some(reply);
            }
        }
        self.finish(run, end)
    }

    /// Follow `run` until it ends and settles, `None` at `end`.
    fn finish(&self, run: &mut Followed, end: Instant) -> Option<String> {
        while !run.ended {
            let left = end.checked_duration_since(Instant::now())?;
            let Some(event) = run.events.next_within(left.min(Duration::from_secs(1))) else {
                continue;
            };
            match name_of(&event) {
                "approval.request" => self.refuse(run, &event),
                name => run.ended = ends_run(name),
            }
        }
        for _ in 0..LOOKS {
            if Instant::now() > end {
                return None;
            }
            // one that cannot be read now may be read in a second
            if let Ok(state) = self.relay.gateway.status(&run.id) {
                let status = state.get("status").and_then(Value::as_str);
                let status = status.unwrap_or("None");
                if !is_unsettled(status) {
                    run.failed = status == "failed";
                    let output = state.get("output").and_then(Value::as_str).unwrap_or("");
                    return Some(match (trim(output), run.failed) {
                        ("", true) => HERMES_DOWN.to_string(),
                        ("", false) => format!("The run ended as {status}."),
                        (output, _) => output.to_string(),
                    });
                }
            }
            std::thread::sleep(Duration::from_secs(1));
        }
        Some(LOST_REPLY.to_string())
    }

    /// Refuse the approval the run asks for: the phone cannot give one.
    fn refuse(&self, run: &mut Followed, event: &Value) {
        let of = |key: &str| event.get(key)?.as_str().filter(|t| !t.is_empty());
        let what = of("description").or_else(|| of("command"));
        run.refused = Some(what.unwrap_or("a protected action").to_string());
        if let Err(e) = self.relay.gateway.approve(&run.id, false) {
            log(&format!("phone: approval deny failed: {}", e.kind));
        }
    }

    /// The reply as the phone gets it.
    fn cleaned(&self, run: &Followed, reply: &str) -> Said {
        let text = match &run.refused {
            Some(what) => {
                format!("That was refused from the phone, so ask again at the desk: {what}.")
            }
            None if is_ignore(reply) => NOT_CAUGHT.to_string(),
            None => reply.to_string(),
        };
        let session = run.body.get("session_id").and_then(Value::as_str);
        Said {
            session: session.unwrap_or("").to_string(),
            ..Said::new(text, "hermes")
        }
    }

    /// Post the reply of a run that outlived the wait to the room it belongs in.
    fn post_late(&self, mut run: Followed) {
        let Some(reply) = self.settle(&mut run, Instant::now() + LATE) else {
            return;
        };
        let asked = run.body.get("input").and_then(Value::as_str).unwrap_or("");
        let said = self.in_its_room(self.cleaned(&run, &reply), asked);
        let room = if said.work { Room::Work } else { Room::Notes };
        self.relay.voice.post(&format!("Iris: {}", said.text), room);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_phones_instructions_have_no_television_and_no_self_wake() {
        let desk = prompt::instructions("named Iris", "id", false);
        let text = instructions(&desk);
        assert!(text.starts_with("Voice request from the owner on his phone or watch"));
        for gone in ["[IGNORE]", "TV", "wake you"] {
            assert!(desk.contains(gone) && !text.contains(gone), "{gone}");
        }
        for kept in [
            "Friday is another name he calls you. ",
            "Yes or no?",
            "named Iris",
        ] {
            assert!(text.contains(kept), "{kept}");
        }
    }

    #[test]
    fn at_most_three_sentences_are_read_out() {
        assert_eq!(spoken(" done! "), "Done.");
        assert_eq!(spoken("One. Two. Three. Four."), "One. Two. Three.");
    }
}
