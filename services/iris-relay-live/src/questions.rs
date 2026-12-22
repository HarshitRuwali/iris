//! What she asks him: the yes/no questions of Hermes and her own, one at a time, and "Did you
//! mean ...?" for a garbled request the fast tier guessed at. A "yes" counts only for a question
//! he has heard, and runs a guess only in his voice.

use std::sync::Arc;

use iris_intents::phrases::{classify_yes_no, Answer};
use iris_intents::{Intent, Origin};

use crate::clock::log;
use crate::hermes::APPROVE_HINT;
use crate::local::Reply;
use crate::records::Repair;
use crate::relay::{Lane, PendingYes, Relay, State};
use crate::repair::{is_repair_local, label_text_of, only_drops, repaired_text, values_grounded};
use crate::request::{
    Asker, Ended, LocalCommand, Music, OnDone, Question, Req, Spec, Token, HOLD_S,
};
use crate::stream::Owner;
use crate::text::plain_words;
use crate::voice::{Item, Room};

/// A "yes" waits this long for a "but don't".
const GRACE_S: f64 = 2.0;
/// A session without her name answers only this soon after the question and with this few words.
const WINDOW_S: f64 = 20.0;
const ANSWER_WORDS: usize = 6;
const REMINDER: &str = "Sorry, was that a yes or a no, for my question?";
const APPROVAL_FAILED: &str = "That did not go through.";
/// Commands whose argument must be words he said.
const VALUED: [&str; 2] = ["set_volume", "timer_set"];

/// "Did you mean ...?" while his answer may come.
pub struct Guess {
    pub question: Arc<Question>,
    words: String,
    intent: String,
    /// The request it was made for, and the player's state then.
    req: Req,
    music: Music,
    /// The exchange it left in the history.
    past: u64,
    /// What a "yes" in this session (by its arrival) would run, when it is his voice.
    checked: Option<(f64, Option<Req>)>,
}

impl Guess {
    pub fn token(&self) -> Option<&Token> {
        self.req.pend.as_ref()
    }
}

/// The answer in what he said. A music command ("stop the song") is none.
pub fn spoken_answer(relay: &Relay, text: &str) -> Option<Answer> {
    if relay
        .shared
        .matcher
        .heard_command(text, false, false)
        .is_some()
    {
        return None;
    }
    classify_yes_no(text)
}

impl Relay {
    // ---- yes/no questions ----

    /// Queue a question behind the open ones; it is announced when it is the one to ask now.
    pub fn add_question(&self, st: &mut State, question: Arc<Question>) {
        if st.questions.is_empty() && st.pending_yes.is_none() {
            question.announce();
        }
        st.questions.push(question);
    }

    /// Put an approval to him: now, or when its turn comes.
    pub fn ask(&self, question: Arc<Question>, seq: u64) {
        let asked = Arc::clone(&question);
        self.under_lock(|st| self.add_question(st, question));
        if asked.announced() {
            let text = asked.prompt.clone();
            self.voice.say(Item::new(text, seq, Some(asked), None));
        }
    }

    /// Ask the oldest question that was not asked yet.
    fn announce_head(&self, st: &State) {
        let head = st.questions.first().filter(|q| !q.announced());
        let Some(question) = head.filter(|_| st.pending_yes.is_none()) else {
            return;
        };
        question.announce();
        let text = format!("Also, {}", question.prompt);
        self.voice
            .say(Item::new(text, 0, Some(Arc::clone(question)), None));
    }

    /// The question a yes or no can answer now: the oldest, once he has heard it.
    pub fn asked(&self, st: &State) -> Option<Arc<Question>> {
        let head = st.questions.first();
        head.filter(|q| q.spoken_at().is_some()).cloned()
    }

