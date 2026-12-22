//! The voiceprint gate: which sessions are judged by voice, and what becomes of one that is not
//! his. No answer from the scorer lets a session through, except where nothing else says it was
//! him: a session `iris-judge` passed on, and a playlist asked for without her name.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};

use iris_intents::Origin;
use iris_spool::NameAt;
use serde_json::Value;

use crate::clock::{lock, log, Clock};
use crate::config::{OwnerOnly, Voiceprint};
use crate::effects::Scorer;
use crate::records::Outcomes;
use crate::request::{is_wake, LocalCommand, Req};

/// A drop judges follow-ups for this long.
const AFTER_DROP_S: f64 = 120.0;
/// While he is away a recording must score at least this.
const AWAY_MIN: f64 = 0.30;
/// An "away" that was not checked for this long is not believed.
const AWAY_STALE_S: f64 = 6.0 * 3600.0;
/// Scores remembered, newest last.
const KEEP: usize = 20;

/// What another voice may still ask for while only the owner is answered.
const ANYONE: [&str; 17] = [
    "play_music",
    "play_artist",
    "play_named",
    "pause",
    "resume",
    "next",
    "previous",
    "now_playing",
    "mute",
    "unmute",
    "volume_up",
    "volume_down",
    "set_volume",
    "timer_set",
    "timer_cancel",
    "timer_left",
    "stop_speech",
];

/// Whether every command in `found` is one anyone may run.
pub fn anyone_may(found: &LocalCommand) -> bool {
    let free = |name: &str| name.starts_with("lamp_") || ANYONE.contains(&name);
    let mut several = found.several.iter().peekable();
    if several.peek().is_some() {
        return several.all(|(_, i)| free(i.name));
    }
    found.intent.as_ref().is_some_and(|i| free(i.name))
}

#[derive(Default)]
struct Room {
    busy_until: f64,
    dropped_at: Option<f64>,
    scores: VecDeque<(PathBuf, f64)>,
    verified: VecDeque<PathBuf>,
}

/// The gate and what it remembers of the room.
pub struct Gate {
    config: Voiceprint,
    presence: PathBuf,
    clock: Arc<dyn Clock>,
    scorer: Arc<dyn Scorer>,
    outcomes: Arc<Outcomes>,
    room: Mutex<Room>,
}

fn keep<T>(list: &mut VecDeque<T>, item: T) {
    list.push_back(item);
    if list.len() > KEEP {
        list.pop_front();
    }
}

impl Gate {
    pub fn new(
        config: Voiceprint,
        data: &Path,
        clock: Arc<dyn Clock>,
        scorer: Arc<dyn Scorer>,
        outcomes: Arc<Outcomes>,
    ) -> Gate {
        Gate {
            config,
            presence: data.join("presence.json"),
            clock,
            scorer,
            outcomes,
            room: Mutex::new(Room::default()),
        }
    }

    /// Whether presence says he is away and that is recent.
    fn away(&self) -> bool {
        let text = std::fs::read_to_string(&self.presence).unwrap_or_default();
        let seen: Value = serde_json::from_str(&text).unwrap_or_default();
        let checked = seen.get("checked").and_then(|c| match c {
            Value::String(s) => iris_spool::control::python_float(s),
            other => other.as_f64(),
        });
        seen.get("state").and_then(Value::as_str) == Some("away")
            && checked.is_some_and(|at| self.clock.now() - at <= AWAY_STALE_S)
    }

    /// Whether only the owner's voice is answered now.
    pub fn owner_only(&self) -> bool {
        match self.config.owner_only {
            OwnerOnly::Always => true,
            OwnerOnly::Never => false,
            OwnerOnly::WhenAway => self.away(),
        }
    }

    /// The score below which a recording is not his.
    fn mark(&self) -> f64 {
        if self.config.owner_only != OwnerOnly::Never && self.away() {
            return self.config.min.max(AWAY_MIN);
        }
        self.config.min
    }

    fn hold(&self) {
        lock(&self.room).busy_until = self.clock.mono() + self.config.hold_s;
    }

