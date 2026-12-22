//! Everything that makes sound or writes to the room.
//!
//! Replies are spoken one at a time by one thread, in request order, local ones (order 0) right
//! away. A second thread makes the audio of what is queued while the item before it plays, and a
//! third posts. A reply can be cut (he talked over it), held (he said wait) or cancelled (he said
//! stop). In call mode nothing is said: it is kept for the end of the call.
//!
//! Locks: `call` before `line`. Nothing is called on an item's owner or on the relay while `line`
//! is held.

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Condvar, Mutex, OnceLock, PoisonError, Weak};
use std::time::Duration;

use iris_core::text::trim;
use iris_spool::{read_call, Call, CallOff};

use crate::clock::{lock, log, spawn, strftime};
use crate::effects::Ran;
use crate::fault::{io_kind, Fault, Outcome};
use crate::files;
use crate::request::{Question, Token, HOLD_S};
use crate::shared::Shared;
use crate::stream::Owner;
use crate::text::speech_text;

/// Which room a post goes to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Room {
    Notes,
    /// The work room, or nowhere when there is none.
    Work,
}

/// What a `.barge` said.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Barge {
    /// He talked over her.
    Name,
    Hold,
    Stop,
}

/// What the voice asks of the relay.
pub trait Desk: Send + Sync {
    /// The order number of every run in progress and when it started or last spoke.
    fn active(&self) -> Vec<(u64, f64)>;
    /// A `.barge` arrived while she was speaking `playing`. True when the requests in flight
    /// were stopped or held.
    fn on_barge(&self, kind: Barge, playing: Option<&Item>) -> bool;
}

/// The audio of an item, made ahead of its turn.
#[derive(Default)]
pub struct Clip {
    state: Mutex<Made>,
    ready: Condvar,
}

#[derive(Default)]
struct Made {
    wav: Option<PathBuf>,
    synth_s: f64,
    ready: bool,
    /// The item went elsewhere: the audio is not wanted.
    dropped: bool,
}

/// One piece of speech.
#[derive(Clone)]
pub struct Item {
    /// The request's order number, 0 to be said now.
    pub seq: u64,
    pub text: String,
    pub question: Option<Arc<Question>>,
    pub owner: Option<Owner>,
    clip: Option<Arc<Clip>>,
}

impl Item {
    pub fn new(
        text: impl Into<String>,
        seq: u64,
        question: Option<Arc<Question>>,
        owner: Option<Owner>,
    ) -> Item {
        Item {
            seq,
            text: text.into(),
            question,
            owner,
            clip: None,
        }
    }

    /// The request this item belongs to; a timer or an announcement belongs to none.
    pub fn token(&self) -> Option<Token> {
        self.owner.as_ref().and_then(Owner::token)
    }

    fn belongs_to(&self, tokens: &HashSet<Token>) -> bool {
        self.token().is_some_and(|t| tokens.contains(&t))
    }

    fn question_closed(&self) -> bool {
        self.question.as_ref().is_some_and(|q| q.closed())
    }

    /// Throw away its audio, made or still to come.
    fn discard(&self) {
        if let Some(clip) = &self.clip {
            let mut made = lock(&clip.state);
            made.dropped = true;
            if let Some(wav) = made.wav.take() {
                let _ = std::fs::remove_file(wav);
            }
        }
    }
}

struct Post {
    text: String,
    media: Option<PathBuf>,
    room: Room,
    /// The same text is said aloud.
    spoken: bool,
}

#[derive(Default)]
struct Line {
    queue: Vec<Item>,
    /// The posts that stand for text that is also said, and when they were made.
    covered: VecDeque<(f64, String)>,
    /// The held requests and when each was held (steady seconds).
    paused: HashMap<Token, f64>,
    /// What the held requests were about to say.
    held: Vec<Item>,
    playing: Option<Item>,
    /// The item cut for a hold does not count as spoken.
    skip_spoken: bool,
    barge_at: f64,
}

/// The speaker, the poster and call mode.
pub struct Voice {
    shared: Arc<Shared>,
    desk: OnceLock<Weak<dyn Desk>>,
    line: Mutex<Line>,
    changed: Condvar,
    /// What is held during a call, oldest first.
    call: Mutex<Vec<Item>>,
    /// Held while sound is made: never two at once.
    speech: Mutex<()>,
    silenced: AtomicBool,
    wavs: AtomicU64,
    ahead: Mutex<Option<Sender<Item>>>,
    posts: Mutex<Option<Sender<Post>>>,
}