    /// Remind him, once, of the question he did not answer, when `may` allows it.
    pub fn remind(&self, st: &State, may: impl FnOnce() -> bool) {
        let open = self.asked(st).filter(|q| !q.reminded());
        let Some(question) = open.filter(|_| may()).filter(|q| q.remind()) else {
            return;
        };
        let text = if question.asker == Asker::Approval {
            format!("{REMINDER} {APPROVE_HINT}")
        } else {
            REMINDER.to_string()
        };
        self.voice.say(Item::new(text, 0, Some(question), None));
    }

    /// Apply his answer to the open question. A "no" counts at once, a "yes" after a moment.
    pub fn answer_question(&self, st: &mut State, answer: Answer) {
        if st.questions.is_empty() {
            return;
        }
        let question = st.questions.remove(0);
        question.close();
        if answer == Answer::No {
            return self.apply_answer(st, &question, answer, None);
        }
        log(&format!(
            "yes to {}, waiting {GRACE_S:.1} s for a veto",
            kind_of(&question)
        ));
        // claimed now, so the music stays down through the wait
        let now = self.shared.now();
        let pend = (question.asker == Asker::Confirm).then(|| self.shared.pending.claim(now));
        st.pending_yes = Some(PendingYes {
            question,
            due: now + GRACE_S,
            pend,
        });
    }

    fn apply_answer(
        &self,
        st: &mut State,
        question: &Arc<Question>,
        answer: Answer,
        pend: Option<Token>,
    ) {
        log(&format!(
            "answer {} to {}",
            answer.as_str(),
            kind_of(question)
        ));
        let yes = answer == Answer::Yes;
        if question.asker == Asker::Approval {
            // the next question is asked once this one is settled
            return self.deliver_approval(st, question, yes, false);
        }
        let now = self.shared.now();
        let mut req = Req::new(if yes { "Yes." } else { "No." }, Origin::Wake, 0.0);
        req.pend = Some(pend.unwrap_or_else(|| self.shared.pending.claim(now)));
        let lane = Lane {
            session: Some(question.session.clone()),
            ..Lane::default()
        };
        self.start_run(st, req, lane);
        self.announce_head(st);
    }

    /// Another session came while a "yes" waits: a no makes it a no, anything else lets it
    /// through. True when the session was only that answer.
    pub fn settle_pending(&self, st: &mut State, answer: Option<Answer>) -> bool {
        let Some(waiting) = st.pending_yes.take() else {
            return false;
        };
        let last = if answer == Some(Answer::No) {
            Answer::No
        } else {
            Answer::Yes
        };
        self.apply_answer(st, &waiting.question, last, waiting.pend);
        answer.is_some()
    }

    /// Give a "yes" to the asker once nothing vetoed it.
    pub fn deliver_due_yes(&self, st: &mut State) {
        let now = self.shared.now();
        if let Some(due) = st.pending_yes.take_if(|p| now >= p.due) {
            self.apply_answer(st, &due.question, Answer::Yes, due.pend);
        }
    }

    /// Queue his answer to an approval for the gateway, once. `lapsed`: nobody answered.
    fn deliver_approval(&self, st: &mut State, question: &Arc<Question>, yes: bool, lapsed: bool) {
        if !question.post() {
            return log("approval answer ignored: already on its way");
        }
        let question = Arc::clone(question);
        st.later(move |relay| relay.send_approval(&question, yes, lapsed));
    }

    fn send_approval(
        &self,
        question: &Arc<Question>,
        yes: bool,
        lapsed: bool,
    ) -> crate::fault::Outcome<()> {
        let sent = self.gateway.approve(&question.run, yes);
        let refused = match &sent {
            Err(e) if e.status > 0 => {
                log(&format!("approval post failed: {}", e.status));
                Some(e.status)
            }
            _ => None,
        };
        self.under_lock(|st| {
            if lapsed {
                return;
            }
            if let Some(status) = refused {
                // after a 5xx the approval still waits there, so his next yes can be tried
                let again = yes && status >= 500;
                if again {
                    question.reopen();
                    st.questions.insert(0, Arc::clone(question));
                }
                let carried = again.then(|| Arc::clone(question));
                self.voice.say(Item::new(APPROVAL_FAILED, 0, carried, None));
            }
            self.announce_head(st);
        });
        match sent {
            Err(e) if refused.is_none() => Err(e),
            _ => Ok(()),
        }
    }