    /// Why `req` is judged, `None` when it is not. `found` resolves what it means as a local
    /// command, asked only when that decides.
    fn reason(&self, req: &Req, found: &dyn Fn() -> Arc<LocalCommand>) -> Option<&'static str> {
        let (now, busy, dropped) = {
            let room = lock(&self.room);
            (self.clock.mono(), room.busy_until, room.dropped_at)
        };
        if now < busy {
            return Some("busy");
        }
        if req.origin == Origin::Follow && dropped.is_some_and(|at| now - at <= AFTER_DROP_S) {
            return Some("after-drop");
        }
        if req.origin == Origin::Wake {
            if req.judged {
                return Some("judged");
            }
            if req.weak {
                return Some("weak");
            }
            match req.name_at.filter(|_| self.config.name_rule) {
                Some(NameAt::First) if !found().is_local() => return Some("name-first"),
                Some(NameAt::Last) => return Some("name-last"),
                _ => {}
            }
        }
        (self.owner_only() && !anyone_may(&found())).then_some("owner")
    }

    /// Whether the wake or follow session `req` is dropped as not his voice.
    pub fn rejects(&self, req: &Req, found: &dyn Fn() -> Arc<LocalCommand>) -> bool {
        if req.origin == Origin::Wake && req.busy >= self.config.busy {
            self.hold();
        }
        let why = self.reason(req, found);
        let dropped = why.is_some_and(|why| self.judge(req, why));
        lock(&self.room).dropped_at = dropped.then(|| self.clock.mono());
        dropped
    }

    /// Score `req`, judged for `why`: true when it is not his voice.
    fn judge(&self, req: &Req, why: &'static str) -> bool {
        let origin = req.origin.as_str();
        let Some(score) = self.ask(req) else {
            if why == "judged" {
                log(&format!(
                    "voiceprint: {origin} no score: dropped (judged fails closed) reason={why}"
                ));
                self.outcomes.note(req, "voiceprint-dropped");
                return true;
            }
            return false;
        };
        let low = score < self.mark();
        self.say(origin, score, low, why);
        if low {
            if why == "busy" || why == "weak" {
                self.hold();
            }
            self.outcomes.note(req, "voiceprint-dropped");
        } else {
            req.his.store(true, Ordering::SeqCst);
            if let Some(wav) = &req.wav {
                keep(&mut lock(&self.room).verified, wav.clone());
            }
        }
        low
    }

    fn say(&self, origin: &str, score: f64, low: bool, why: &str) {
        let verdict = if low {
            "dropped, not his voice"
        } else {
            "his voice"
        };
        log(&format!(
            "voiceprint: {origin} score {score:.2} busy room: {verdict} reason={why}"
        ));
    }

    /// The scorer's answer for the recording of `req`, remembered.
    fn ask(&self, req: &Req) -> Option<f64> {
        self.config.socket.as_ref()?;
        let wav = req.wav.as_ref()?;
        let score = self.scorer.score(wav)?;
        keep(&mut lock(&self.room).scores, (wav.clone(), score));
        Some(score)
    }

    /// The score the recording got, without asking.
    pub fn score_of(&self, req: &Req) -> Option<f64> {
        let wav = req.wav.as_ref()?;
        let room = lock(&self.room);
        let found = room.scores.iter().rev().find(|(w, _)| w == wav);
        found.map(|(_, score)| *score)
    }

    /// Whether the recording is his voice, `None` when nobody can say. Asks the scorer only when
    /// it was not asked before.
    pub fn verdict(&self, req: &Req) -> (Option<bool>, Option<f64>) {
        let known = self.score_of(req);
        if req
            .wav
            .as_ref()
            .is_some_and(|w| lock(&self.room).verified.contains(w))
        {
            return (Some(true), known);
        }
        match known.or_else(|| self.ask(req)) {
            Some(score) => (Some(score >= self.mark()), Some(score)),
            None => (None, None),
        }
    }

    /// Whether the recording is known to be his voice. Never on a guess.
    pub fn his_voice(&self, req: &Req) -> bool {
        self.verdict(req).0 == Some(true)
    }

    /// Whether a hand-off to Hermes is dropped because only the owner is answered; `what` names
    /// it for the journal.
    pub fn owner_rejects(&self, req: &Req, what: &str) -> bool {
        if !self.owner_only() || req.his.load(Ordering::SeqCst) || !self.judge(req, "owner") {
            return false;
        }
        log(&format!("owner-only: {what} dropped, not his voice"));
        true
    }

    /// Whether a session without her name that asks for a playlist is dropped: only a score lets
    /// it through.
    pub fn no_wake_rejects(&self, req: &Req) -> bool {
        debug_assert!(!is_wake(req.origin));
        let origin = req.origin.as_str();
        let Some(score) = self.ask(req) else {
            log(&format!(
                "voiceprint: {origin} no score busy room: dropped, not his voice reason=no-wake"
            ));
            return true;
        };
        let low = score < self.config.min;
        self.say(origin, score, low, "no-wake");
        low
    }
}

#[cfg(test)]
mod tests {
    use iris_core::scratch::Scratch;

    use super::*;
    use crate::effects::fake::{fakes, Fakes};

    struct Setup {
        gate: Gate,
        fakes: Fakes,
        dir: Scratch,
    }

