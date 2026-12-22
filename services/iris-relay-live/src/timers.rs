//! His timers and reminders, in memory only: a restart drops them. A due one is said right away
//! and posted.

use std::sync::{Arc, Mutex};

use crate::clock::{lock, log, Cancel};
use crate::shared::Shared;
use crate::stream::Owner;
use crate::text::duration_words;
use crate::voice::{Item, Room, Voice};

/// A longer one is no timer: Hermes has a scheduler.
pub const TIMER_MAX_S: u64 = 24 * 3600;

struct Timer {
    id: u64,
    /// Unix seconds.
    due: f64,
    seconds: u64,
    /// What a reminder is about, `""` for a plain timer.
    what: String,
    stop: Cancel,
}

#[derive(Default)]
struct Set {
    timers: Vec<Timer>,
    ids: u64,
}

/// The running timers, in the order they were set.
pub struct Timers {
    shared: Arc<Shared>,
    voice: Arc<Voice>,
    set: Mutex<Set>,
}

/// What became of "add five minutes".
#[derive(Debug, PartialEq)]
pub enum Extended {
    /// The seconds left now.
    Left(u64),
    TooLong,
    NoneRunning,
}

impl Timers {
    pub fn new(shared: Arc<Shared>, voice: Arc<Voice>) -> Arc<Timers> {
        Arc::new(Timers {
            shared,
            voice,
            set: Mutex::new(Set::default()),
        })
    }

    /// Start one of `seconds` in all that is due in `left` seconds.
    fn start(self: &Arc<Self>, seconds: u64, left: f64, what: String) {
        let mut set = lock(&self.set);
        set.ids += 1;
        let id = set.ids;
        let mine = Arc::clone(self);
        let ring = Box::new(move || mine.ring(id));
        set.timers.push(Timer {
            id,
            due: self.shared.now() + left,
            seconds,
            what,
            stop: self.shared.fx.alarms.after(left, ring),
        });
    }

    pub fn add(self: &Arc<Self>, seconds: u64, what: &str) {
        self.start(seconds, seconds as f64, what.to_string());
    }

    /// Its time came: say so, unless it was cancelled meanwhile.
    fn ring(&self, id: u64) {
        let timer = {
            let mut set = lock(&self.set);
            let at = set.timers.iter().position(|t| t.id == id);
            at.map(|at| set.timers.remove(at))
        };
        let Some(timer) = timer else {
            return;
        };
        let text = if timer.what.is_empty() {
            let length = duration_words(timer.seconds, false);
            format!("Your {length} timer is done.")
        } else {
            format!("Reminder: {}.", timer.what)
        };
        log("timer due");
        self.voice
            .post_spoken(&format!("Iris: {text}"), &text, Room::Notes);
        // said to the end, his answer needs no wake word
        let owner = Owner::plain(&self.shared, None);
        self.voice.say(Item::new(text, 0, None, Some(owner)));
    }

    /// Cancel the one set last; whether it was a reminder, `None` when none is running.
    pub fn cancel_latest(&self) -> Option<bool> {
        let timer = lock(&self.set).timers.pop()?;
        timer.stop.cancel();
        Some(!timer.what.is_empty())
    }

    /// Run the one set last `seconds` longer.
    pub fn extend_latest(self: &Arc<Self>, seconds: u64) -> Extended {
        let old = {
            let mut set = lock(&self.set);
            match set.timers.last() {
                None => return Extended::NoneRunning,
                Some(t) if t.seconds + seconds > TIMER_MAX_S => return Extended::TooLong,
                Some(_) => {}
            }
            set.timers.pop()
        };
        let Some(old) = old else {
            return Extended::NoneRunning;
        };
        old.stop.cancel();
        let left = (old.due - self.shared.now()).max(0.0) + seconds as f64;
        self.start(old.seconds + seconds, left, old.what);
        Extended::Left(left.round_ties_even() as u64)
    }

    /// The whole seconds left on each, soonest first.
    pub fn left(&self) -> Vec<u64> {
        let now = self.shared.now();
        let set = lock(&self.set);
        let left = |t: &Timer| (t.due - now).max(0.0).round_ties_even() as u64;
        let mut all: Vec<u64> = set.timers.iter().map(left).collect();
        all.sort_unstable();
        all
    }

    /// The timers' line for the fast tier, `""` when none runs.
    pub fn sentence(&self) -> String {
        let left = self.left();
        if left.is_empty() {
            return String::new();
        }
        let shown: Vec<String> = left
            .iter()
            .take(3)
            .map(|s| format!("{} left", duration_words((*s).max(1), true)))
            .collect();
        format!("Timers: {}.", shown.join("; "))
    }
}
