//! The fixed texts a model is given. They are the Python relay's, byte for byte (the parity test
//! compares them), because the model server and Hermes cache what they have seen before. A file of
//! `prompts/` ends in one line break that is no part of the text.

use std::sync::OnceLock;

/// The text of a file of `prompts/`.
macro_rules! text {
    ($name:literal) => {
        crate::prompt::body(include_str!(concat!("prompts/", $name, ".txt")))
    };
}

/// `file` without its closing line break.
fn body(file: &'static str) -> &'static str {
    file.strip_suffix('\n').unwrap_or(file)
}

/// What a voice run is told, with places for the Spotify device.
pub fn instructions(device: &str, device_id: &str, notes: bool) -> String {
    let text = text!("instructions")
        .replace("{device}", device)
        .replace("{device_id}", device_id);
    if notes {
        return format!("{text} {}", text!("context_note"));
    }
    text
}

/// The note with the time `now`, already formatted.
pub fn now_note(now: &str) -> String {
    text!("now_note").replace("{now}", now)
}

/// The fast tier's system prompt: constant for a configuration.
pub fn fast(routed: bool, bridge: bool) -> String {
    static ROUTED: OnceLock<String> = OnceLock::new();
    if !routed {
        return text!("fast_escalate").to_string();
    }
    let prompt = ROUTED
        .get_or_init(|| text!("fast").replace("{usual_commands}", &iris_intents::usual_commands()));
    if bridge {
        return format!("{prompt}\n{}", text!("fast_bridge"));
    }
    prompt.clone()
}

/// The note on a weak wake in a busy room, for the fast tier.
pub fn weak_note() -> &'static str {
    text!("weak_note")
}

/// The same for Hermes, when no fast tier decided.
pub fn weak_hermes_note() -> &'static str {
    text!("weak_hermes_note")
}

/// The note before a follow-up's words on their way to Hermes.
pub fn follow_hermes_note() -> &'static str {
    text!("follow_hermes_note")
}

/// The same when he answers her `question`.
pub fn answer_hermes_note(question: &str) -> String {
    text!("answer_hermes_note").replace("{question}", question)
}

/// She was addressed by name.
pub fn addressed_note() -> &'static str {
    text!("addressed_note")
}

/// A follow-up, for the fast tier.
pub fn follow_note() -> &'static str {
    text!("follow_note")
}

/// The head of the note on what was said in the room.
pub fn room_note() -> &'static str {
    text!("room_note")
}

/// The head of the note on the background jobs, with its closing space.
pub fn background_head() -> String {
    format!("{} ", text!("background_head"))
}

/// What the reference block says of itself; `what` names what is in it.
pub fn reference_note(open: &str, close: &str, what: &str) -> String {
    text!("reference_note")
        .replace("{open}", open)
        .replace("{close}", close)
        .replace("{what}", what)
}