    fn setup(pairs: &[(&str, &str)]) -> Setup {
        let dir = Scratch::new("gate").expect("scratch");
        let config = crate::config::tests::config(&dir, pairs);
        let fakes = fakes();
        let outcomes = Arc::new(Outcomes::new(
            dir.join("judge"),
            fakes.effects.clock.clone(),
        ));
        let gate = Gate::new(
            config.voiceprint,
            dir.path(),
            fakes.effects.clock.clone(),
            fakes.effects.scorer.clone(),
            outcomes,
        );
        Setup { dir, fakes, gate }
    }

    impl Setup {
        /// Whether a session is dropped when the scorer answers `score`.
        fn drops(&self, req: &Req, score: Option<f64>, local: bool) -> bool {
            *lock(&self.fakes.world.score) = score;
            let intent = local.then(|| {
                let m = iris_intents::Matcher::builtin(iris_intents::LearnedAliases::none());
                m.matches("lamp on", Origin::Wake, false).expect("intent")
            });
            let found = Arc::new(LocalCommand {
                intent,
                ..LocalCommand::default()
            });
            self.gate.rejects(req, &|| Arc::clone(&found))
        }
    }

    fn req(origin: Origin, n: u32) -> Req {
        let mut req = Req::new("tell me something", origin, 1000.0);
        req.wav = Some(PathBuf::from(format!("/x/{n}.wav")));
        req
    }

    #[test]
    fn a_plain_wake_is_never_judged_and_no_answer_lets_through() {
        let s = setup(&[]);
        assert!(!s.drops(&req(Origin::Wake, 1), Some(-1.0), false));
        assert_eq!(s.fakes.world.seen("score").len(), 0);
        let weak = Req {
            weak: true,
            ..req(Origin::Wake, 2)
        };
        assert!(!s.drops(&weak, None, false));
        let judged = Req {
            judged: true,
            ..req(Origin::Wake, 3)
        };
        assert!(s.drops(&judged, None, false), "judged fails closed");
        let line = std::fs::read_to_string(s.dir.join("judge/outcomes.jsonl")).expect("line");
        assert!(line.contains("voiceprint-dropped"), "{line}");
    }

    #[test]
    fn a_drop_judges_the_follow_ups_and_a_tv_keeps_the_room_busy() {
        let s = setup(&[]);
        let last = Req {
            name_at: Some(NameAt::Last),
            ..req(Origin::Wake, 1)
        };
        assert!(s.drops(&last, Some(0.05), false));
        assert!(
            s.drops(&req(Origin::Follow, 2), Some(0.05), false),
            "after-drop"
        );
        assert!(!s.drops(&req(Origin::Follow, 3), Some(0.5), false));
        assert!(
            !s.drops(&req(Origin::Follow, 4), Some(0.05), false),
            "it got through"
        );
        let weak = Req {
            weak: true,
            ..req(Origin::Wake, 5)
        };
        assert!(s.drops(&weak, Some(0.05), false));
        s.fakes.clock.forward(599.0);
        assert!(
            s.drops(&req(Origin::Wake, 6), Some(0.05), true),
            "busy judges all"
        );
        s.fakes.clock.forward(601.0);
        assert!(!s.drops(&req(Origin::Follow, 7), Some(0.05), false));
    }

    #[test]
    fn a_first_name_with_a_local_command_is_anyones() {
        let s = setup(&[]);
        let first = Req {
            name_at: Some(NameAt::First),
            ..req(Origin::Wake, 1)
        };
        assert!(!s.drops(&first, Some(0.0), true));
        assert!(s.drops(&first, Some(0.0), false));
        let off = setup(&[("IRIS_VOICEPRINT_NAME", "0")]);
        assert!(!off.drops(&first, Some(0.0), false));
    }

    #[test]
    fn while_he_is_away_only_his_voice_and_a_higher_mark() {
        let s = setup(&[]);
        let presence = serde_json::json!({"state": "away", "checked": 900.0});
        std::fs::write(s.dir.join("presence.json"), presence.to_string()).expect("write");
        assert!(s.drops(&req(Origin::Wake, 1), Some(0.2), false));
        assert!(
            !s.drops(&req(Origin::Wake, 2), Some(0.2), true),
            "the lamp is anyone's"
        );
        assert!(!s.drops(&req(Origin::Wake, 3), Some(0.31), false));
        assert!(s.gate.his_voice(&req(Origin::Wake, 3)));
        s.fakes.clock.forward(7.0 * 3600.0);
        assert!(
            !s.drops(&req(Origin::Wake, 4), Some(0.2), false),
            "a stale away"
        );
    }
}
