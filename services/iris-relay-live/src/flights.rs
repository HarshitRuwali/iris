//! Stop and hold: what "stop" and "wait" do to the requests in flight (`docs/voice/stop-hold.md`),
//! and the plain barge-in, which stays open for a moment because a stop or hold may follow it.

use std::collections::HashSet;

use crate::clock::log;
use crate::files;
use crate::hermes::Fate;
use crate::relay::{Relay, State};
use crate::request::{Question, Token};
use crate::stream::Owner;
use crate::text::squash;
use crate::voice::{Barge, Desk, Item, Room};

/// A file's time comes from a coarser clock than the one a request is stamped with.
const CLOCK_SLACK_S: f64 = 0.05;
/// While a reply is held the follow window is opened again this often: it is shorter than the
/// hold, and "go on" needs it.
const FOLLOW_EVERY_S: f64 = 4.0;

/// The tokens of the requests in flight that began at or before `before`.
fn in_flight(st: &State, except: Option<&Token>, before: Option<f64>) -> Vec<Token> {
    let flights = st.active(except).into_iter().map(|f| f.token.clone());
    flights
        .filter(|t| before.is_none_or(|b| t.born <= b + CLOCK_SLACK_S))
        .collect()
}

impl Relay {
    /// A "yes" that waits for a veto is vetoed. True when there was one.
    fn veto(&self, st: &mut State) -> bool {
        let Some(question) = st.pending_yes.as_ref().map(|p| p.question.clone()) else {
            return false;
        };
        self.close_question(st, &question);
        true
    }

    /// He said stop: end every request in flight but `except`, its runs, speech, questions and
    /// background jobs, and say nothing. What it already did is not undone. How many there were.
    pub fn cancel_flights(
        &self,
        st: &mut State,
        except: Option<&Token>,
        before: Option<f64>,
    ) -> usize {
        let vetoed = usize::from(self.veto(st));
        let list = in_flight(st, except, before);
        if list.is_empty() {
            if vetoed > 0 {
                self.voice.post("Iris (stopped)", Room::Notes);
                log("stop: a yes in its veto window was vetoed");
            }
            return vetoed;
        }
        let tokens: HashSet<Token> = list.iter().cloned().collect();
        tokens.iter().for_each(|t| t.cancel()); // first: every thread of them sees it
        let mine = |t: Option<&Token>| t.is_some_and(|t| tokens.contains(t));
        if mine(st.guess.as_ref().and_then(|g| g.token())) {
            self.drop_guess(st, "stopped", "cancelled");
        }
        st.settling.retain(|t| !tokens.contains(t));
        let (runs, sessions) = self.end_runs(st, &tokens);
        st.waiting.retain(|r| !mine(r.pend.as_ref()));
        if st.desk.as_ref().is_some_and(|d| sessions.contains(&d.id)) {
            st.roll_desk("stopped"); // Hermes keeps the cut turn
        }
        for flight in st.flights.iter().filter(|f| tokens.contains(&f.token)) {
            flight.watchers.iter().for_each(|w| w.cancel());
            flight.streams.iter().for_each(|s| s.barged());
        }
        self.voice.cancel(&tokens);
        let since = list.iter().map(|t| t.born).fold(f64::MAX, f64::min);
        let count = runs.len();
        self.aside("stop", move |relay| {
            relay.stop_runs(&runs);
            // twice: a job may be started just as the stop lands
            relay.jobs().cancel(&sessions, since);
            std::thread::sleep(std::time::Duration::from_secs(2));
            relay.jobs().cancel(&sessions, since);
        });
        tokens.iter().for_each(|t| t.release());
        self.drain(st);
        self.voice.post("Iris (stopped)", Room::Notes);
        log(&format!(
            "stop: {} request(s) cancelled, {count} run(s) stopped",
            tokens.len()
        ));
        tokens.len() + vetoed
    }