    /// Questions nobody answered lapse as "no", but not while he is on a call.
    pub fn expire_questions(&self, st: &mut State) {
        let now = self.shared.now();
        if self.voice.call_until().is_some() {
            st.in_call = true;
            return;
        }
        if std::mem::take(&mut st.in_call) {
            for question in &st.questions {
                question.restart(now);
            }
        }
        self.live_guess(st);
        let lapse_s = self.shared.config.talk.yesno_lapse_s;
        let (lapsed, open) = std::mem::take(&mut st.questions)
            .into_iter()
            .partition(|q| now > q.lapse_at(lapse_s));
        st.questions = open;
        let lapsed: Vec<Arc<Question>> = lapsed;
        for question in lapsed {
            question.close();
            log("yes/no question lapsed (no)");
            if question.asker == Asker::Approval {
                self.deliver_approval(st, &question, false, true);
            }
        }
        self.announce_head(st);
    }

    /// A question of a stopped request is over; an approval is denied in silence.
    pub fn close_question(&self, st: &mut State, question: &Arc<Question>) {
        st.questions.retain(|q| !Arc::ptr_eq(q, question));
        let waited = st
            .pending_yes
            .take_if(|p| Arc::ptr_eq(&p.question, question));
        if let Some(token) = waited.and_then(|p| p.pend) {
            token.release();
        }
        question.close();
        if question.asker == Asker::Approval && question.post() {
            let run = question.run.clone();
            st.later(move |relay| {
                if let Err(e) = relay.gateway.approve(&run, false) {
                    log(&format!("approval deny failed: {}", e.kind));
                }
                Ok(())
            });
        }
    }

    /// Yes or no when a session without her name answers a question of her own in time.
    fn confirm_answer(&self, st: &State, req: &Req) -> Option<Answer> {
        let waiting = st.pending_yes.as_ref().map(|p| &p.question);
        let question = waiting.or(st.questions.first())?;
        let answer = spoken_answer(self, &req.text)?;
        let heard = question.spoken_at()?;
        let fits = req.words() <= ANSWER_WORDS
            && question.asker == Asker::Confirm
            && self.shared.now() - heard <= WINDOW_S;
        fits.then_some(answer)
    }

    /// Whether an armed "yes" is dropped because only the owner is answered. Asked before the
    /// lock: the scorer may be slow.
    pub fn armed_yes_rejected(&self, req: &Req) -> bool {
        if req.origin != Origin::Armed || !self.shared.gate.owner_only() {
            return false;
        }
        let mut approves = false;
        self.under_lock(|st| approves = self.confirm_answer(st, req) == Some(Answer::Yes));
        approves && self.shared.gate.owner_rejects(req, "armed approval")
    }

    /// Whether an armed session answered a question of her own. An approval of Hermes's takes her
    /// name: this may be the TV.
    pub fn armed_answers(&self, st: &mut State, req: &Req) -> bool {
        if let Some(answer) = self.guess_answer(st, req) {
            self.settle_guess(st, req, answer);
            return true;
        }
        let Some(answer) = self.confirm_answer(st, req) else {
            return false;
        };
        self.post_you(req, Room::Notes);
        if st.pending_yes.is_some() {
            self.settle_pending(st, Some(answer));
        } else {
            self.answer_question(st, answer);
        }
        true
    }

    // ---- "Did you mean ...?" ----