/// Said before what was held during a call.
const CALL_LEAD: &str = "While you were on the call:";
/// Items held during a call.
const CALL_HOLD_MAX: usize = 10;
const MUTED_NOTE: &str = "(speaker muted) ";
/// How long a post stands for the text it was made with.
const COVER_S: f64 = 600.0;
/// The longest a clip may play.
const CLIP_S: f64 = 300.0;
/// How often playback looks for a `.barge`.
const PLAY_POLL: Duration = Duration::from_millis(25);
/// How often a held-back reply looks whether its turn has come.
const TURN_POLL: Duration = Duration::from_millis(300);

impl Voice {
    pub fn new(shared: Arc<Shared>) -> Arc<Voice> {
        Arc::new(Voice {
            shared,
            desk: OnceLock::new(),
            line: Mutex::new(Line::default()),
            changed: Condvar::new(),
            call: Mutex::new(Vec::new()),
            speech: Mutex::new(()),
            silenced: AtomicBool::new(false),
            wavs: AtomicU64::new(1),
            ahead: Mutex::new(None),
            posts: Mutex::new(None),
        })
    }

    /// Start the threads, for the relay `desk`.
    pub fn start(self: &Arc<Self>, desk: Weak<dyn Desk>) {
        let _ = self.desk.set(desk);
        let (ahead, to_make) = channel();
        let (posts, to_post) = channel();
        *lock(&self.ahead) = Some(ahead);
        *lock(&self.posts) = Some(posts);
        let (a, b, c) = (Arc::clone(self), Arc::clone(self), Arc::clone(self));
        spawn("poster", move || a.post_all(&to_post));
        spawn("synthesis", move || b.make_all(&to_make));
        spawn("speaker", move || loop {
            crate::clock::guarded("speaker", || c.turn());
        });
    }

    fn desk(&self) -> Option<Arc<dyn Desk>> {
        self.desk.get()?.upgrade()
    }

    // ---- what is said ----

    /// Queue `item`, or keep it when its request is held or he is on a call.
    pub fn say(&self, item: Item) {
        if self.diverted(&item, false) {
            return;
        }
        let mut dropped = Vec::new();
        {
            let mut held = lock(&self.call);
            if self.call_until().is_some() {
                held.push(item);
                let over = held.len().saturating_sub(CALL_HOLD_MAX);
                dropped.extend(held.drain(..over));
            } else {
                self.say_held(&mut held, None);
                self.push(item);
            }
        }
        for gone in dropped {
            log("call mode: queue full, oldest item dropped");
            if let Some(owner) = &gone.owner {
                owner.cut_off();
            }
        }
    }

    /// Say `text` now, belonging to no request.
    pub fn tell(&self, text: &str) {
        self.say(Item::new(text, 0, None, None));
    }

    /// Say that something failed, unless that is what she is saying or is about to say last.
    pub fn apologise(&self, text: &str) {
        let same = |i: Option<&Item>| i.is_some_and(|i| i.text == text);
        let waits = {
            let held = lock(&self.call);
            let line = lock(&self.line);
            let next = line.queue.last().or(line.playing.as_ref());
            same(held.last()) || same(next)
        };
        if !waits {
            self.tell(text);
        }
    }

    fn push(&self, mut item: Item) {
        let ahead = lock(&self.ahead).clone();
        item.clip = ahead.as_ref().map(|_| Arc::new(Clip::default()));
        lock(&self.line).queue.push(item.clone());
        self.changed.notify_all();
        if let Some(ahead) = ahead {
            let _ = ahead.send(item);
        }
    }

    /// Whether `item` is not for the queue: its request was cancelled (it is dropped) or is held
    /// (it is kept, `front` before what is kept already).
    fn diverted(&self, item: &Item, front: bool) -> bool {
        let Some(token) = item.token() else {
            return false;
        };
        if token.cancelled() {
            return true;
        }
        let mut line = lock(&self.line);
        if !line.paused.contains_key(&token) {
            return false;
        }
        if !matches!(item.owner, Some(Owner::Bridge(_))) {
            let kept = Item {
                clip: None,
                ..item.clone()
            };
            let at = if front { 0 } else { line.held.len() };
            line.held.insert(at, kept);
        }
        true
    }