    /// Take the runs of `tokens` out of the state and close their questions: the Hermes runs to
    /// stop, and every session they used. A run whose POST is not out yet stays: it sees the
    /// stop itself.
    fn end_runs(&self, st: &mut State, tokens: &HashSet<Token>) -> (Vec<String>, HashSet<String>) {
        let mine = |t: &Option<Token>| t.as_ref().is_some_and(|t| tokens.contains(t));
        let flights = st.flights.iter().filter(|f| tokens.contains(&f.token));
        let mut sessions: HashSet<String> =
            flights.flat_map(|f| f.sessions.iter().cloned()).collect();
        let runs = st.runs.iter().filter(|r| mine(&r.req.pend));
        let ids: Vec<String> = runs.clone().map(|r| r.id.clone()).collect();
        let hermes = runs
            .filter(|r| r.is_hermes())
            .map(|r| r.id.clone())
            .collect();
        let asked = st.questions.iter().cloned();
        let asked: Vec<_> = asked
            .filter(|q: &std::sync::Arc<Question>| ids.contains(&q.run))
            .collect();
        for question in &asked {
            self.close_question(st, question);
        }
        st.runs.retain(|r| r.starting || !mine(&r.req.pend));
        let held: Vec<_> = st.held.iter().filter(|h| mine(&h.pend)).cloned().collect();
        for held in held {
            sessions.insert(held.sid.clone());
            if self.settle_held(st, &held, Fate::Stopped) {
                st.dirty_desk(&held);
                self.aside("stop", move |relay| held.stop(relay));
            }
        }
        (hermes, sessions)
    }

    /// Stop runs at the gateway; a failure is only logged.
    pub fn stop_runs(&self, runs: &[String]) {
        for run in runs {
            if let Err(e) = self.gateway.stop(run) {
                log(&format!("run {run} stop failed: {}", e.kind));
            }
        }
    }

    /// He said wait: keep what the requests in flight say, and open the follow window for a "go
    /// on". The work underneath goes on. `playing` is the item cut. False when there was nothing
    /// to hold.
    pub fn hold_flights(
        &self,
        st: &mut State,
        playing: Option<&Item>,
        except: Option<&Token>,
        before: Option<f64>,
    ) -> bool {
        let vetoed = self.veto(st);
        let tokens: HashSet<Token> = in_flight(st, except, before).into_iter().collect();
        if tokens.is_empty() {
            return vetoed;
        }
        let settling = st.settling.iter();
        let converted: HashSet<Token> = settling.filter(|t| tokens.contains(*t)).cloned().collect();
        st.settling.retain(|t| !tokens.contains(t));
        self.voice.restart_hold(&converted);
        let fresh = self.pause(tokens, playing);
        if fresh > 0 {
            let seconds = self.shared.config.talk.hold_resume_s;
            log(&format!(
                "hold: {fresh} request(s) paused for up to {seconds} s"
            ));
        }
        self.open_follow(st);
        true
    }

    /// Pause the replies of `tokens` that are not held yet; how many.
    fn pause(&self, mut tokens: HashSet<Token>, playing: Option<&Item>) -> usize {
        let paused = self.voice.paused();
        let foreign = playing
            .filter(|i| i.token().is_none_or(|t| !tokens.contains(&t)))
            .and_then(|i| i.owner.as_ref());
        tokens.retain(|t| !paused.contains_key(t));
        if !tokens.is_empty() {
            self.voice.pause(&tokens, playing);
            if let Some(owner) = foreign {
                self.voice.drop_rest(owner); // no request's reply: a plain barge-in
            }
        }
        tokens.len()
    }

    fn open_follow(&self, st: &mut State) {
        files::signal(&self.shared.config.files.follow);
        st.follow_at = self.shared.mono();
    }

    /// A plain barge-in: silence now, the rest waits a moment for a stop or hold.
    fn settle_flights(&self, st: &mut State, playing: Option<&Item>, before: f64) -> bool {
        let tokens: HashSet<Token> = in_flight(st, None, Some(before)).into_iter().collect();
        if tokens.is_empty() {
            return false;
        }
        let paused = self.voice.paused();
        let fresh = tokens.iter().filter(|t| !paused.contains_key(*t)).cloned();
        let fresh: Vec<Token> = fresh.collect();
        if self.pause(tokens, playing) > 0 {
            st.settling.extend(fresh);
            st.settle_until = self.shared.mono() + self.shared.config.talk.barge_settle_s;
            log("barge-in: stopped speaking (the rest waits for a stop or hold)");
        }
        true
    }

