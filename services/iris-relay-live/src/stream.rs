//! Who a queued piece of speech belongs to, and a reply that is spoken while it streams in.

use std::sync::{Arc, Mutex};

use iris_core::text::trim;

use crate::clock::{lock, log};
use crate::files;
use crate::request::{Question, Req, Token};
use crate::shared::Shared;
use crate::text::{clip, cut_point, split_sentences, unspoken, without_question_tail};
use crate::voice::{Item, Room, Voice};
use crate::work::{is_header_line, is_work_reply, without_headers};

/// Whose words an item is.
#[derive(Clone)]
pub enum Owner {
    /// A piece of a model's reply.
    Reply(Arc<ReplyStream>),
    /// The one line said while Hermes works.
    Bridge(Arc<BridgeMark>),
    /// A reply of one item: a local answer, an announcement, a timer.
    Mark(Arc<Mark>),
}

/// A reply of one item.
pub struct Mark {
    shared: Arc<Shared>,
    pend: Option<Token>,
    /// When the command was recognised (steady seconds) and the tags of its latency line.
    timed: Option<(f64, String)>,
}

impl Owner {
    /// The owner of a line that opens the follow window once said; the claim `pend` is released
    /// when it is over.
    pub fn plain(shared: &Arc<Shared>, pend: Option<Token>) -> Owner {
        Owner::Mark(Arc::new(Mark {
            shared: Arc::clone(shared),
            pend,
            timed: None,
        }))
    }

    /// The owner of a local reply to `req`, recognised at `started`, with a latency line.
    pub fn local(shared: &Arc<Shared>, req: &Req, started: Option<f64>) -> Owner {
        Owner::Mark(Arc::new(Mark {
            shared: Arc::clone(shared),
            pend: req.pend.clone(),
            timed: started.map(|at| (at, req.latency_tags(Some("local")))),
        }))
    }

    pub fn token(&self) -> Option<Token> {
        match self {
            Owner::Reply(stream) => stream.pend.clone(),
            Owner::Bridge(bridge) => bridge.stream.pend.clone(),
            Owner::Mark(mark) => mark.pend.clone(),
        }
    }

    pub fn same(&self, other: &Owner) -> bool {
        match (self, other) {
            (Owner::Reply(a), Owner::Reply(b)) => Arc::ptr_eq(a, b),
            (Owner::Bridge(a), Owner::Bridge(b)) => Arc::ptr_eq(a, b),
            (Owner::Mark(a), Owner::Mark(b)) => Arc::ptr_eq(a, b),
            _ => false,
        }
    }

    /// Whether the rest of it must not be said.
    pub fn is_cut(&self) -> bool {
        match self {
            Owner::Reply(stream) => stream.is_cut(),
            Owner::Bridge(bridge) => bridge.is_stale(),
            Owner::Mark(_) => false,
        }
    }

    /// Its sound starts; synthesis took `synth_s`.
    pub fn on_audio(&self, synth_s: f64) {
        match self {
            Owner::Reply(stream) => stream.on_audio(synth_s),
            Owner::Bridge(bridge) => *lock(&bridge.played) = true,
            Owner::Mark(mark) => {
                if let Some((started, tags)) = &mark.timed {
                    let took = mark.shared.mono() - started;
                    log(&format!("latency: local first_audio={took:.2} {tags}"));
                }
            }
        }
    }

    /// He talked over it.
    pub fn barged(&self) {
        if let Owner::Reply(stream) = self {
            stream.barged();
        }
    }

    /// The reply was cut off: the request it answers is over now, however long its run goes on.
    pub fn cut_off(&self) {
        if let (Owner::Reply(_) | Owner::Mark(_), Some(token)) = (self, self.token()) {
            token.release();
        }
    }

    /// The speaker is done with one of its items.
    pub fn spoken(&self, asked: bool) {
        match self {
            Owner::Reply(stream) => stream.spoken(asked),
            Owner::Bridge(bridge) => {
                if !asked && !bridge.is_stale() {
                    files::signal(&bridge.stream.shared().config.files.follow);
                }
            }
            Owner::Mark(mark) => {
                if !asked {
                    files::signal(&mark.shared.config.files.follow);
                }
                if let Some(token) = &mark.pend {
                    token.release();
                }
            }
        }
    }
}