    /// Whether the request of `owner` is held.
    pub fn is_paused(&self, owner: &Owner) -> bool {
        let token = owner.token();
        token.is_some_and(|t| lock(&self.line).paused.contains_key(&t))
    }

    /// The held requests and since when.
    pub fn paused(&self) -> HashMap<Token, f64> {
        lock(&self.line).paused.clone()
    }

    /// The hold of these requests starts now.
    pub fn restart_hold(&self, tokens: &HashSet<Token>) {
        let now = self.shared.mono();
        let mut line = lock(&self.line);
        for token in tokens {
            line.paused.insert(Arc::clone(token), now);
        }
    }

    /// Hold the replies of the requests `tokens`; `playing` is the item cut in the middle, said
    /// again from its start.
    pub fn pause(&self, tokens: &HashSet<Token>, playing: Option<&Item>) {
        let now = self.shared.mono();
        let mut moved = {
            let mut line = lock(&self.line);
            for token in tokens {
                line.paused.entry(Arc::clone(token)).or_insert(now);
            }
            take_where(&mut line.queue, |i| i.belongs_to(tokens))
        };
        moved.sort_by_key(|i| i.seq);
        if let Some(cut) = playing.filter(|i| i.belongs_to(tokens)) {
            lock(&self.line).skip_spoken = true;
            self.diverted(cut, true);
        }
        for item in moved {
            item.discard();
            self.diverted(&item, false);
        }
    }

    /// Take back what the held requests were about to say, and stop holding them.
    pub fn take_held(&self, tokens: &HashSet<Token>) -> Vec<Item> {
        let mut line = lock(&self.line);
        line.paused.retain(|t, _| !tokens.contains(t));
        take_where(&mut line.held, |i| i.belongs_to(tokens))
    }

    /// Say what the held requests kept.
    pub fn resume(&self, tokens: &HashSet<Token>) {
        for item in self.take_held(tokens) {
            self.say(item);
        }
    }

    /// Drop everything of the cancelled requests and be silent now.
    pub fn cancel(&self, tokens: &HashSet<Token>) {
        let gone = take_where(&mut lock(&self.line).queue, |i| {
            i.belongs_to(tokens) || i.question_closed()
        });
        self.take_held(tokens);
        for item in gone {
            item.discard();
        }
        if self.shared.config.files.speaking.exists() {
            self.silenced.store(true, Ordering::SeqCst);
        }
    }

    /// Cut off what is being said, as talking over her does.
    pub fn stop(&self) {
        let files = &self.shared.config.files;
        if files.speaking.exists() {
            files::signal(&files.barge);
        }
    }

    /// He talked over a reply: the rest of it is not said. A question it carried is still put.
    pub fn drop_rest(&self, owner: &Owner) {
        owner.barged();
        owner.cut_off();
        let mine = |i: &Item| i.owner.as_ref().is_some_and(|o| o.same(owner));
        let dropped = take_where(&mut lock(&self.line).queue, mine);
        for item in dropped {
            item.discard();
            if let Some(question) = &item.question {
                self.question_asked(question);
            }
        }
    }

    /// A question has just been put to him: the mic is armed for his answer. The only thing that
    /// arms it.
    fn question_asked(&self, question: &Question) {
        if question.said(&*self.shared.fx.clock) {
            files::signal(&self.shared.config.files.arm);
        }
    }

    // ---- call mode ----

    /// When call mode ends, `None` when it is off. A stale or bad file is deleted.
    pub fn call_until(&self) -> Option<f64> {
        let file = &self.shared.config.files.call;
        match read_call(file, self.shared.now()) {
            Call::On(until) => return Some(until),
            Call::Absent => return None,
            Call::Off(CallOff::Unreadable) => log("call file unreadable"),
            Call::Off(_) => log("call file stale or bad, deleted"),
        }
        files::clear(file);
        None
    }

    /// Turn call mode on; when it ends.
    pub fn start_call(&self, minutes: u64) -> std::io::Result<f64> {
        let until = (self.shared.now() + minutes as f64 * 60.0).round();
        let _held = lock(&self.call);
        let line = format!("{}\n", until as u64);
        iris_core::atomic::write(&self.shared.config.files.call, line.as_bytes())?;
        log(&format!("call mode on for {minutes} min"));
        Ok(until)
    }

    /// The call is over: say what was held, or "Okay.".
    pub fn end_call(&self) {
        let mut held = lock(&self.call);
        files::clear(&self.shared.config.files.call);
        self.say_held(&mut held, Some("Okay."));
    }

