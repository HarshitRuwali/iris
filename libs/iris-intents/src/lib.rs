//! The phrase grammar of Iris's local commands: which utterances are a plain command (music,
//! lamp, timers, call mode, thanks, stop) and what they ask for.
//!
//! [`grammar`] holds the grammar tables and the matcher the listener uses to close a capture
//! early.

pub mod grammar;
pub use grammar::{
    bare_opener, closable_prefix, intent_names, live_prefix, match_intent, relay_intent, Intent,
};

/// Words that make a lone utterance with no wake phrase a media command worth acting on. The
/// same set as `MEDIA_WORDS` in the relay's `iris_intents.py`, so a command the relay would
/// accept is never dropped before it gets there.
pub const MEDIA_WORDS: &[&str] = &[
    "song", "songs", "music", "track", "spotify", "player", "playback", "volume", "louder",
    "quieter", "softer",
];

/// How a spooled session came about. `Armed` and `Heard` sessions can be nothing but
/// background audio (a TV), so the relay trusts them less than `Wake` and `Follow`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Origin {
    /// An utterance in the session held a wake phrase.
    Wake,
    /// Opened by speech in the follow window that came after a wake or follow session.
    Follow,
    /// Opened only because the relay's answer window was open.
    Armed,
    /// One lone utterance with no wake phrase, outside any wake or follow window, that is a
    /// short media command. Spooled at once as its own session; it never joins another session
    /// and never opens, extends or closes a window.
    Heard,
}

impl Origin {
    /// The word written to the spool JSON and the SESSION event line.
    pub fn as_str(self) -> &'static str {
        match self {
            Origin::Wake => "wake",
            Origin::Follow => "follow",
            Origin::Armed => "armed",
            Origin::Heard => "heard",
        }
    }
}