/// The bridge line of a run in the speaker's queue. It is stale once the reply has begun.
pub struct BridgeMark {
    stream: Arc<ReplyStream>,
    played: Mutex<bool>,
}

impl BridgeMark {
    pub fn new(stream: Arc<ReplyStream>) -> Arc<BridgeMark> {
        Arc::new(BridgeMark {
            stream,
            played: Mutex::new(false),
        })
    }

    /// Whether its sound started: she has spoken for the request then.
    pub fn played(&self) -> bool {
        *lock(&self.played)
    }

    fn is_stale(&self) -> bool {
        let state = lock(&self.stream.state);
        state.handed > 0 || state.cut || state.done || self.stream.is_late(&state)
    }
}

/// Seconds from the request to each stage of its answer.
#[derive(Clone, Copy, Debug, Default)]
struct Marks {
    first_text: Option<f64>,
    first_audio: Option<f64>,
    synth: Option<f64>,
    run: Option<f64>,
    logged: bool,
}

#[derive(Default)]
struct State {
    /// Text received and not handed over yet.
    buf: String,
    /// Everything received, headers included.
    raw: String,
    /// The pieces handed to the speaker, and the whole sentences among them.
    said: Vec<String>,
    sentences: usize,
    /// Items given to the speaker and items it is done with.
    handed: usize,
    played: usize,
    done: bool,
    capped: bool,
    cut: bool,
    asked: bool,
    followed: bool,
    work: bool,
    /// The request was a follow-up.
    follow: bool,
    /// The question it ended in, and whether that still reopens the window.
    question: String,
    asked_on: bool,
    /// The post that waits while the reply is held.
    deferred: Option<(String, Room)>,
    /// Its text went to the room as "Iris (held): ...".
    held_posted: bool,
    marks: Marks,
}

/// What a reply stream needs of its run.
pub struct RunFacts {
    pub seq: u64,
    /// Unix seconds at which the request arrived.
    pub t0: f64,
    /// The end of its latency line.
    pub tags: String,
    pub pend: Option<Token>,
    /// His words, the fast tier's repair of them and the Hermes session: what may mark it as
    /// work.
    pub text: String,
    pub repair: String,
    pub session: String,
}

/// Marks a run as speaking, so a later reply does not cut into it.
pub type Touch = Box<dyn Fn() + Send + Sync>;

/// One model reply, spoken while it streams in: each sentence as soon as it is complete, at most
/// three, and when it ends only what was not said. Held back until the end: a start that may be
/// `[IGNORE]`, and a closing "Yes or no?".
pub struct ReplyStream {
    voice: Arc<Voice>,
    shared: Arc<Shared>,
    touch: Touch,
    facts: RunFacts,
    pub pend: Option<Token>,
    state: Mutex<State>,
}

/// Text is held until this much is in.
const MIN_CHARS: usize = 12;
/// Sentences of a reply that are read out.
pub const MAX_SENTENCES: usize = 3;

impl ReplyStream {
    pub fn new(
        voice: &Arc<Voice>,
        shared: &Arc<Shared>,
        touch: Touch,
        facts: RunFacts,
    ) -> Arc<ReplyStream> {
        Arc::new(ReplyStream {
            voice: Arc::clone(voice),
            shared: Arc::clone(shared),
            touch,
            pend: facts.pend.clone(),
            facts,
            state: Mutex::new(State::default()),
        })
    }

    fn shared(&self) -> &Shared {
        &self.shared
    }

    pub fn is_cut(&self) -> bool {
        lock(&self.state).cut
    }

    /// The request's order number.
    pub fn seq(&self) -> u64 {
        self.facts.seq
    }

    /// Items handed to the speaker so far.
    pub fn handed(&self) -> usize {
        lock(&self.state).handed
    }

    /// Whether any text of the reply has come.
    pub fn has_text(&self) -> bool {
        lock(&self.state).marks.first_text.is_some()
    }

    /// The first text came at `at` (unix seconds), before this stream was made.
    pub fn text_came_at(&self, at: f64) {
        let since = at - self.facts.t0;
        lock(&self.state).marks.first_text.get_or_insert(since);
    }