    /// Say what was held once the call's time is up. For every pass of the serve loop.
    pub fn check_call(&self) {
        let mut held = lock(&self.call);
        if !held.is_empty() && self.call_until().is_none() {
            self.say_held(&mut held, None);
        } else if held.is_empty() {
            self.call_until(); // a stale file goes
        }
    }

    fn say_held(&self, held: &mut Vec<Item>, done: Option<&str>) {
        let queue = |item: Item| {
            if !self.diverted(&item, false) {
                self.push(item);
            }
        };
        if !held.is_empty() {
            log(&format!("call mode off ({} held)", held.len()));
            queue(Item::new(CALL_LEAD, 0, None, None));
            for item in held.drain(..) {
                queue(Item { seq: 0, ..item });
            }
        } else if let Some(done) = done {
            log("call mode off (nothing held)");
            queue(Item::new(
                done,
                0,
                None,
                Some(Owner::plain(&self.shared, None)),
            ));
        }
    }

    /// Move what is queued and not playing to the call's list.
    pub fn hold_queued(&self) {
        let items = std::mem::take(&mut lock(&self.line).queue);
        for item in items {
            item.discard();
            self.say(Item { clip: None, ..item });
        }
    }

    // ---- the speaker ----

    /// Wait for the next item and say it.
    fn turn(&self) {
        let Some(item) = self.next_item() else {
            return;
        };
        lock(&self.line).playing = Some(item.clone());
        if self.diverted(&item, true) {
            item.discard();
        } else if let Err(e) = self.speak(&item) {
            log(&format!("speaker error: {e}"));
        }
        lock(&self.line).playing = None;
    }

    fn next_item(&self) -> Option<Item> {
        {
            let line = lock(&self.line);
            let empty = |l: &mut Line| l.queue.is_empty();
            drop(
                self.changed
                    .wait_while(line, empty)
                    .unwrap_or_else(PoisonError::into_inner),
            );
        }
        // the relay's lock is taken in here, so not with the queue's held
        let active = self.desk().map(|d| d.active()).unwrap_or_default();
        if self.call_until().is_some() {
            self.hold_queued(); // queued before the call began
            return None;
        }
        let now = self.shared.now();
        let mut line = lock(&self.line);
        let first = (0..line.queue.len()).min_by_key(|i| line.queue[*i].seq)?;
        let seq = line.queue[first].seq;
        if active.iter().any(|(s, at)| *s < seq && now - at < HOLD_S) {
            // an earlier request is still at it: look again soon, or when something is queued
            drop(
                self.changed
                    .wait_timeout(line, TURN_POLL)
                    .unwrap_or_else(PoisonError::into_inner),
            );
            return None;
        }
        Some(line.queue.remove(first))
    }

    /// Say one item, then tell its owner it is done, whatever became of it.
    fn speak(&self, item: &Item) -> Outcome<()> {
        let said = self.say_item(item);
        let skipped = std::mem::take(&mut lock(&self.line).skip_spoken);
        let cancelled = item.token().is_some_and(|t| t.cancelled());
        if let Some(owner) = item.owner.as_ref().filter(|_| !skipped && !cancelled) {
            owner.spoken(item.question.is_some());
        }
        said
    }

    fn say_item(&self, item: &Item) -> Outcome<()> {
        if item.question_closed() {
            log("prompt skipped (its question is no longer open)");
            item.discard();
            return Ok(());
        }
        let cut = item.owner.as_ref().is_some_and(Owner::is_cut);
        let text = if cut {
            String::new()
        } else {
            speech_text(&item.text)
        };
        if text.is_empty() {
            // the question is still put, so the mic is armed for the answer
            item.discard();
            if let Some(question) = &item.question {
                self.question_asked(question);
            }
            return Ok(());
        }
        self.note_unposted(item);
        let (wav, synth_s) = self.audio(&text, item)?;
        let Some(wav) = wav else {
            return Ok(());
        };
        let played = self.play(&wav, item, synth_s);
        let _ = std::fs::remove_file(&wav);
        played?;
        let stopped = item.token().is_some_and(|t| t.cancelled());
        if let Some(question) = item.question.as_ref().filter(|_| !stopped) {
            if !lock(&self.line).skip_spoken {
                self.question_asked(question);
            }
        }
        Ok(())
    }