    /// Put a guess to him; the mic is armed once it is said.
    pub fn ask_guess(&self, req: &Req, guess: &str) {
        let why = match self.overtaken(req) {
            Some("a newer session arrived") => "a newer session arrived, nothing asked",
            Some(why) => why,
            None => "",
        };
        if !why.is_empty() {
            log(&format!("ask: {why}"));
            return req.release();
        }
        let prompt = format!("Did you mean {guess}?");
        let now = self.shared.now();
        let question = Question::new(Asker::Guess, "", "", prompt.clone(), now);
        let found = self.shared.matcher.reference_intent(guess);
        let music = self.music_state(); // as it is now, not when he answers
        self.under_lock(|st| {
            let past = self.remember(st, &req.text, &prompt, (false, false, None));
            st.guess = Some(Guess {
                question: Arc::clone(&question),
                words: guess.to_string(),
                intent: found.map(|i| i.name.to_string()).unwrap_or_default(),
                req: req.clone(),
                music,
                past,
                checked: None,
            });
        });
        let heard = format!("You: heard: {} -> asked: {guess}", req.text);
        self.voice.post_with(&heard, req.recording(), Room::Notes);
        self.voice
            .post_spoken(&format!("Iris: {prompt}"), &prompt, Room::Notes);
        let owner = Owner::local(&self.shared, req, Some(self.shared.mono()));
        self.voice
            .say(Item::new(prompt, 0, Some(question), Some(owner)));
        let words = guess.split_whitespace().count();
        log(&format!("ask: put a guess of {words} words"));
    }

    /// The guess is over: the history says how, the repairs store too.
    fn end_guess(&self, st: &mut State, guess: &Guess, outcome: &str, ended: Ended) {
        guess.question.close();
        if !outcome.is_empty() {
            let reply = format!("{} ({outcome})", guess.question.prompt);
            st.amend(guess.past, &reply);
        }
        let repair = Repair {
            how: "ask",
            understood: guess.words.clone(),
            intent: guess.intent.clone(),
            label: label_text_of(&guess.req.text, &guess.words),
        };
        self.on_done(&guess.req, repair, guess.music)(ended);
    }

    pub fn drop_guess(&self, st: &mut State, why: &str, outcome: &str) {
        if let Some(guess) = st.guess.take() {
            self.end_guess(st, &guess, outcome, Ended::NoAnswer);
            log(&format!("ask: dropped ({why})"));
        }
    }

    /// Whether the guess can be answered now. One whose time ran out is dropped in silence.
    fn live_guess(&self, st: &mut State) -> bool {
        let Some(guess) = &st.guess else {
            return false;
        };
        let now = self.shared.now();
        let ttl = self.shared.config.talk.ask_ttl_s;
        let over = match guess.question.spoken_at() {
            None if now - guess.question.asked_at > ttl + HOLD_S => "never spoken",
            None => return false,
            Some(at) if now - at > ttl => "timed out",
            Some(_) => return true,
        };
        self.drop_guess(st, over, "no answer");
        false
    }

    /// When another question that a yes could answer was asked.
    fn other_asked_at(&self, st: &State) -> Option<f64> {
        let waiting = st.pending_yes.as_ref().map(|p| &p.question);
        let question = waiting.or(st.questions.first())?;
        question.spoken_at().map(|_| question.asked_at)
    }

    /// His answer to the guess in `req`. With another question open, the one asked last owns a
    /// short yes or no; a guess he has not heard yet owns none.
    fn guess_answer(&self, st: &mut State, req: &Req) -> Option<Answer> {
        if st.guess.is_none() || req.words() > ANSWER_WORDS {
            return None;
        }
        let answer = spoken_answer(self, &req.text)?;
        let live = self.live_guess(st);
        let asked_at = st.guess.as_ref().map(|g| g.question.asked_at);
        if let Some(other) = self.other_asked_at(st) {
            if !live {
                self.drop_guess(st, "answer to an older question", "not answered");
                return None;
            }
            if asked_at.is_some_and(|at| other > at) {
                return None;
            }
        }
        live.then_some(answer)
    }

