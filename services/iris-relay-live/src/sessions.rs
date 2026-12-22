//! A session from the listener: whether it is dropped, what it means as a local command, and who
//! gets it.

use std::sync::{Arc, OnceLock};

use iris_intents::{barge_phrase, rewrite_of, Intent, Origin, HEARD_IN_CONTEXT};
use iris_relay::phrases::{
    filler_words, has_compound_word, is_filler_only, skip_slip, split_compound,
};
use iris_spool::Session;

use crate::clock::log;
use crate::fault::Outcome;
use crate::questions::spoken_answer;
use crate::relay::{Lane, Relay, State};
use crate::request::{is_wake, LocalCommand, Req};
use crate::voice::Room;

/// Where a session's files are kept.
pub struct Kept {
    pub wav: std::path::PathBuf,
    pub note: std::path::PathBuf,
}

impl Relay {
    /// A finished session arrived. Never waits for him.
    pub fn on_session(&self, session: Session, kept: Kept) -> Outcome<()> {
        let wake = is_wake(session.origin);
        let now = self.shared.now();
        let mut req = Req::new(session.text, session.origin, now);
        req.wav = Some(kept.wav);
        req.note = Some(kept.note);
        req.bare = session.bare;
        req.heard_ms = session.heard_ms;
        req.intent = session.intent;
        req.early = session.early;
        req.weak = session.weak;
        req.busy = session.busy;
        req.name_at = session.name_at;
        req.judged = session.judged;
        req.judge_mode = session.judge_mode;
        if session.test {
            return self.on_test(req);
        }
        if wake {
            req.pend = Some(self.shared.pending.claim(now));
            self.under_lock(|st| {
                st.flight(&req);
                st.latest_at = st.latest_at.max(now);
            });
        }
        let cell = OnceLock::new();
        let found = || Arc::clone(cell.get_or_init(|| Arc::new(self.resolve_local(&req))));
        if wake && self.gate_rejects(&req, &found) {
            req.release(); // unheard; the recording stays
            return Ok(());
        }
        if self.armed_yes_rejected(&req) {
            return Ok(()); // the question stays open
        }
        // before the lock: it may ask the player
        let plan = found();
        if self.needs_his_voice(&req) && self.shared.gate.no_wake_rejects(&req) {
            self.drop_session(&req, "not his voice");
            return Ok(());
        }
        if wake {
            let name = plan.intent.as_ref().map(|i| i.name);
            self.shared.repairs.observe(&req.text, name);
        }
        req.plan = Some(plan);
        self.prepare_guess(&req);
        if req.origin == Origin::Wake {
            self.shared.follow.restart();
            self.shared.expecting.clear(); // her name: not an answer to what she asked
        }
        let mine = req.clone();
        let routed = self.locked(|st| {
            self.expire_questions(st);
            self.route(st, mine);
        });
        if routed.is_err() {
            req.release();
        }
        routed
    }

    /// A test session: a command is only logged, anything else is a silent run.
    fn on_test(&self, req: Req) -> Outcome<()> {
        let found = self.resolve_local(&req);
        log("test session");
        let id = req.test_id();
        let tag = if id.is_empty() {
            String::new()
        } else {
            format!(" [{id}]")
        };
        let line = |i: &Intent| {
            let (name, handler) = (i.name, i.handler());
            log(&format!(
                "test: local {name} would run do_{handler}, not run{tag}"
            ));
        };
        if !found.several.is_empty() {
            log(&format!(
                "local: {} commands in one request",
                found.several.len()
            ));
            found.several.iter().for_each(|(_, i)| line(i));
        } else if let Some(intent) = &found.intent {
            line(intent);
            if found.listened {
                self.note_drift(&req, intent, found.music);
            }
        } else if is_wake(req.origin) {
            let lane = Lane {
                test: true,
                ..Lane::default()
            };
            return self.locked(|st| self.start_run(st, req, lane));
        } else {
            let origin = req.origin.as_str();
            log(&format!("test: {origin} session would be dropped"));
        }
        Ok(())
    }

    /// Whether the voiceprint gate drops the session. "Call's over" is never judged: it has to
    /// get through, and nothing else does during a call.
    fn gate_rejects(&self, req: &Req, found: &dyn Fn() -> Arc<LocalCommand>) -> bool {
        if self.voice.call_until().is_some() && self.is_call_end(req) {
            return false;
        }
        self.shared.gate.rejects(req, found)
    }

    /// Whether the session has no wake phrase and asks for a playlist, whose name is free text a
    /// TV can say.
    fn needs_his_voice(&self, req: &Req) -> bool {
        if is_wake(req.origin) {
            return false;
        }
        let found = self.shared.matcher.heard_command(&req.text, false, true);
        found.is_some_and(|i| HEARD_IN_CONTEXT.contains(&i.name))
    }