    /// Whether the request is too old to start speaking.
    pub fn late(&self) -> bool {
        self.is_late(&lock(&self.state))
    }

    fn is_late(&self, state: &State) -> bool {
        let age = self.shared.now() - self.facts.t0;
        state.said.is_empty() && age > self.shared.config.talk.late_speak_s
    }

    /// Whether the reply holds work content, by its header, a work term in his words, the repair,
    /// the reply or `extra`, or the marker of a work tool. Once true it stays true.
    pub fn is_work(&self, reply: Option<&str>, extra: &str) -> bool {
        let raw = {
            let state = lock(&self.state);
            if state.work {
                return true;
            }
            reply.map_or_else(|| state.raw.clone(), str::to_string)
        };
        let facts = &self.facts;
        let marked = self.shared.markers.marked(&facts.session);
        let texts = [facts.text.as_str(), &facts.repair, &raw, extra];
        let work = is_work_reply(&raw) || marked || self.shared.terms.found(&texts);
        lock(&self.state).work |= work;
        work
    }

    /// The run is known to hold work content.
    pub fn mark_work(&self, work: bool) {
        lock(&self.state).work |= work;
    }

    /// The request it answers was a follow-up.
    pub fn mark_follow(&self) {
        lock(&self.state).follow = true;
    }