    /// The item's audio: made ahead, else made now.
    fn audio(&self, text: &str, item: &Item) -> Outcome<(Option<PathBuf>, f64)> {
        if let Some(clip) = &item.clip {
            let made = lock(&clip.state);
            let waited = clip
                .ready
                .wait_timeout_while(made, Duration::from_secs(120), |m| !m.ready);
            let mut made = waited.unwrap_or_else(PoisonError::into_inner).0;
            if made.ready {
                return Ok((made.wav.take(), made.synth_s));
            }
        }
        self.synthesize(text)
    }

    /// Text to speech into a file of its own; no file is left behind by a failure.
    fn synthesize(&self, text: &str) -> Outcome<(Option<PathBuf>, f64)> {
        let n = self.wavs.fetch_add(1, Ordering::Relaxed);
        let wav = PathBuf::from(format!("/dev/shm/iris-say-{}-{n}.wav", std::process::id()));
        let started = self.shared.mono();
        let made = self.shared.fx.speech.synthesize(text, &wav);
        let took = self.shared.mono() - started;
        if made != Ok(true) {
            let _ = std::fs::remove_file(&wav);
        }
        Ok((made?.then_some(wav), took))
    }

    fn make_all(&self, items: &Receiver<Item>) {
        for item in items {
            let Some(clip) = &item.clip else {
                continue;
            };
            let skipped = || {
                let cut = item.owner.as_ref().is_some_and(Owner::is_cut);
                cut || item.question_closed() || lock(&clip.state).dropped
            };
            let text = speech_text(&item.text);
            let mut made = Ok((None, 0.0));
            if !text.is_empty() && !skipped() {
                made = crate::clock::guarded("synthesis", || self.synthesize(&text))
                    .unwrap_or(Ok((None, 0.0)));
            }
            let (wav, synth_s) = made.unwrap_or_else(|e| {
                log(&format!("synthesis error: {e}"));
                (None, 0.0)
            });
            let wanted = !skipped();
            let mut state = lock(&clip.state);
            if wanted && !state.dropped {
                state.wav = wav;
            } else if let Some(wav) = wav {
                let _ = std::fs::remove_file(wav);
            }
            state.synth_s = synth_s;
            state.ready = true;
            clip.ready.notify_all();
        }
    }

    /// Play `wav`, stopping when he talks over it or its request is stopped.
    fn play(&self, wav: &Path, item: &Item, synth_s: f64) -> Outcome<()> {
        let files = &self.shared.config.files;
        let _speech = lock(&self.speech);
        // a stop or hold that came in the gap before this item
        if let Some(kind @ (Barge::Stop | Barge::Hold)) = self.take_barge() {
            if self.act_on_barge(kind) {
                return Ok(());
            }
        }
        if self.not_now(item) {
            return Ok(());
        }
        self.silenced.store(false, Ordering::SeqCst);
        files::signal(&files.speaking);
        if let Some(owner) = &item.owner {
            owner.on_audio(synth_s);
        }
        let played = self.play_out(wav, item);
        files::clear(&files.speaking);
        played
    }

    fn play_out(&self, wav: &Path, item: &Item) -> Outcome<()> {
        let mut player = self.shared.fx.clips.play(wav)?;
        while !player.ended() {
            if let Some(kind) = self.take_barge() {
                player.stop();
                self.barged(kind, item);
                break;
            }
            if self.silenced.load(Ordering::SeqCst) {
                player.stop();
                log("stopped speaking (request cancelled)");
                break;
            }
            std::thread::sleep(PLAY_POLL);
        }
        Ok(())
    }

    /// Whether the item taken must not be played after all: its request was stopped or held
    /// while its audio was made.
    fn not_now(&self, item: &Item) -> bool {
        let Some(token) = item.token() else {
            return false;
        };
        if token.cancelled() {
            return true;
        }
        let held = self.diverted(item, true);
        if held {
            lock(&self.line).skip_spoken = true;
        }
        held
    }

