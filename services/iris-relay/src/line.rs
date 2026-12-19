//! The line the shadow prints for each session, and the reading of it back.
//!
//! One line per session on standard output, every field always present, in this order:
//!
//! ```text
//! shadow: session=<ms> taken=<unix s> origin=<o> test=<yes|no> wake=<name|weak|-> name_at=<p|none>
//!   busy=<n> call=<on|off> gate=<g> chain=<n> route=<r> intent=<names> args=<json> if_playing=<x>
//!   listener=<l> agree=<yes|no|-> answer=<yes|no|none> text_len=<n> words=<n>
//! ```
//!
//! (all on one line, separated by single spaces). The transcript is never in it: only lengths,
//! intent names, and arguments with their free text replaced by its length.
//!
//! | Field | Meaning |
//! |---|---|
//! | `session` | the milliseconds in the file name, which is the session's id |
//! | `taken` | unix seconds at which the relay took the file (its change time), `0` when unknown |
//! | `origin` | `wake`, `follow`, `armed` or `heard`; `-` for a file that is no session |
//! | `test` | the json said `"test": true` (or any truthy value) |
//! | `wake` | `name` or `weak` for a `wake` session, `-` for any other origin |
//! | `name_at` | where her name stood: `alone`, `first`, `last`, or `none` |
//! | `busy` | the json's `busy` count |
//! | `call` | call mode as the shadow models it at that moment: `on` or `off` |
//! | `gate` | why the voiceprint gate would judge the session: `busy`, `weak`, `name-first`, `name-last`, `no-wake` (a `heard` or `armed` session that would run a playlist request), `none` (not judged) or `off` (the gate is switched off); the shadow never scores |
//! | `chain` | follow-ups answered in a row, after this session: only a wake or a local command changes it here (it starts it again); the relay adds one when a spoken reply to a follow session ends, which the shadow does not see |
//! | `route` | what the relay does with it, see below |
//! | `intent` | the local command or commands (joined by `+`) the session means, `none` |
//! | `args` | their arguments as JSON: an object (one command) or a list (several), `-` for none; a free-text argument (`q`, `what`) shows its length |
//! | `if_playing` | `same`, or `<route>:<intent>` when the answer differs while music plays |
//! | `listener` | the listener's own `intent`: `none`, its name, `ignored:<why>`, or `skipped` (the focus decided first) |
//! | `agree` | whether the relay's own matcher finds the listener's intent: `yes`, `no`, `-` when not asked |
//! | `answer` | `yes` or `no` when the words would answer an open question, `none` otherwise |
//! | `text_len`, `words` | the length in characters and the number of words |
//!
//! `route` is `local` (one command), `compound` (several), `ask` (a garbled follow-up gets one
//! short question), `fast` (handed to the fast tier, where a model reply decides what follows;
//! the shadow stops there), `gateway` (the fast tier is off: straight to Hermes),
//! `dropped:call`, `dropped:no-command`, `skipped:filler`, `announce` (or
//! `announce:dropped:<why>`, `announce:test`), `unreadable:<why>`, or `gone` (the file vanished
//! between the listing and the read, which means the relay deleted it: a session it dropped). A
//! session with `"test": true` has `test:` before its route.

use std::collections::HashMap;
use std::fmt::Write as _;

/// The prefix of every line.
pub const PREFIX: &str = "shadow: ";

/// The keys of a line, in the order they are written.
pub const KEYS: [&str; 19] = [
    "session",
    "taken",
    "origin",
    "test",
    "wake",
    "name_at",
    "busy",
    "call",
    "gate",
    "chain",
    "route",
    "intent",
    "args",
    "if_playing",
    "listener",
    "agree",
    "answer",
    "text_len",
    "words",
];

/// One session's line.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ShadowLine {
    /// The milliseconds in the file name.
    pub session: u64,
    /// Unix seconds at which the relay took the file, 0 when unknown.
    pub taken: u64,
    /// The origin, or `-`.
    pub origin: String,
    /// `yes`, `no`, or `-`.
    pub test: String,
    /// `name`, `weak` or `-`.
    pub wake: String,
    /// `alone`, `first`, `last`, `none` or `-`.
    pub name_at: String,
    /// The `busy` count.
    pub busy: u64,
    /// `on`, `off` or `-`.
    pub call: String,
    /// The gate's reason, `none`, `off` or `-`.
    pub gate: String,
    /// The follow chain count after the session (see the module documentation).
    pub chain: u64,
    /// The route, see the module documentation.
    pub route: String,
    /// The intent names joined by `+`, or `none`.
    pub intent: String,
    /// The arguments as JSON without spaces, or `-`.
    pub args: String,
    /// `same` or `<route>:<intent>`.
    pub if_playing: String,
    /// The listener's intent: `none`, a name, `ignored:<why>`, `skipped`.
    pub listener: String,
    /// `yes`, `no` or `-`.
    pub agree: String,
    /// `yes`, `no` or `none`.
    pub answer: String,
    /// The text length in characters.
    pub text_len: u64,
    /// The number of words.
    pub words: u64,
}

impl ShadowLine {
    /// A line for a file that says nothing about a session: every other field is `-` or 0.
    pub fn bare(session: u64, taken: u64, route: &str) -> ShadowLine {
        let dash = || "-".to_string();
        ShadowLine {
            session,
            taken,
            origin: dash(),
            test: dash(),
            wake: dash(),
            name_at: dash(),
            busy: 0,
            call: dash(),
            gate: dash(),
            chain: 0,
            route: route.to_string(),
            intent: "none".to_string(),
            args: dash(),
            if_playing: "same".to_string(),
            listener: "none".to_string(),
            agree: dash(),
            answer: "none".to_string(),
            text_len: 0,
            words: 0,
        }
    }