    /// Before the lock: when `req` is a yes to the guess, whose voice it is and what the guess
    /// would run. Both may take a moment.
    pub fn prepare_guess(&self, req: &Req) {
        if req.origin == Origin::Heard {
            return;
        }
        let mut wanted = None;
        self.under_lock(|st| {
            if self.guess_answer(st, req) == Some(Answer::Yes) {
                wanted = st.guess.as_ref().map(|g| (g.words.clone(), g.req.origin));
            }
        });
        let Some((words, origin)) = wanted else {
            return;
        };
        let run = self.shared.gate.his_voice(req).then(|| {
            let mut run = Req::new(words, origin, self.shared.now());
            run.posted = true;
            run.confirmed = true;
            run.plan = Some(Arc::new(self.resolve_local(&run)));
            run
        });
        self.under_lock(|st| {
            if let Some(guess) = &mut st.guess {
                guess.checked = Some((req.at, run));
            }
        });
    }

    /// He answered the guess: a yes in his voice runs it, anything else ends it.
    fn settle_guess(&self, st: &mut State, req: &Req, answer: Answer) {
        let Some(mut guess) = st.guess.take() else {
            return;
        };
        self.post_you(req, Room::Notes);
        req.release();
        if answer == Answer::No {
            self.end_guess(st, &guess, "answered no", Ended::Refused);
            return log("ask: no");
        }
        let checked = guess.checked.take().filter(|(at, _)| *at == req.at);
        let Some(mut run) = checked.and_then(|(_, run)| run) else {
            self.end_guess(st, &guess, "not confirmed", Ended::Refused);
            return log("ask: yes not verified as his voice, dropped");
        };
        self.end_guess(st, &guess, "", Ended::Confirmed);
        log("ask: yes, running the guess");
        run.pend = Some(self.shared.pending.claim(self.shared.now()));
        st.flight(&run);
        self.new_input(st, run);
    }

    /// A wake or follow session while a guess is open: true when it was only his yes or no.
    /// Anything else takes its place.
    pub fn answers_guess(&self, st: &mut State, req: &Req) -> bool {
        if !self.live_guess(st) {
            return false;
        }
        if let Some(answer) = self.guess_answer(st, req) {
            self.settle_guess(st, req, answer);
            return true;
        }
        // a short yes or no for a question asked later leaves the guess standing
        let asked_at = st.guess.as_ref().map(|g| g.question.asked_at);
        let outranked = req.words() <= ANSWER_WORDS
            && spoken_answer(self, &req.text).is_some()
            && self.other_asked_at(st) > asked_at;
        if !outranked {
            self.drop_guess(st, "superseded", "not answered");
        }
        false
    }

    // ---- a garbled request the context explains ----