    /// Where the unspoken rest is, `""` when it is posted nowhere.
    fn notice(&self, reply: Option<&str>) -> &'static str {
        if !self.is_work(reply, "") {
            return "The rest is in the voice notes room.";
        }
        if self.shared.work_room().is_some() {
            "The rest is in the work room."
        } else {
            ""
        }
    }

    // ---- while it streams ----

    /// Streamed text: speak the sentences it completes.
    pub fn feed(self: &Arc<Self>, delta: &str) {
        if delta.is_empty() {
            return;
        }
        {
            let mut state = lock(&self.state);
            let since = self.shared.now() - self.facts.t0;
            state.marks.first_text.get_or_insert(since);
            state.buf.push_str(delta);
            state.raw.push_str(delta);
        }
        self.flush(false);
    }

    /// A tool call starts: the text before it is complete.
    pub fn boundary(self: &Arc<Self>) {
        self.flush(true);
    }

    /// Hand over every piece the pending text holds. One thread feeds a stream, so the pieces
    /// keep their order.
    fn flush(self: &Arc<Self>, last: bool) {
        loop {
            let piece = {
                let mut state = lock(&self.state);
                if state.cut {
                    return;
                }
                next_piece(&mut state, last)
            };
            let Some((piece, whole)) = piece else {
                return;
            };
            self.emit(piece, whole);
        }
    }

    /// Speak one piece, within the limits.
    fn emit(self: &Arc<Self>, piece: String, whole: bool) {
        let over = {
            let mut state = lock(&self.state);
            // Hermes marks its own connection warnings with this sign
            if state.capped || self.is_late(&state) || piece.starts_with('\u{26a0}') {
                return;
            }
            if is_header_line(&piece) {
                return;
            }
            if piece.to_uppercase().contains("[IGNORE") {
                drop(state);
                return self.barged(); // not for her after all
            }
            if !piece.chars().any(char::is_alphanumeric) {
                return;
            }
            state.capped = state.sentences >= MAX_SENTENCES;
            if !state.capped {
                state.said.push(piece.clone());
                state.sentences += usize::from(whole);
            }
            state.capped
        };
        if !over {
            return self.hand(piece, None);
        }
        let notice = self.notice(None);
        if !notice.is_empty() {
            self.hand(notice.to_string(), None);
        }
    }

    /// Give the speaker an item of this reply.
    fn hand(self: &Arc<Self>, text: String, question: Option<Arc<Question>>) {
        lock(&self.state).handed += 1;
        (self.touch)();
        let owner = Some(Owner::Reply(Arc::clone(self)));
        self.voice
            .say(Item::new(text, self.facts.seq, question, owner));
    }

    // ---- when it ends ----

    /// What of the final `reply` is still to be said.
    fn rest(&self, reply: &str) -> String {
        let (said, room) = {
            let state = lock(&self.state);
            let done = trim(reply).trim_end_matches(['.', '!']);
            if state.cut || self.is_late(&state) || is_done_only(reply, done) {
                return String::new();
            }
            let left = MAX_SENTENCES.saturating_sub(state.sentences);
            (state.said.clone(), (!state.capped).then_some(left))
        };
        let text = unspoken(&without_headers(reply), &said);
        let (body, _) = without_question_tail(&text);
        let tail = trim(&text[body.len()..]);
        let Some(room) = room else {
            return tail.to_string();
        };
        let sentences = split_sentences(body);
        let body = if sentences.len() <= room {
            body.to_string()
        } else {
            let kept = sentences[..room].join(" ");
            trim(&format!("{kept} {}", self.notice(Some(reply)))).to_string()
        };
        trim(&format!("{body} {tail}")).to_string()
    }

    /// The run ended with `reply`: say the rest and log the latency. `question` is the yes/no
    /// question it puts; one that has to wait its turn takes its tail along.
    pub fn finish(self: &Arc<Self>, reply: &str, question: Option<Arc<Question>>) {
        let ran = self.shared.now() - self.facts.t0;
        lock(&self.state).marks.first_text.get_or_insert(ran);
        let mut text = self.rest(reply);
        let asks = question.is_some();
        let question = question.filter(|q| q.announced());
        if asks && question.is_none() {
            text = without_question_tail(&text).0.to_string();
        }
        if !text.is_empty() || question.is_some() {
            self.hand(text.clone(), question.clone());
        }
        self.ended(&text, question.is_some());
        lock(&self.state).done = true;
        self.follow_up();
        self.settle();
        let ran = self.shared.now() - self.facts.t0;
        lock(&self.state).marks.run.get_or_insert(ran);
        self.report();
    }

    /// The reply is complete, `text` being its last piece: count it as an answered follow-up, and
    /// remember the question it ended in.
    fn ended(&self, text: &str, confirm: bool) {
        let (heard, follow, cut) = {
            let state = lock(&self.state);
            let pieces = state.said.iter().map(String::as_str).chain([text]);
            let pieces: Vec<&str> = pieces.filter(|p| !p.is_empty()).collect();
            (trim(&pieces.join(" ")).to_string(), state.follow, state.cut)
        };
        if heard.is_empty() && !confirm {
            return; // nothing was said: no answer, no question
        }
        if follow {
            self.shared.follow.answered();
        }
        let last = split_sentences(&heard).pop().unwrap_or_default();
        if confirm || cut || !last.ends_with('?') || without_question_tail(&heard).1 {
            return;
        }
        let from = last.chars().count().saturating_sub(200);
        let question = trim(&last[clip(&last, from).len()..]).to_string();
        let asked_on = self.shared.follow.asking();
        let mut state = lock(&self.state);
        state.question = question;
        state.asked_on = asked_on;
    }

    // ---- what the speaker tells it ----

    fn on_audio(&self, synth_s: f64) {
        {
            let mut state = lock(&self.state);
            let since = self.shared.now() - self.facts.t0;
            state.marks.first_audio.get_or_insert(since);
            state.marks.synth.get_or_insert(synth_s);
        }
        self.report();
    }

    fn spoken(&self, asked: bool) {
        {
            let mut state = lock(&self.state);
            state.played += 1;
            state.asked |= asked;
        }
        self.follow_up();
        self.settle();
    }

    /// Nothing more of it is said.
    pub fn barged(&self) {
        {
            let mut state = lock(&self.state);
            state.cut = true;
            state.buf.clear();
        }
        self.settle();
    }

    /// Open the follow window once the whole reply has been spoken: something was said, he did
    /// not cut it and it asked no yes/no question.
    fn follow_up(&self) {
        let (asked_on, question) = {
            let mut state = lock(&self.state);
            let over = state.done && state.handed > 0 && state.played >= state.handed;
            if !over || state.cut || state.asked || state.followed {
                return;
            }
            state.followed = true;
            (state.asked_on, state.question.clone())
        };
        if !(asked_on || self.shared.follow.reopens()) {
            return log("follow window not reopened (follow-ups in a row, see FollowChain)");
        }
        // Before the signal: the listener opens the window on it, and a follow-up heard at once
        // must already find her question.
        if question.is_empty() {
            self.shared.expecting.clear();
        } else {
            self.shared.expecting.set(question);
        }
        files::signal(&self.shared.config.files.follow);
    }

    /// The request is over once nothing more is coming and every item is spoken, or was cut.
    fn settle(&self) {
        let over = {
            let state = lock(&self.state);
            state.done && (state.cut || state.played >= state.handed)
        };
        if let Some(token) = self.pend.as_ref().filter(|_| over) {
            token.release();
        }
    }

    /// Log the latency line, once, when the run is over and its first sound has played (or
    /// nothing was handed to the speaker).
    fn report(&self) {
        let marks = {
            let mut state = lock(&self.state);
            let heard = state.marks.first_audio.is_some() || state.handed == 0;
            if state.marks.run.is_none() || !heard || state.marks.logged {
                return;
            }
            state.marks.logged = true;
            state.marks
        };
        let shown = |v: Option<f64>| v.map_or("-".to_string(), |v| format!("{v:.2}"));
        log(&format!(
            "latency: first_text={} first_audio={} synth={} run={} {}",
            shown(marks.first_text),
            shown(marks.first_audio),
            shown(marks.synth),
            shown(marks.run),
            self.facts.tags
        ));
    }

    // ---- while it is held ----

    /// Its post waits: the reply is held.
    pub fn defer(&self, reply: String, room: Room) {
        lock(&self.state).deferred = Some((reply, room));
    }

    /// Make the post that waited.
    pub fn post_deferred(&self) {
        let deferred = lock(&self.state).deferred.take();
        if let Some((reply, room)) = deferred {
            self.voice
                .post_spoken(&format!("Iris: {reply}"), &reply, room);
        }
    }

    /// Its held text went to the room and stands for the reply's post.
    pub fn held_was_posted(&self) {
        let mut state = lock(&self.state);
        state.held_posted = true;
        state.deferred = None;
    }

    pub fn is_held_posted(&self) -> bool {
        lock(&self.state).held_posted
    }
}