    /// Take the listener's `.barge`. It is renamed away first, so one reader gets it and a new
    /// one written meanwhile is not lost.
    pub fn take_barge(&self) -> Option<Barge> {
        static TAKES: AtomicU64 = AtomicU64::new(0);
        let file = &self.shared.config.files.barge;
        let n = TAKES.fetch_add(1, Ordering::Relaxed);
        let taken = file.with_file_name(format!(".barge-{n}"));
        let now = self.shared.now();
        if let Err(e) = std::fs::rename(file, &taken) {
            if e.kind() == std::io::ErrorKind::NotFound {
                return None;
            }
            files::clear(file);
            lock(&self.line).barge_at = now;
            return Some(Barge::Name);
        }
        lock(&self.line).barge_at = files::changed_at(&taken).unwrap_or(now);
        let word = std::fs::read_to_string(&taken).unwrap_or_default();
        files::clear(&taken);
        let on = self.shared.config.talk.stop_hold;
        Some(match trim(&word).to_lowercase().as_str() {
            "stop" if on => Barge::Stop,
            "hold" if on => Barge::Hold,
            _ => Barge::Name,
        })
    }

    /// When the `.barge` taken last was written (unix seconds).
    pub fn barge_at(&self) -> f64 {
        lock(&self.line).barge_at
    }

    fn act_on_barge(&self, kind: Barge) -> bool {
        let playing = lock(&self.line).playing.clone();
        self.desk()
            .is_some_and(|desk| desk.on_barge(kind, playing.as_ref()))
    }

    /// He talked over her while `item` played.
    fn barged(&self, kind: Barge, item: &Item) {
        let provisional = kind == Barge::Name && self.shared.config.talk.stop_hold;
        if (kind != Barge::Name || provisional) && self.act_on_barge(kind) {
            return;
        }
        log("barge-in: stopped speaking");
        self.post("Iris (interrupted)", Room::Notes);
        if let Some(owner) = &item.owner {
            self.drop_rest(owner);
        }
    }

    // ---- clips ----

    /// A pre-rendered clip, skipped while she is talking or he is on a call.
    fn play_clip(&self, wav: Option<PathBuf>) {
        let (None, Some(wav)) = (self.call_until(), wav) else {
            return;
        };
        let Ok(_speech) = self.speech.try_lock() else {
            return;
        };
        match self.shared.fx.clips.play(&wav) {
            Ok(mut player) => {
                // stopped as `player` goes, so a player that hangs does not silence her for good
                let end = self.shared.mono() + CLIP_S;
                while !player.ended() && self.shared.mono() < end {
                    std::thread::sleep(PLAY_POLL);
                }
                player.stop();
            }
            Err(e) => log(&format!("clip not played: {}", e.kind)),
        }
    }

    /// A short, varied "on it".
    pub fn play_working(&self) {
        let dir = self.shared.config.files.data.join("working");
        let files = std::fs::read_dir(dir).into_iter().flatten().flatten();
        let mut clips: Vec<PathBuf> = files
            .map(|f| f.path())
            .filter(|p| p.extension().is_some_and(|e| e == "wav"))
            .collect();
        clips.sort();
        let pick = (self.shared.now() * 1000.0) as usize % clips.len().max(1);
        self.play_clip(clips.into_iter().nth(pick));
    }

    /// The clip for a kind of work, when it was rendered.
    pub fn progress_clip(&self, kind: &str) -> Option<PathBuf> {
        let dir = self.shared.config.files.data.join("progress");
        Some(dir.join(format!("{kind}.wav"))).filter(|c| c.is_file())
    }

    pub fn play_progress(&self, kind: &str) {
        self.play_clip(self.progress_clip(kind));
    }

    // ---- the room ----

    /// Post `text`.
    pub fn post(&self, text: &str, room: Room) {
        self.send(text, None, room, false);
    }

    /// Post `text` with the recording `media`.
    pub fn post_with(&self, text: &str, media: Option<PathBuf>, room: Room) {
        self.send(text, media, room, false);
    }

    /// Post `text`, which stands for `spoken`, said aloud: the speaker does not post it again
    /// when nobody can hear it.
    pub fn post_spoken(&self, text: &str, spoken: &str, room: Room) {
        if !spoken.is_empty() {
            let now = self.shared.mono();
            let covered = &mut lock(&self.line).covered;
            covered.retain(|(at, _)| now - at < COVER_S);
            covered.push_back((now, spoken.to_string()));
            if covered.len() > 64 {
                covered.pop_front();
            }
        }
        self.send(text, None, room, !spoken.is_empty());
    }

    fn send(&self, text: &str, media: Option<PathBuf>, room: Room, spoken: bool) {
        let post = Post {
            text: text.to_string(),
            media,
            room,
            spoken,
        };
        if let Some(posts) = lock(&self.posts).as_ref() {
            let _ = posts.send(post);
        }
    }

