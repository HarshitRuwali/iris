//! What a short follow-up is about: the subject of the last action, for a while.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use iris_intents::{repeatable_subject, Subject};
use serde_json::Value;

use crate::clock::{lock, Clock};
use crate::files::changed_at;
use crate::rx;
use crate::text::covers;

/// A lamp commanded this much after the relay's own last step was commanded by someone else.
const STEP_SLACK_S: f64 = 5.0;

#[derive(Default)]
struct Last {
    subject: &'static str,
    at: f64,
    step: Option<&'static str>,
    music_at: Option<f64>,
}

/// The focus. The lamp is moved by others too, so its state file counts as a lamp action.
pub struct Focus {
    clock: Arc<dyn Clock>,
    lamp_state: PathBuf,
    window_s: f64,
    music_s: f64,
    last: Mutex<Last>,
}

impl Focus {
    pub fn new(clock: Arc<dyn Clock>, lamp_state: PathBuf, window_s: f64, music_s: f64) -> Focus {
        Focus {
            clock,
            lamp_state,
            window_s,
            music_s,
            last: Mutex::default(),
        }
    }

    /// An action on `subject` ran; `step` when "again" can repeat it.
    pub fn note(&self, subject: &'static str, step: Option<&'static str>) {
        let mut last = lock(&self.last);
        (last.subject, last.at, last.step) = (subject, self.clock.now(), step);
    }

    /// A wake or follow session ran a music command.
    pub fn note_music(&self) {
        lock(&self.last).music_at = Some(self.clock.now());
    }

    pub fn music_recent(&self) -> bool {
        let at = lock(&self.last).music_at;
        at.is_some_and(|at| self.clock.now() - at <= self.music_s)
    }

    /// The subject in force and the step "again" repeats; `None` when there is none, or Hermes
    /// was asked last.
    pub fn active(&self) -> Option<(Subject, Option<&'static str>)> {
        let last = lock(&self.last);
        let lamp_at = changed_at(&self.lamp_state).unwrap_or(0.0);
        let (subject, at) = if lamp_at > last.at {
            ("lamp", lamp_at)
        } else {
            (last.subject, last.at)
        };
        if self.clock.now() - at > self.window_s {
            return None;
        }
        let subject = Subject::parse(subject)?;
        let step = last
            .step
            .filter(|s| repeatable_subject(s) == Some(subject) && at - last.at <= STEP_SLACK_S);
        Some((subject, step))
    }

    fn lamp(&self) -> Value {
        let text = std::fs::read_to_string(&self.lamp_state).unwrap_or_default();
        serde_json::from_str(&text).unwrap_or_default()
    }

    /// Whether the lamp was last put in a party or music mode.
    pub fn lamp_in_party(&self) -> bool {
        let lamp = self.lamp();
        let set = |key: &str| lamp.get(key).is_some_and(iris_pyjson::truthy);
        set("mode") && set("power")
    }

    /// The lamp's line for the fast tier, `""` when its state cannot be read.
    pub fn lamp_sentence(&self) -> String {
        let lamp = self.lamp();
        let set = |key: &&str| lamp.get(*key).is_some_and(iris_pyjson::truthy);
        if lamp.get("power").is_none() {
            return String::new();
        }
        if !set(&"power") {
            return "Lamp: off.".to_string();
        }
        let mut parts = vec!["on".to_string()];
        let look = ["mode", "preset"].iter().find(|k| set(k));
        let look = look.and_then(|k| lamp.get(*k)?.as_str());
        parts.extend(
            look.filter(|l| covers(rx!(r"[\w -]{1,30}"), l))
                .map(str::to_string),
        );
        let level = lamp.get("brightness").and_then(Value::as_f64);
        parts.extend(level.map(|l| format!("brightness {:.0}", l.trunc())));
        format!("Lamp: {}.", parts.join(", "))
    }
}