/// A reply of only "Done.": the music changed, which says it.
fn is_done_only(reply: &str, word: &str) -> bool {
    let marks = trim(reply).len() - word.len();
    word.eq_ignore_ascii_case("done") && marks <= 1
}

/// Whether the pending `text` must wait: nothing yet, too short, or maybe `[IGNORE]`.
fn holding(state: &State, text: &str, last: bool) -> bool {
    let head = trim(text).to_uppercase();
    if head.is_empty() {
        return true;
    }
    if state.said.is_empty() && ("[IGNORE]".starts_with(&head) || head.starts_with("[IGNORE")) {
        return true;
    }
    head.chars().count() < MIN_CHARS && !last
}

/// Cut the next piece off the pending text, and whether it is a whole sentence.
fn next_piece(state: &mut State, last: bool) -> Option<(String, bool)> {
    let text = state.buf.trim_start().to_string();
    if holding(state, &text, last) {
        return None;
    }
    let (end, whole) = cut_point(&text, last)?;
    if without_question_tail(&text[..end]).1 {
        return None; // the question goes out with the last piece
    }
    state.buf = text[end..].to_string();
    Some((trim(&text[..end]).to_string(), whole))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::effects::fake::{fakes, Fakes};
    use iris_core::scratch::Scratch;
    use iris_intents::LearnedAliases;

    struct Desk {
        dir: Scratch,
        fakes: Fakes,
        shared: Arc<Shared>,
        voice: Arc<Voice>,
    }

    /// A voice whose threads run, over the fakes.
    fn desk() -> Desk {
        let dir = Scratch::new("stream").expect("scratch");
        let config = crate::config::tests::config(&dir, &[]);
        std::fs::create_dir_all(&config.files.spool).expect("spool");
        std::fs::create_dir_all(&config.files.data).expect("data");
        std::fs::write(&config.files.notes_room, "!n\n").expect("room");
        let fakes = fakes();
        let shared = Shared::new(config, fakes.effects.clone(), LearnedAliases::none());
        let voice = Voice::new(Arc::clone(&shared));
        voice.start(std::sync::Weak::<Quiet>::new());
        Desk {
            dir,
            fakes,
            shared,
            voice,
        }
    }

    struct Quiet;
    impl crate::voice::Desk for Quiet {
        fn active(&self) -> Vec<(u64, f64)> {
            Vec::new()
        }
        fn on_barge(&self, _: crate::voice::Barge, _: Option<&Item>) -> bool {
            false
        }
    }

    impl Desk {
        fn stream(&self, t0: f64) -> Arc<ReplyStream> {
            let facts = RunFacts {
                seq: 1,
                t0,
                tags: "path=hermes".into(),
                pend: Some(self.shared.pending.claim(t0)),
                text: "words".into(),
                repair: String::new(),
                session: "s".into(),
            };
            ReplyStream::new(&self.voice, &self.shared, Box::new(|| {}), facts)
        }

        fn wait(&self, what: impl Fn() -> bool) {
            for _ in 0..500 {
                if what() {
                    return;
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            panic!("did not happen: {:?}", self.fakes.world.seen(""));
        }

        fn follow_opened(&self) -> bool {
            self.shared.config.files.follow.exists()
        }
    }

    #[test]
    fn a_reply_is_spoken_sentence_by_sentence_and_the_rest_once() {
        let d = desk();
        let s = d.stream(1000.0);
        s.feed("The build is gre");
        s.feed("en. Nothing fai");
        assert_eq!(s.handed(), 1);
        s.finish("The build is green. Nothing failed.", None);
        d.wait(|| d.follow_opened());
        assert_eq!(
            d.fakes.world.seen("say"),
            ["The build is green.", "Nothing failed."]
        );
        assert!(s.pend.as_ref().is_some_and(|t| t.closed()));
        assert!(!d.shared.config.files.pending.exists());
        assert!(d.dir.path().exists());
    }

    #[test]
    fn an_ignore_is_never_started_and_a_question_waits_for_the_end() {
        let d = desk();
        let s = d.stream(1000.0);
        for part in ["[IG", "NORE] it was the TV talking."] {
            s.feed(part);
        }
        assert_eq!(s.handed(), 0);
        let s = d.stream(1000.0);
        s.feed("[IGN");
        s.boundary(); // a tool starts in the middle of it
        assert_eq!(s.handed(), 0);
        let s = d.stream(1000.0);
        s.feed("I would delete the branch. Yes or no? ");
        assert_eq!(s.handed(), 1);
        let q = Question::new(crate::request::Asker::Confirm, "r", "s", "?".into(), 1000.0);
        q.announce();
        s.finish(
            "I would delete the branch. Yes or no?",
            Some(Arc::clone(&q)),
        );
        d.wait(|| q.spoken_at().is_some());
        d.wait(|| s.pend.as_ref().is_some_and(|t| t.closed()));
        assert!(d.shared.config.files.arm.exists() && !d.follow_opened());
    }

    #[test]
    fn a_long_reply_says_where_the_rest_is_and_a_late_one_says_nothing() {
        let d = desk();
        let s = d.stream(1000.0);
        s.feed(
            "Number one is here. Number two is here. Number three is here. Number four is here. ",
        );
        s.finish(
            "Number one is here. Number two is here. Number three is here. Number four is here.",
            None,
        );
        d.wait(|| d.follow_opened());
        let said = d.fakes.world.seen("say");
        assert_eq!(said.len(), 4);
        assert_eq!(said[3], "The rest is in the voice notes room.");
        let late = d.stream(800.0);
        late.finish("Too late now.", None);
        assert_eq!(late.handed(), 0);
        let done = d.stream(1000.0);
        done.finish("Done.", None);
        assert_eq!(done.handed(), 0);
    }

    #[test]
    fn a_question_makes_the_next_words_an_answer_and_talking_over_her_ends_it() {
        let d = desk();
        let s = d.stream(1000.0);
        s.finish("It is open. Shall I read it out?", None);
        d.wait(|| !d.shared.expecting.fresh().is_empty());
        assert_eq!(d.shared.expecting.fresh(), "Shall I read it out?");
        let s = d.stream(1000.0);
        s.feed("The first sentence stands. ");
        s.barged();
        s.finish("The first sentence stands. The second does not.", None);
        assert_eq!(s.handed(), 1);
        assert!(s.pend.as_ref().is_some_and(|t| t.closed()));
    }
}