    /// Whether a post stands for `text`; that one is used up.
    fn is_covered(&self, text: &str) -> bool {
        let text = text.strip_prefix("Also, ").unwrap_or(text);
        let now = self.shared.mono();
        let covered = &mut lock(&self.line).covered;
        let found = covered
            .iter()
            .position(|(at, c)| now - at < COVER_S && c.contains(text));
        found.and_then(|at| covered.remove(at)).is_some()
    }

    /// About to say something no post stands for: when nobody can hear it, it is posted.
    fn note_unposted(&self, item: &Item) {
        if matches!(item.owner, Some(Owner::Reply(_) | Owner::Bridge(_)))
            || self.is_covered(&item.text)
        {
            return;
        }
        if self.shared.fx.sink.silent() {
            self.send(&format!("Iris: {}", item.text), None, Room::Notes, true);
        }
    }

    fn post_all(&self, posts: &Receiver<Post>) {
        for post in posts {
            crate::clock::guarded("poster", || self.post_one(post));
        }
    }

    fn post_one(&self, post: Post) {
        let room = match post.room {
            Room::Work => self.shared.work_room(),
            Room::Notes => match std::fs::read_to_string(&self.shared.config.files.notes_room) {
                Ok(id) => Some(trim(&id).to_string()),
                Err(e) => return log(&format!("matrix post error: {}", io_kind(&e))),
            },
        };
        let Some(room) = room else {
            return log("work post dropped: no work room");
        };
        let mut text = post.text;
        if post.spoken && self.shared.fx.sink.silent() {
            log("speaker muted: reply posted to Matrix");
            text.insert_str(0, MUTED_NOTE);
        }
        let rooms = &self.shared.fx.rooms;
        report(rooms.text(&room, &text));
        if let Some(media) = post.media {
            report(rooms.upload(&room, &media));
        }
    }

    /// The local time `HH:MM` of `at`.
    pub fn clock_time(at: f64) -> String {
        strftime("%H:%M", at)
    }
}

/// Say what became of one Matrix message.
fn report(sent: Result<Ran, Fault>) {
    match sent {
        Err(e) => log(&format!("matrix post error: {e}")),
        Ok(ran) if ran.code != 0 => log(&format!("matrix post failed (exit {})", ran.code)),
        Ok(ran) if ran.stderr.starts_with("queued:") => {
            log("matrix post queued by the gateway for a retry");
        }
        Ok(_) => {}
    }
}

/// Take the items `wanted` out of `list`, both in their order.
fn take_where(list: &mut Vec<Item>, wanted: impl Fn(&Item) -> bool) -> Vec<Item> {
    let (taken, kept) = std::mem::take(list).into_iter().partition(|i| wanted(i));
    *list = kept;
    taken
}

#[cfg(test)]
mod tests {
    use iris_core::scratch::Scratch;
    use iris_intents::LearnedAliases;

    use super::*;
    use crate::effects::fake::{fakes, Fakes};

    struct Asked(Mutex<Vec<Barge>>);

    impl Desk for Asked {
        fn active(&self) -> Vec<(u64, f64)> {
            Vec::new()
        }
        fn on_barge(&self, kind: Barge, _: Option<&Item>) -> bool {
            lock(&self.0).push(kind);
            true
        }
    }

    struct Desktop {
        _dir: Scratch,
        fakes: Fakes,
        voice: Arc<Voice>,
        desk: Arc<Asked>,
    }

    fn room() -> Desktop {
        let dir = Scratch::new("voice").expect("scratch");
        let config = crate::config::tests::config(&dir, &[]);
        std::fs::create_dir_all(&config.files.spool).expect("spool");
        std::fs::write(&config.files.notes_room, "!n\n").expect("room");
        let fakes = fakes();
        let shared = Shared::new(config, fakes.effects.clone(), LearnedAliases::none());
        let voice = Voice::new(shared);
        let desk = Arc::new(Asked(Mutex::default()));
        let weak: Weak<Asked> = Arc::downgrade(&desk);
        voice.start(weak);
        Desktop {
            _dir: dir,
            fakes,
            voice,
            desk,
        }
    }