    /// Why nothing may be done for `req` any more: he stopped it, or said something new.
    fn overtaken(&self, req: &Req) -> Option<&'static str> {
        if req.cancelled() {
            return Some("the request was stopped");
        }
        let mut latest = 0.0;
        self.under_lock(|st| latest = st.latest_at);
        (latest > req.at).then_some("a newer session arrived")
    }

    /// Tells the repairs store once how a repaired request ended.
    pub fn on_done(&self, req: &Req, repair: Repair, music: Music) -> OnDone {
        let shared = Arc::clone(&self.shared);
        let req = Req {
            on_done: None,
            ..req.clone()
        };
        let told = std::sync::atomic::AtomicBool::new(false);
        Arc::new(move |ended| {
            if told.swap(true, std::sync::atomic::Ordering::SeqCst) {
                return;
            }
            let (gate, asked) = (Arc::clone(&shared), req.clone());
            let voice = Box::new(move || gate.gate.verdict(&asked));
            let score = shared.gate.score_of(&req);
            shared
                .repairs
                .note(&req, &repair, ended, music, score, voice);
        })
    }

    /// The fast tier would ask about a transport or volume command while music plays: in his
    /// voice it is run at once. True when it was dealt with.
    pub fn act_directly(&self, req: &Req, guess: &str) -> bool {
        if self.overtaken(req).is_some() {
            return false; // ask_guess says so
        }
        let direct = |i: &Intent| {
            iris_intents::HEARD_OK.contains(&i.name)
                && i.name != "unmute"
                && (!VALUED.contains(&i.name) || values_grounded(&req.text, i))
        };
        let found = self.shared.matcher.reference_intent(guess).filter(direct);
        let Some(intent) = found else {
            return false;
        };
        let music = self.music_state();
        if music != Music::Playing || !self.shared.gate.his_voice(req) {
            return false;
        }
        if let Some(why) = self.overtaken(req) {
            log(&format!(
                "ask: {why} while the voice was scored, nothing done"
            ));
            req.release();
            return true;
        }
        log(&format!(
            "ask: acted directly (music playing): {}",
            intent.name
        ));
        self.run_acted(req, guess, intent, "acted", music);
        true
    }

    /// Run `intent` for the garbled `req` that `request` stands for.
    fn run_acted(&self, req: &Req, request: &str, intent: Intent, how: &'static str, music: Music) {
        let heard = format!("You: heard: {} -> did: {request}", req.text);
        self.voice.post_with(&heard, req.recording(), Room::Notes);
        let repair = Repair {
            how,
            understood: request.to_string(),
            intent: intent.name.to_string(),
            label: label_text_of(&req.text, request),
        };
        let mut req = Req {
            posted: true,
            acted: request.to_string(),
            ..req.clone()
        };
        req.on_done = Some(self.on_done(&req, repair, music));
        self.dispatch(intent, req, self.shared.mono());
    }

    /// The command a `=> do` runs: a usual one, and a play command only for something the
    /// conversation or the player already named.
    fn do_intent(&self, request: &str) -> Option<Intent> {
        let found = self.matched_intent(request, Origin::Wake)?;
        let usual = iris_intents::is_reference(found.name) || is_repair_local(found.name);
        if !usual || found.name == "unmute" {
            return None;
        }
        if ["play_music", "play_named", "play_artist"].contains(&found.name) {
            let context = self.conversation();
            let held = plain_words(&context);
            let query = plain_words(found.arg("q").unwrap_or(""));
            let known = if query.is_empty() {
                context.contains("music:")
            } else {
                query.iter().all(|w| held.contains(w))
            };
            if !known {
                log(&format!(
                    "do: {} not grounded in the conversation",
                    found.name
                ));
                return None;
            }
        }
        Some(found)
    }

    /// The recent conversation and the player's line in lower case.
    fn conversation(&self) -> String {
        let mut said = String::new();
        self.under_lock(|st| {
            for e in st.recent(self.shared.now(), true) {
                said.push_str(&format!("{} {} ", e.said, e.reply));
            }
        });
        format!("{said}{}", self.music_line()).to_lowercase()
    }

    /// The fast tier read `req` as garbled but clear from the context. In his voice it runs;
    /// otherwise she asks, drops a follow-up, or hands Hermes the words as heard. A "do" never
    /// stands in for his answer to a question.
    pub fn act_on_do(&self, req: Req, request: &str) {
        let moot = |req: &Req| {
            let why = self.overtaken(req);
            if let Some(why) = why {
                log(&format!("do: {why}, nothing done"));
                self.stop_held(req);
                req.release();
            }
            why.is_some()
        };
        if moot(&req) {
            return;
        }
        let mut open = false;
        self.under_lock(|st| {
            open = !st.questions.is_empty() || st.pending_yes.is_some() || st.guess.is_some();
        });
        let blocked = if open {
            Some("a question is open")
        } else {
            spoken_answer(self, request).map(|_| "it reads as a yes or no")
        };
        if let Some(why) = blocked {
            log(&format!("do: refused ({why}), his words go to Hermes"));
            return self.hand_raw(req);
        }
        let (his, _) = self.shared.gate.verdict(&req);
        if moot(&req) {
            return; // the scorer took time
        }
        if his != Some(true) {
            return self.do_unverified(req, request, his);
        }
        let music = self.music_state();
        let Some(intent) = self.do_intent(request) else {
            log("do: handed to Hermes");
            return self.hand_do(req, request, music);
        };
        if VALUED.contains(&intent.name) && !values_grounded(&req.text, &intent) {
            log(&format!(
                "do: {} holds a value he did not say, asked instead",
                intent.name
            ));
            self.stop_held(&req);
            return self.ask_guess(&req, request);
        }
        log(&format!("do: acted ({})", intent.name));
        let spec = self.stop_held(&req).then_some(Spec::Stopped);
        self.run_acted(&Req { spec, ..req }, request, intent, "do", music);
    }

    /// A "do" whose recording is not known to be his voice.
    fn do_unverified(&self, req: Req, request: &str, his: Option<bool>) {
        if his.is_none() {
            log("do: no answer from the voice scorer, his words go to Hermes");
            return self.hand_raw(req);
        }
        if req.origin == Origin::Follow {
            log("do: follow not verified as his voice, dropped");
            self.stop_held(&req);
            req.discard_audio();
            return req.release();
        }
        let guess = crate::header::guess_words(request);
        if self.shared.matcher.reference_intent(&guess).is_some() {
            log("do: not verified as his voice, asked instead");
            self.stop_held(&req);
            return self.ask_guess(&req, &guess);
        }
        log("do: not verified as his voice, his words go to Hermes");
        self.hand_raw(req);
    }

    /// Hermes gets his words as heard: the held run has them.
    fn hand_raw(&self, mut req: Req) {
        if req.route.is_empty() {
            req.route = "hermes";
        }
        let adopted = Req {
            spec: Some(Spec::Adopted),
            route: "hermes",
            ..req.clone()
        };
        if req.held.is_none() || !self.adopt_held(&adopted) {
            self.hand_to_hermes(req, None, None);
        }
    }

    /// Hermes gets the request as understood, when that is a close repair of his words.
    fn hand_do(&self, mut req: Req, request: &str, music: Music) {
        let matcher = &self.shared.matcher;
        let Some(text) = repaired_text(matcher, &req.text, request, req.origin, None) else {
            log("do: not a close repair of his words, his words go to Hermes");
            return self.hand_raw(req);
        };
        let heard = format!("You: heard: {} -> did: {request}", req.text);
        self.voice.post_with(&heard, req.recording(), Room::Notes);
        req.posted = true;
        let repair = Repair {
            how: "do",
            understood: request.to_string(),
            intent: "hermes".to_string(),
            label: String::new(),
        };
        req.on_done = Some(self.on_done(&req, repair, music));
        if only_drops(&req.text, request) {
            return self.hand_raw(req);
        }
        if self.stop_held(&req) {
            req.spec = Some(Spec::Restarted);
        }
        req.route = "hermes";
        self.hand_to_hermes(req, Some(text), None);
    }

    /// One short question for a garbled follow-up while the lamp, the music or a timer is the
    /// subject, instead of a run Hermes would ignore.
    pub fn ask_again(&self, req: &Req) -> bool {
        let subject = self.focus.active().map(|(subject, _)| subject);
        let found = subject.and_then(|s| iris_intents::short_unmatched(&req.text, s));
        let Some(question) = found else {
            return false;
        };
        log("focus: asked again");
        let (req, started) = (req.clone(), self.shared.mono());
        self.aside("local", move |relay| {
            relay.finish_local(&req, &Reply::Say(question.to_string()), Some(started));
        });
        true
    }

    /// The local command `found` ran on words read through an alias: the store hears of it.
    pub fn alias_done(&self, req: &Req, found: &LocalCommand, name: &str) -> OnDone {
        let repair = Repair {
            how: "alias",
            understood: found.rewritten.clone(),
            intent: name.to_string(),
            label: found.rewritten.clone(),
        };
        self.on_done(req, repair, found.music)
    }
}

fn kind_of(question: &Question) -> &'static str {
    match question.asker {
        Asker::Approval => "approval",
        Asker::Confirm => "confirm",
        Asker::Guess => "guess",
    }
}