    /// He said go on: say what was held, from the sentence that was cut.
    pub fn resume_flights(&self, st: &mut State) {
        let paused = self.voice.paused().into_keys();
        let tokens: HashSet<Token> = paused.filter(|t| !st.settling.contains(t)).collect();
        self.voice.resume(&tokens);
        for flight in st.flights.iter().filter(|f| tokens.contains(&f.token)) {
            flight.streams.iter().for_each(|s| s.post_deferred());
        }
        log("hold: resumed");
    }

    /// What is held is not wanted any more (`tokens` only, else all): it is posted instead of
    /// said. The runs go on.
    pub fn drop_held(&self, st: &mut State, why: &str, tokens: Option<HashSet<Token>>) {
        let tokens = tokens.unwrap_or_else(|| self.voice.paused().into_keys().collect());
        if tokens.is_empty() {
            return;
        }
        let (soft, firm): (HashSet<Token>, HashSet<Token>) = tokens
            .iter()
            .cloned()
            .partition(|t| st.settling.contains(t));
        st.settling.retain(|t| !tokens.contains(t));
        let items = self.voice.take_held(&tokens);
        let said: Vec<String> = items
            .iter()
            .filter(|i| !matches!(i.owner, Some(Owner::Bridge(_))))
            .filter(|i| i.token().is_none_or(|t| !soft.contains(&t)))
            .map(|i| squash(&i.text))
            .filter(|t| !t.is_empty())
            .collect();
        for flight in st.flights.iter().filter(|f| tokens.contains(&f.token)) {
            for stream in &flight.streams {
                stream.barged();
                if !said.is_empty() && firm.contains(&flight.token) {
                    stream.held_was_posted();
                } else {
                    stream.post_deferred();
                }
            }
        }
        for item in &items {
            if let Some(question) = &item.question {
                st.questions
                    .retain(|q| !std::sync::Arc::ptr_eq(q, question));
                question.close();
            }
            if let Some(owner) = &item.owner {
                owner.barged();
                owner.cut_off();
            }
        }
        tokens.iter().for_each(|t| t.release());
        if !soft.is_empty() {
            log("barge-in: stopped speaking");
            self.voice.post("Iris (interrupted)", Room::Notes);
        }
        if !said.is_empty() {
            let held = format!("Iris (held): {}", said.join(" "));
            self.voice.post(&held, Room::Notes);
        }
        log(&format!("hold: dropped ({why})"));
    }

    /// End a barge-in nothing followed and a hold that lasted too long.
    pub fn expire_hold(&self, st: &mut State) {
        let now = self.shared.mono();
        if !st.settling.is_empty() && now > st.settle_until {
            let settled = st.settling.clone();
            self.drop_held(st, "settled", Some(settled));
        }
        let mut paused = self.voice.paused();
        paused.retain(|t, _| !st.settling.contains(t));
        let Some(oldest) = paused.values().copied().reduce(f64::min) else {
            return;
        };
        if now - oldest > self.shared.config.talk.hold_resume_s {
            self.drop_held(st, "timeout", Some(paused.into_keys().collect()));
        } else if now - st.follow_at > FOLLOW_EVERY_S {
            self.open_follow(st);
        }
    }

    /// A `.barge` that arrived while she is silent; while she speaks the speaker takes it.
    pub fn check_barge(&self) {
        let files = &self.shared.config.files;
        if files.speaking.exists() || !files.barge.exists() {
            return;
        }
        let kind = self.voice.take_barge();
        let before = Some(self.voice.barge_at());
        self.under_lock(|st| match kind {
            Some(Barge::Stop) => {
                self.cancel_flights(st, None, before);
            }
            Some(Barge::Hold) => {
                self.hold_flights(st, None, None, before);
            }
            Some(Barge::Name) | None => {}
        });
    }
}

impl Desk for Relay {
    fn active(&self) -> Vec<(u64, f64)> {
        self.active_runs()
    }

    fn on_barge(&self, kind: Barge, playing: Option<&Item>) -> bool {
        let before = self.voice.barge_at();
        let mut acted = false;
        self.under_lock(|st| {
            acted = match kind {
                Barge::Stop => self.cancel_flights(st, None, Some(before)) > 0,
                Barge::Hold => self.hold_flights(st, playing, None, Some(before)),
                Barge::Name => self.settle_flights(st, playing, before),
            };
        });
        acted
    }
}