    impl Desktop {
        fn until(&self, kind: &str, count: usize) -> Vec<String> {
            for _ in 0..500 {
                if self.fakes.world.seen(kind).len() >= count {
                    break;
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            std::thread::sleep(Duration::from_millis(30));
            self.fakes.world.seen(kind)
        }
    }

    #[test]
    fn a_muted_speaker_puts_each_line_in_the_room_once() {
        let r = room();
        r.fakes.world.silent.store(true, Ordering::SeqCst);
        r.voice
            .post_spoken("Iris: It is noon.", "It is noon.", Room::Notes);
        r.voice.tell("It is noon.");
        r.voice.tell("Nobody posts this.");
        assert_eq!(r.until("play", 2).len(), 2, "it is still played");
        assert_eq!(
            r.until("post !n", 2),
            [
                "(speaker muted) Iris: It is noon.",
                "(speaker muted) Iris: Nobody posts this."
            ]
        );
        r.fakes.world.silent.store(false, Ordering::SeqCst);
        r.voice.tell("Heard.");
        assert_eq!(r.until("play", 3).len(), 3);
        assert_eq!(r.fakes.world.seen("post").len(), 2);
    }

    #[test]
    fn a_call_holds_the_newest_ten_and_says_them_after_the_lead() {
        let r = room();
        r.voice.start_call(30).expect("call");
        for n in 0..12 {
            r.voice.tell(&format!("Line {n}."));
        }
        assert_eq!(r.fakes.world.seen("say").len(), 0);
        r.fakes.clock.forward(31.0 * 60.0);
        r.voice.check_call();
        let said = r.until("say", 11);
        assert_eq!(said.len(), 11);
        assert_eq!((said[0].as_str(), said[1].as_str()), (CALL_LEAD, "Line 2."));
        assert_eq!(said[10], "Line 11.");
    }

    #[test]
    fn a_stop_in_the_gap_before_an_item_is_acted_on_and_the_item_not_played() {
        let r = room();
        let barge = r.voice.shared.config.files.barge.clone();
        std::fs::write(&barge, "stop\n").expect("barge");
        r.voice.tell("Never heard.");
        for _ in 0..200 {
            if !barge.exists() {
                break;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        std::thread::sleep(Duration::from_millis(50));
        assert_eq!(*lock(&r.desk.0), [Barge::Stop]);
        assert_eq!(r.fakes.world.seen("play").len(), 0);
    }

    #[test]
    fn the_same_apology_is_not_queued_twice_in_a_row() {
        let r = room();
        r.voice.start_call(30).expect("call"); // nothing leaves the queue
        for _ in 0..50 {
            r.voice.apologise("Sorry.");
        }
        r.voice.tell("Between.");
        r.voice.apologise("Sorry.");
        assert_eq!(lock(&r.voice.call).len(), 3);
        r.voice.end_call();
        assert_eq!(r.until("say", 4).len(), 4);
        r.voice.apologise("Sorry.");
        assert_eq!(r.until("say", 5).len(), 5, "a later failure is said again");
    }

    #[test]
    fn a_clip_player_that_never_exits_is_stopped_and_she_speaks_again() {
        let r = room();
        let working = r.voice.shared.config.files.data.join("working");
        std::fs::create_dir_all(&working).expect("mkdir");
        std::fs::write(working.join("a.wav"), "RIFF").expect("clip");
        r.fakes.world.stuck.store(true, Ordering::SeqCst);
        let voice = Arc::clone(&r.voice);
        std::thread::spawn(move || voice.play_working());
        assert_eq!(r.until("play", 1), ["a.wav"]);
        r.fakes.world.stuck.store(false, Ordering::SeqCst);
        r.voice.tell("Still here.");
        std::thread::sleep(Duration::from_millis(60));
        assert_eq!(r.fakes.world.seen("play").len(), 1, "one sound at a time");
        r.fakes.clock.forward(301.0);
        assert_eq!(r.until("play", 2).len(), 2);
        assert_eq!(r.fakes.world.seen("stopped").len(), 1);
    }

    #[test]
    fn a_failed_synthesis_leaves_no_file_and_the_next_line_is_said() {
        let r = room();
        r.fakes.world.mute_speech.store(true, Ordering::SeqCst);
        r.voice.tell("One.");
        assert_eq!(r.until("say", 1), ["One."]);
        r.fakes.world.mute_speech.store(false, Ordering::SeqCst);
        r.voice.tell("Two.");
        assert_eq!(r.until("play", 1).len(), 1);
        let left = format!("iris-say-{}-", std::process::id());
        let files = std::fs::read_dir("/dev/shm").expect("shm").flatten();
        let left = files.filter(|f| f.file_name().to_string_lossy().starts_with(&left));
        assert_eq!(left.count(), 0);
    }
}
