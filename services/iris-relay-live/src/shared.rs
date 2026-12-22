//! What every part of the relay shares: the settings, the effects and the small pieces of state
//! about the conversation that several threads read. Each piece has its own short lock and calls
//! nothing while it holds it.

use std::sync::{Arc, Mutex};

use iris_intents::{LearnedAliases, Matcher};

use crate::clock::{lock, Clock};
use crate::config::Config;
use crate::effects::Effects;
use crate::gate::Gate;
use crate::records::{Dialog, Outcomes, Repairs};
use crate::request::Pending;
use crate::work::{Markers, Terms};

/// How many follow-ups in a row she answered since her name was last heard. Past the limit a
/// model reply no longer reopens the follow window; a reply that ends in a question has a count
/// of its own.
pub struct FollowChain {
    limit: u64,
    question_limit: u64,
    counts: Mutex<(u64, u64)>,
}

impl FollowChain {
    /// Her name was heard, or a local command ran: he is talking to her.
    pub fn restart(&self) {
        *lock(&self.counts) = (0, 0);
    }

    /// A model reply to a follow-up was spoken.
    pub fn answered(&self) {
        lock(&self.counts).0 += 1;
    }

    /// A reply ended in a question: whether that still reopens the window.
    pub fn asking(&self) -> bool {
        let mut counts = lock(&self.counts);
        counts.1 += 1;
        counts.1 <= self.question_limit
    }

    pub fn reopens(&self) -> bool {
        lock(&self.counts).0 < self.limit
    }
}

/// The question her last reply put to him, while his answer may still come.
pub struct Expecting {
    clock: Arc<dyn Clock>,
    asked: Mutex<Option<(String, f64)>>,
}

/// His next follow-up is the answer this long after her question.
const ANSWER_S: f64 = 30.0;

impl Expecting {
    pub fn set(&self, question: String) {
        *lock(&self.asked) = Some((question, self.clock.now()));
    }

    pub fn clear(&self) {
        *lock(&self.asked) = None;
    }

    /// Her question, `""` when no answer is expected.
    pub fn fresh(&self) -> String {
        let asked = lock(&self.asked);
        let fresh = asked
            .as_ref()
            .filter(|(_, at)| self.clock.now() - at <= ANSWER_S);
        fresh.map(|(q, _)| q.clone()).unwrap_or_default()
    }
}

/// The settings, the effects and the shared state.
pub struct Shared {
    pub config: Config,
    pub fx: Effects,
    pub matcher: Matcher,
    pub follow: FollowChain,
    pub expecting: Expecting,
    pub pending: Arc<Pending>,
    pub gate: Gate,
    pub outcomes: Arc<Outcomes>,
    pub dialog: Arc<Dialog>,
    pub repairs: Repairs,
    pub terms: Terms,
    pub markers: Markers,
}

impl Shared {
    pub fn new(config: Config, fx: Effects, learned: LearnedAliases) -> Arc<Shared> {
        let clock = &fx.clock;
        let outcomes = Arc::new(Outcomes::new(
            config.stores.judge_dir.clone(),
            Arc::clone(clock),
        ));
        Arc::new(Shared {
            matcher: Matcher::builtin(learned),
            follow: FollowChain {
                limit: config.talk.follow_chain,
                question_limit: config.talk.question_chain,
                counts: Mutex::new((0, 0)),
            },
            expecting: Expecting {
                clock: Arc::clone(clock),
                asked: Mutex::new(None),
            },
            pending: Pending::new(config.files.pending.clone(), config.talk.pending_max_s),
            gate: Gate::new(
                config.voiceprint.clone(),
                &config.files.data,
                Arc::clone(clock),
                Arc::clone(&fx.scorer),
                Arc::clone(&outcomes),
            ),
            dialog: Dialog::new(config.stores.dialog_file.clone(), Arc::clone(clock)),
            repairs: Repairs::new(config.stores.clone(), config.talk.undo_s, Arc::clone(clock)),
            terms: Terms::new(
                config.files.work_terms.clone(),
                config.stores.site_work_terms.clone(),
            ),
            markers: Markers::new(config.files.work_runs.clone()),
            outcomes,
            config,
            fx,
        })
    }

    /// Unix seconds.
    pub fn now(&self) -> f64 {
        self.fx.clock.now()
    }

    /// Steady seconds.
    pub fn mono(&self) -> f64 {
        self.fx.clock.mono()
    }

    /// The work room's id, `None` when there is none or it names the voice notes room.
    pub fn work_room(&self) -> Option<String> {
        let read = |p| std::fs::read_to_string(p).map(|t| iris_core::text::trim(&t).to_string());
        let room = read(&self.config.files.work_room).ok()?;
        let notes = read(&self.config.files.notes_room).unwrap_or_default();
        (!room.is_empty() && room != notes).then_some(room)
    }
}