    /// The line as printed, without a newline.
    pub fn render(&self) -> String {
        let mut out = String::from(PREFIX);
        let fields: [(&str, String); 19] = [
            ("session", self.session.to_string()),
            ("taken", self.taken.to_string()),
            ("origin", self.origin.clone()),
            ("test", self.test.clone()),
            ("wake", self.wake.clone()),
            ("name_at", self.name_at.clone()),
            ("busy", self.busy.to_string()),
            ("call", self.call.clone()),
            ("gate", self.gate.clone()),
            ("chain", self.chain.to_string()),
            ("route", self.route.clone()),
            ("intent", self.intent.clone()),
            ("args", self.args.clone()),
            ("if_playing", self.if_playing.clone()),
            ("listener", self.listener.clone()),
            ("agree", self.agree.clone()),
            ("answer", self.answer.clone()),
            ("text_len", self.text_len.to_string()),
            ("words", self.words.to_string()),
        ];
        for (i, (key, value)) in fields.iter().enumerate() {
            if i > 0 {
                out.push(' ');
            }
            let _ = write!(out, "{key}={value}");
        }
        out
    }

    /// Read a line back. `None` when `line` is not a shadow line or lacks a field; a field this
    /// version does not know is ignored, so a later version's line still reads.
    pub fn parse(line: &str) -> Option<ShadowLine> {
        let rest = line.trim().strip_prefix(PREFIX)?;
        let by_key: HashMap<&str, &str> = rest
            .split(' ')
            .filter_map(|kv| kv.split_once('='))
            .collect();
        let values: Vec<&str> = KEYS
            .iter()
            .map(|key| by_key.get(key).copied())
            .collect::<Option<_>>()?;
        ShadowLine::from_values(&values)
    }

    /// The line made of the values of [`KEYS`], in that order; `None` when a number is not one.
    fn from_values(values: &[&str]) -> Option<ShadowLine> {
        let [session, taken, origin, test, wake, name_at, busy, call, gate, chain, route, intent, args, if_playing, listener, agree, answer, text_len, words]: [&str; 19] =
            values.try_into().ok()?;
        let number = |value: &str| value.parse::<u64>().ok();
        let text = |value: &str| value.to_string();
        Some(ShadowLine {
            session: number(session)?,
            taken: number(taken)?,
            origin: text(origin),
            test: text(test),
            wake: text(wake),
            name_at: text(name_at),
            busy: number(busy)?,
            call: text(call),
            gate: text(gate),
            chain: number(chain)?,
            route: text(route),
            intent: text(intent),
            args: text(args),
            if_playing: text(if_playing),
            listener: text(listener),
            agree: text(agree),
            answer: text(answer),
            text_len: number(text_len)?,
            words: number(words)?,
        })
    }
}

/// A free-form phrase from the relay's own wording turned into one word for a field:
/// `no media word` becomes `no-media-word`.
pub fn one_word(phrase: &str) -> String {
    phrase.split_whitespace().collect::<Vec<_>>().join("-")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample() -> ShadowLine {
        ShadowLine {
            session: 1_700_000_000_123,
            taken: 1_700_000_001,
            origin: "wake".into(),
            test: "no".into(),
            wake: "name".into(),
            name_at: "first".into(),
            busy: 2,
            call: "off".into(),
            gate: "name-first".into(),
            chain: 0,
            route: "local".into(),
            intent: "timer_set".into(),
            args: r#"{"n":"5","u":"minutes"}"#.into(),
            if_playing: "same".into(),
            listener: "timer_set".into(),
            agree: "yes".into(),
            answer: "none".into(),
            text_len: 31,
            words: 6,
        }
    }

    #[test]
    fn a_line_has_every_field_in_a_fixed_order_and_reads_back() {
        let line = sample();
        let shown = line.render();
        assert_eq!(
            shown,
            "shadow: session=1700000000123 taken=1700000001 origin=wake test=no wake=name \
             name_at=first busy=2 call=off gate=name-first chain=0 route=local \
             intent=timer_set args={\"n\":\"5\",\"u\":\"minutes\"} if_playing=same \
             listener=timer_set agree=yes answer=none text_len=31 words=6"
        );
        assert!(!shown.contains('\n'));
        assert_eq!(ShadowLine::parse(&shown), Some(line));
    }

    #[test]
    fn the_rendered_keys_are_the_key_list_in_order() {
        let shown = sample().render();
        let keys: Vec<&str> = shown
            .strip_prefix(PREFIX)
            .unwrap_or_default()
            .split(' ')
            .filter_map(|kv| kv.split_once('=').map(|(k, _)| k))
            .collect();
        assert_eq!(keys, KEYS);
    }

    #[test]
    fn a_bare_line_reads_back_too() {
        let line = ShadowLine::bare(5, 0, "gone");
        assert_eq!(ShadowLine::parse(&line.render()), Some(line));
    }

    #[test]
    fn a_line_from_a_later_version_with_more_fields_still_reads() {
        let shown = format!("{} extra=1 other=x", sample().render());
        assert_eq!(ShadowLine::parse(&shown), Some(sample()));
    }

    #[test]
    fn anything_else_is_not_a_shadow_line() {
        for text in [
            "",
            "12:00:01 session (5 chars)",
            "shadow: session=1",
            "shadow: session=x taken=1",
            "shadow session=1",
        ] {
            assert_eq!(ShadowLine::parse(text), None, "{text:?}");
        }
        let missing = sample().render().replace(" words=6", "");
        assert_eq!(ShadowLine::parse(&missing), None);
    }

    #[test]
    fn a_phrase_becomes_one_word() {
        assert_eq!(one_word("no media word"), "no-media-word");
        assert_eq!(one_word("origin"), "origin");
        assert_eq!(one_word(""), "");
    }
}
