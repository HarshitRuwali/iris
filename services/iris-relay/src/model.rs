//! What the shadow remembers between sessions, because the relay's decisions depend on it.
//!
//! The Python relay holds this in memory: what its last action was (the focus, which decides how
//! "louder" or "again" is read), whether call mode is on, how long the voiceprint gate keeps the
//! room busy, and how many follow-ups in a row went to the model. The shadow rebuilds each from
//! the sessions it has seen, in order, as the relay would have changed it, and keeps the result in
//! its own state file between runs.
//!
//! What it cannot rebuild, because it needs something the shadow never sees: a command that
//! failed (it counts as run), the voiceprint score (a request the gate dropped for `busy` or
//! `weak` would have held the room busy longer), and the fast tier's decision (a request it
//! handed to Hermes sets the focus there). Each is a source of a later `differ`, named in the
//! README.

use serde_json::{json, Value};

/// The relay's `STEP_SLACK_S`: a lamp state file newer than the relay's last directional step by
/// more than this was changed by someone else.
pub const STEP_SLACK_S: f64 = 5.0;

/// The subject of the last action and when it happened (the relay's `Focus`).
#[derive(Clone, Debug, PartialEq, Default)]
pub struct Focus {
    /// `lamp`, `music`, `timer` or `hermes`; `None` before any action.
    pub subject: Option<String>,
    /// Unix seconds of the action.
    pub at: f64,
    /// The last directional intent (`volume_up`), which "again" repeats.
    pub step: Option<String>,
}

/// The state the relay carries from one session to the next.
#[derive(Clone, Debug, PartialEq, Default)]
pub struct Model {
    /// The focus.
    pub focus: Focus,
    /// When a wake or follow session last ran a music command (the relay's `Focus.music_at`);
    /// `None` before any.
    pub music_at: Option<f64>,
    /// When call mode ends, as the sessions seen so far set it; `None` when off.
    pub call_until: Option<f64>,
    /// When a "call's over" ran last, which makes an older `.call` file stale.
    pub call_ended_at: Option<f64>,
    /// The room counts as busy until this time (unix seconds); 0 when it is not.
    pub busy_until: f64,
    /// Follow-ups answered in a row since her name was last heard. The shadow sees sessions,
    /// not the end of a reply, so it only ever starts this over (the relay adds one when a
    /// spoken reply to a follow session ends, `FollowChain.answered`).
    pub chain: u64,
}

/// A `.call` file as found: when it ends and when it was written.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct CallFile {
    /// The time it names, in the future of the session.
    pub until: f64,
    /// Its modification time.
    pub written: f64,
}

/// What the files around the sessions say at the time of one session.
#[derive(Clone, Copy, Debug, PartialEq, Default)]
pub struct World {
    /// The lamp state file's modification time, when it is not newer than the session.
    pub lamp_at: Option<f64>,
    /// Whether the lamp is in a party or music mode (read together with `lamp_at`).
    pub lamp_party: bool,
    /// A `.call` that names a time after the session.
    pub call_file: Option<CallFile>,
}

impl Model {
    /// Whether call mode is on for a session taken at `t`: the shadow's own record says so, or a
    /// `.call` written before the session (and since the last "call's over") does.
    pub fn call_on(&self, t: f64, world: &World) -> bool {
        if self.call_until.is_some_and(|until| until > t) {
            return true;
        }
        world.call_file.is_some_and(|file| {
            file.until > t
                && file.written <= t
                && self.call_ended_at.is_none_or(|ended| file.written > ended)
        })
    }

    /// The subject and time of the focus still in force at `t`, as the relay's `Focus.active`: the
    /// newer of its own last action and the lamp's last command, within `window` seconds.
    pub fn focus_active(&self, t: f64, world: &World, window: u64) -> Option<(String, f64)> {
        let (mut subject, mut at) = (self.focus.subject.clone(), self.focus.at);
        if let Some(lamp_at) = world.lamp_at.filter(|lamp_at| *lamp_at > at) {
            subject = Some("lamp".to_string());
            at = lamp_at;
        }
        let subject = subject?;
        (t - at <= window as f64).then_some((subject, at))
    }

    /// The directional step "again" repeats for `subject` active since `at` (`Focus.last_step`).
    pub fn last_step(
        &self,
        subject: &str,
        at: f64,
        repeats: impl Fn(&str) -> Option<&'static str>,
    ) -> Option<String> {
        let step = self.focus.step.as_deref()?;
        if repeats(step) != Some(subject_word(subject)) {
            return None;
        }
        (at - self.focus.at <= STEP_SLACK_S).then(|| step.to_string())
    }

    /// An action on `subject` ran at `at`.
    pub fn note_focus(&mut self, subject: &str, step: Option<&str>, at: f64) {
        self.focus = Focus {
            subject: Some(subject.to_string()),
            at,
            step: step.map(str::to_string),
        };
    }

    /// A wake or follow session ran a music command at `at` (`Focus.note_music`).
    pub fn note_music(&mut self, at: f64) {
        self.music_at = Some(at);
    }

    /// Whether a music command ran within `window` seconds before `t` (`Focus.music_recent`).
    pub fn music_recent(&self, t: f64, window: u64) -> bool {
        self.music_at.is_some_and(|at| t - at <= window as f64)
    }

    /// A wake or follow session arrived (`FollowChain.heard`): a wake starts the chain again, a
    /// follow session is not counted until its reply has been spoken.
    pub fn heard(&mut self, wake: bool) {
        if wake {
            self.chain = 0;
        }
    }