    /// The call command `req` carries.
    fn call_command(&self, req: &Req) -> Option<&'static str> {
        let matched = || self.shared.matcher.matches(&req.text, req.origin, false);
        let intent = self.listener_intent(req).or_else(matched)?;
        ["call_start", "call_end"]
            .into_iter()
            .find(|name| *name == intent.name)
    }

    fn is_call_end(&self, req: &Req) -> bool {
        is_wake(req.origin) && self.call_command(req) == Some("call_end")
    }

    // ---- who gets it ----

    fn route(&self, st: &mut State, req: Req) {
        if self.voice.call_until().is_some() && !self.is_call_end(&req) {
            log(&format!(
                "call mode: {} session dropped ({} words)",
                req.origin.as_str(),
                req.words()
            ));
            req.discard(); // the other party's voice
            return req.release();
        }
        if is_wake(req.origin) {
            return self.converse(st, req);
        }
        let answered = req.origin == Origin::Armed && self.armed_answers(st, &req);
        if answered || self.try_local(st, &req) {
            return;
        }
        self.drop_session(&req, "no media command");
    }

    /// A wake or follow session: a stop, hold or resume phrase, an answer to an open question, or
    /// a request.
    fn converse(&self, st: &mut State, req: Req) {
        if self.acts_on_flights(st, &req) || self.answers_guess(st, &req) {
            return;
        }
        let answer = spoken_answer(self, &req.text);
        if st.pending_yes.is_some() && self.settle_pending(st, answer) {
            self.post_you(&req, Room::Notes);
            return req.release();
        }
        match answer.filter(|_| self.asked(st).is_some()) {
            Some(answer) => {
                self.post_you(&req, Room::Notes);
                self.answer_question(st, answer);
                req.release();
            }
            None => self.new_input(st, req),
        }
    }

    /// Anything that is no answer is a request of its own.
    pub fn new_input(&self, st: &mut State, mut req: Req) {
        let words = filler_words(&req.text);
        if is_filler_only(&words) {
            log(&format!(
                "session skipped (filler only, {} words)",
                words.len()
            ));
            return req.release();
        }
        if !self.voice.paused().is_empty() {
            self.drop_held(st, "a new request", None);
        }
        if self.call_command(&req).is_none() {
            self.remind(st);
        }
        log(&format!("session ({} chars)", req.text.chars().count()));
        let question = if req.origin == Origin::Follow {
            self.shared.expecting.fresh()
        } else {
            String::new()
        };
        if self.try_local(st, &req) {
            return self.shared.expecting.clear();
        }
        if !question.is_empty() {
            self.shared.expecting.clear(); // one answer per question
            log("follow-up taken as an answer to her question");
            req.answers = question;
            let lane = Lane {
                decided: true, // the fast tier does not know her question
                ..Lane::default()
            };
            let req = self.with_memory(st, req);
            return self.start_run(st, req, lane);
        }
        if self.ask_again(&req) {
            return;
        }
        let req = self.with_memory(st, req);
        self.start_run(st, req, Lane::default());
    }

    // ---- what it means as a local command ----

    /// Run `req` here when it is a plain command.
    fn try_local(&self, st: &mut State, req: &Req) -> bool {
        let started = self.shared.mono();
        let Some(found) = req.plan.clone().filter(|p| p.is_local()) else {
            return false;
        };
        if !found.several.is_empty() {
            let count = found.several.len();
            log(&format!("local: {count} commands in one request"));
            self.dispatch_several(found.several.clone(), req.clone(), started);
            return true;
        }
        let Some(intent) = found.intent.clone() else {
            return false;
        };
        let mut req = req.clone();
        if !found.rewritten.is_empty() {
            req.on_done = Some(self.alias_done(&req, &found, intent.name));
        }
        if found.listened {
            let (asked, music) = (req.clone(), self.cached_music_state());
            let intent = intent.clone();
            st.later(move |relay| {
                relay.note_drift(&asked, &intent, music);
                Ok(())
            });
        }
        self.dispatch(intent, req, started);
        true
    }

    /// In the order the relay decides: the focus, the listener's intent, several commands in one
    /// request, the matcher.
    pub fn resolve_local(&self, req: &Req) -> LocalCommand {
        let one = |intent, listened| LocalCommand {
            intent: Some(intent),
            listened,
            ..LocalCommand::default()
        };
        if let Some(intent) = self.context_intent(req) {
            return one(intent, false);
        }
        if let Some(intent) = self.listener_intent(req) {
            return one(intent, true);
        }
        let several = self.compound(req);
        if !several.is_empty() {
            return LocalCommand {
                several,
                ..LocalCommand::default()
            };
        }
        let intent = self.matched_intent(&req.text, req.origin);
        let rewritten = rewrite_of(&req.text, intent.as_ref()).unwrap_or_default();
        LocalCommand {
            music: if rewritten.is_empty() {
                Default::default()
            } else {
                self.music_state()
            },
            intent,
            rewritten,
            ..LocalCommand::default()
        }
    }

    /// What a short follow-up means after the last action.
    fn context_intent(&self, req: &Req) -> Option<Intent> {
        if !is_wake(req.origin) {
            return None;
        }
        let (subject, step) = self.focus.active()?;
        let party = self.focus.lamp_in_party();
        let matcher = &self.shared.matcher;
        let found = matcher.context_match(&req.text, req.origin, subject, party, step)?;
        log(&format!("focus {}: {}", subject.as_str(), found.name));
        Some(found)
    }

    /// Whether a playlist may be asked for without her name: he ran a music command lately, or
    /// the player plays.
    fn music_in_context(&self) -> bool {
        self.focus.music_recent() || self.soloist_playing()
    }

    /// The listener's own intent, after the relay's checks.
    fn listener_intent(&self, req: &Req) -> Option<Intent> {
        let raw = req.intent.as_ref()?;
        let read = |ctx| iris_intents::listener_intent(raw, &req.text, req.origin, ctx);
        let found = read(false);
        // the player is asked only when music makes the difference
        let found = if found.is_err() && read(true).is_ok() && self.music_in_context() {
            read(true)
        } else {
            found
        };
        found
            .map_err(|why| log(&format!("listener intent ignored ({why})")))
            .ok()
    }

    /// The commands of a request said as several, each one a command of its own; none otherwise.
    fn compound(&self, req: &Req) -> Vec<(String, Intent)> {
        if !is_wake(req.origin) {
            return Vec::new();
        }
        let parts = split_compound(&req.text).into_iter();
        let found: Option<Vec<_>> = parts
            .map(|part| {
                let intent = self.matched_intent(&part, req.origin)?;
                Some((part, intent))
            })
            .collect();
        found.unwrap_or_default()
    }

    /// The matcher's intent, or a skip the recogniser bent while music plays. The player is asked
    /// only when its answer decides.
    pub fn matched_intent(&self, text: &str, origin: Origin) -> Option<Intent> {
        let matcher = &self.shared.matcher;
        let read = |playing: bool| {
            if is_wake(origin) {
                return matcher.matches(text, origin, playing);
            }
            let plain = matcher.heard_command(text, playing, false);
            let context = || matcher.heard_command(text, playing, true);
            plain.or_else(|| context().filter(|_| self.music_in_context()))
        };
        let quiet = read(false);
        let loud = read(true);
        if loud != quiet && self.soloist_playing() {
            if let Some(intent) = loud {
                log(&format!("local: a bent {} while music plays", intent.name));
                return Some(intent);
            }
        }
        quiet.or_else(|| self.bent_skip(text, origin))
    }

    fn bent_skip(&self, text: &str, origin: Origin) -> Option<Intent> {
        let said_media = || iris_intents::has_media_word(&iris_intents::normalize(text));
        let may_be = !has_compound_word(text)
            && (is_wake(origin) || said_media())
            && skip_slip(text)
            && self.soloist_playing();
        if !may_be {
            return None;
        }
        log("local: a bent skip while music plays");
        let matcher = &self.shared.matcher;
        matcher.matches("skip the song", Origin::Wake, false)
    }

    /// Log when the relay's own matcher would not have found the listener's intent.
    fn note_drift(&self, req: &Req, intent: &Intent, music: crate::request::Music) {
        let found = self.matched_intent(&req.text, req.origin);
        let name = found.as_ref().map_or("none", |i| i.name);
        if name != intent.name {
            return log(&format!(
                "listener intent differs (listener={} relay={name})",
                intent.name
            ));
        }
        if let Some(rewritten) = rewrite_of(&req.text, found.as_ref()) {
            let read = LocalCommand {
                rewritten,
                music,
                ..LocalCommand::default()
            };
            self.alias_done(req, &read, name)(crate::request::Ended::Ran);
        }
    }

    /// A session that is a stop, hold or resume phrase and nothing else acts on the other
    /// requests in flight. True when it did.
    fn acts_on_flights(&self, st: &mut State, req: &Req) -> bool {
        use iris_intents::BargePhrase;
        if !self.shared.config.talk.stop_hold {
            return false;
        }
        let Some(phrase) = barge_phrase(&req.text) else {
            return false;
        };
        let me = req.pend.as_ref();
        let paused = self.voice.paused();
        let held = paused.keys().any(|t| !st.settling.contains(t));
        let flights = st.active(me);
        let talking = self.shared.config.files.speaking.exists();
        let busy = held
            || !st.settling.is_empty()
            || st.pending_yes.is_some()
            || flights.iter().any(|f| f.work)
            || (talking && !flights.is_empty());
        match phrase {
            BargePhrase::Stop if busy => {
                self.cancel_flights(st, me, None);
            }
            BargePhrase::Hold if busy => {
                self.hold_flights(st, None, me, None);
            }
            BargePhrase::Resume if held => self.resume_flights(st),
            _ => return false, // the usual rules for "stop"; the others are ordinary words
        }
        log(&format!(
            "{} phrase acted on ({} words)",
            phrase.as_str(),
            req.words()
        ));
        req.release();
        true
    }
}
