//! The phrase grammar of Iris's local commands: which utterances are a plain command (music,
//! lamp, timers, call mode, thanks, stop) and what they ask for.
//!
//! The grammar is written once, in [`grammar`] (the rows and their patterns, and the engine
//! that reads them), and read in two ways:
//!
//! - exactly, as the relay's Python module `iris_intents.py` reads it: [`Matcher::matches`] is
//!   its `match`, with the alias table ([`aliases`]), the learned aliases ([`learned`]), the
//!   one-edit repair of a look name (`lamp.rs`), the follow-ups that depend on the last action
//!   ([`context`]) and the origin rules and the check of the listener's intent ([`listener`]).
//!   A parity run (`test_intents_parity.py` of the relay, against the `iris-intents-match`
//!   command) holds every answer equal to the Python module's;
//! - for a partial transcript, as the listener reads it to close a capture early
//!   ([`match_intent`], [`relay_intent`], [`live_prefix`], [`closable_prefix`]), with a one-edit
//!   slip allowed in a command word.
//!
//! Both read the text [`normalize`] returns. The word lists the slots take ([`LOOKS`],
//! [`PARTY_MODES`], [`HEARD_OK`], ...) are public; the crate reads no environment and starts no
//! process.

pub mod aliases;
mod barge;
pub mod context;
pub mod grammar;
mod lamp;
pub mod learned;
pub mod listener;
pub mod matcher;
pub mod phrases;
#[cfg(test)]
mod properties;
mod reference;
pub mod text;
pub mod unicode;
pub use aliases::{AliasError, Aliases};
pub use barge::{barge_phrase, BargePhrase};
pub use context::{context_match, repeatable_subject, short_unmatched, subject_of, Subject};
pub use grammar::{
    bare_opener, closable_prefix, intent_names, live_prefix, match_intent, relay_intent,
    starts_another, Intent as EarlyIntent, HEARD_IN_CONTEXT, HEARD_OK, LOOKS,
    MUSIC_CONTEXT_INTENTS, NIGHT_LOOKS, NUMBER_WORDS, PARTY_MODES, UNITS,
};
pub use learned::{LearnedAliases, LearnedEntry, LEARNED_NAME};
pub use listener::{
    call_minutes, duration_seconds, intent_problem, listener_intent, missing_arg, origin_refusal,
};
pub use matcher::{allowed, has_media_word, Intent, Matcher};
pub use reference::{is_reference, rewrite_of, transport_or_volume, usual_commands};
pub use text::normalize;

/// Words that make a lone utterance with no wake phrase a media command worth acting on. The
/// same set as `MEDIA_WORDS` in the relay's `iris_intents.py`, so a command the relay would
/// accept is never dropped before it gets there.
pub const MEDIA_WORDS: &[&str] = &[
    "song", "songs", "music", "track", "spotify", "player", "playback", "volume", "louder",
    "quieter", "softer", "playlist",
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
    /// The origin written `word` (`wake`, `follow`, `armed` or `heard`), if it is one.
    pub fn parse(word: &str) -> Option<Origin> {
        [Origin::Wake, Origin::Follow, Origin::Armed, Origin::Heard]
            .into_iter()
            .find(|o| o.as_str() == word)
    }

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