    /// The state as JSON, for the state file.
    pub fn to_json(&self) -> Value {
        json!({
            "focus": {
                "subject": self.focus.subject,
                "at": self.focus.at,
                "step": self.focus.step,
            },
            "music_at": self.music_at,
            "call_until": self.call_until,
            "call_ended_at": self.call_ended_at,
            "busy_until": self.busy_until,
            "chain": self.chain,
        })
    }

    /// The state in `value`; a missing or mistyped part is its default, so an older or damaged
    /// state file only costs the memory it held.
    pub fn from_json(value: &Value) -> Model {
        let number = |v: &Value| v.as_f64();
        let focus = &value["focus"];
        Model {
            focus: Focus {
                subject: focus["subject"].as_str().map(str::to_string),
                at: number(&focus["at"]).unwrap_or(0.0),
                step: focus["step"].as_str().map(str::to_string),
            },
            music_at: number(&value["music_at"]),
            call_until: number(&value["call_until"]),
            call_ended_at: number(&value["call_ended_at"]),
            busy_until: number(&value["busy_until"]).unwrap_or(0.0),
            chain: value["chain"].as_u64().unwrap_or(0),
        }
    }
}

/// `subject` as the static word `repeatable_subject` returns, so the two compare.
fn subject_word(subject: &str) -> &'static str {
    match subject {
        "lamp" => "lamp",
        "music" => "music",
        "timer" => "timer",
        _ => "",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn repeats(step: &str) -> Option<&'static str> {
        match step {
            "volume_up" | "next" => Some("music"),
            "lamp_brighter" => Some("lamp"),
            _ => None,
        }
    }

    #[test]
    fn the_focus_lasts_its_window_and_the_lamp_file_can_replace_it() {
        let mut m = Model::default();
        let none = World::default();
        assert_eq!(m.focus_active(100.0, &none, 120), None);
        m.note_focus("music", Some("next"), 100.0);
        assert_eq!(
            m.focus_active(150.0, &none, 120),
            Some(("music".into(), 100.0))
        );
        assert_eq!(
            m.focus_active(220.0, &none, 120),
            Some(("music".into(), 100.0))
        );
        assert_eq!(m.focus_active(220.5, &none, 120), None);
        // a lamp command by anyone after the relay's own action takes the focus
        let lamp = World {
            lamp_at: Some(130.0),
            ..World::default()
        };
        assert_eq!(
            m.focus_active(150.0, &lamp, 120),
            Some(("lamp".into(), 130.0))
        );
        // an older one does not
        let old = World {
            lamp_at: Some(90.0),
            ..World::default()
        };
        assert_eq!(
            m.focus_active(150.0, &old, 120),
            Some(("music".into(), 100.0))
        );
    }

    #[test]
    fn a_step_is_repeated_only_for_its_own_subject_and_while_it_is_fresh() {
        let mut m = Model::default();
        m.note_focus("music", Some("volume_up"), 100.0);
        assert_eq!(
            m.last_step("music", 100.0, repeats),
            Some("volume_up".into())
        );
        assert_eq!(
            m.last_step("music", 104.0, repeats),
            Some("volume_up".into())
        );
        assert_eq!(
            m.last_step("music", 106.0, repeats),
            None,
            "the lamp was changed since"
        );
        assert_eq!(m.last_step("lamp", 100.0, repeats), None, "another subject");
        m.note_focus("music", None, 100.0);
        assert_eq!(m.last_step("music", 100.0, repeats), None);
    }

    #[test]
    fn call_mode_comes_from_the_shadows_record_or_a_file_written_before_the_session() {
        let mut m = Model::default();
        let file = |until, written| World {
            call_file: Some(CallFile { until, written }),
            ..World::default()
        };
        assert!(!m.call_on(100.0, &World::default()));
        assert!(m.call_on(100.0, &file(500.0, 90.0)));
        // written after the session: it is that session's own start, or a later one
        assert!(!m.call_on(100.0, &file(500.0, 100.5)));
        // a file that is no longer in the future says nothing
        assert!(!m.call_on(600.0, &file(500.0, 90.0)));
        m.call_until = Some(400.0);
        assert!(m.call_on(100.0, &World::default()));
        assert!(!m.call_on(400.0, &World::default()));
        // after "call's over" an older file is stale
        m.call_until = None;
        m.call_ended_at = Some(200.0);
        assert!(!m.call_on(300.0, &file(500.0, 150.0)));
        assert!(m.call_on(300.0, &file(500.0, 250.0)));
    }

    #[test]
    fn a_wake_starts_the_follow_chain_over_and_a_follow_session_does_not_count() {
        let mut m = Model::default();
        m.heard(false);
        assert_eq!(m.chain, 0, "a follow session adds nothing on arrival");
        m.chain = 2;
        m.heard(false);
        assert_eq!(m.chain, 2, "a follow session leaves it");
        m.heard(true);
        assert_eq!(m.chain, 0);
    }

    #[test]
    fn the_state_survives_a_round_trip_and_a_damaged_file_costs_only_its_memory() {
        let mut m = Model::default();
        m.note_focus("lamp", Some("lamp_brighter"), 12.5);
        m.call_until = Some(99.0);
        m.call_ended_at = Some(50.0);
        m.busy_until = 700.25;
        m.chain = 3;
        assert_eq!(Model::from_json(&m.to_json()), m);
        assert_eq!(Model::from_json(&json!({})), Model::default());
        assert_eq!(Model::from_json(&json!("nonsense")), Model::default());
        assert_eq!(
            Model::from_json(&json!({"chain": "x", "busy_until": null, "focus": 5})),
            Model::default()
        );
    }
}
