//! The usual commands: the short reference the relay's fast tier carries in its prompt, which
//! intents a guess ("Did you mean ...?") may be, and how a matched command relates to the words
//! that were said (`REFERENCE`, `usual_commands`, `reference_intent`, `rewrite_of` and
//! `transport_or_volume` in `iris_intents.py`).
//!
//! The text of [`usual_commands`] goes into a prompt that a model server caches, so it has to be
//! the same bytes as the Python relay's: the parity test compares them.

use serde_json::Value;

use crate::aliases::{Aliases, BUILTIN};
use crate::context::subject_of;
use crate::grammar::exact_row;
use crate::matcher::{Intent, Matcher};
use crate::text::normalize;
use crate::{LearnedAliases, Origin, Subject};

/// One command of the reference: its intent, the phrase shown and an utterance the matcher must
/// read as that intent.
type Entry = (&'static str, &'static str, &'static str);

const MUSIC: &[Entry] = &[
    ("pause", "pause", "pause the music"),
    ("resume", "resume", "resume the music"),
    ("next", "next", "next song"),
    ("previous", "previous", "previous song"),
    ("now_playing", "what's playing", "what is playing"),
    ("volume_up", "volume up", "volume up"),
    ("volume_down", "volume down", "volume down"),
    ("set_volume", "volume 40", "set volume to 40"),
    ("mute", "mute", "mute"),
    ("play_music", "play music", "play some music"),
    ("play_named", "play <song>", "play hotel california"),
    (
        "play_artist",
        "play music by <artist>",
        "play music by metallica",
    ),
];
const LAMP: &[Entry] = &[
    ("lamp_on", "on", "lamp on"),
    ("lamp_off", "off", "lamp off"),
    ("lamp_brighter", "brighter", "lamp brighter"),
    ("lamp_dimmer", "dimmer", "lamp dimmer"),
    ("lamp_look", "warm, red", "lamp warm"),
    (
        "lamp_party",
        "party, disco, rainbow mode",
        "lamp party mode",
    ),
];
const TIMERS: &[Entry] = &[
    (
        "timer_set",
        "timer for 5 minutes",
        "set a timer for 5 minutes",
    ),
    ("timer_cancel", "cancel the timer", "cancel the timer"),
    ("timer_left", "time left", "how long is left on the timer"),
];
const ALSO: &[Entry] = &[
    ("time", "what time is it", "what time is it"),
    ("date", "what's the date", "what is the date"),
    ("stop_speech", "stop talking", "stop talking"),
];
/// The families of the reference, in the order they are shown.
const REFERENCE: &[(&str, &[Entry])] = &[
    ("Music commands", MUSIC),
    ("Lamp commands", LAMP),
    ("Timers", TIMERS),
    ("Also", ALSO),
];

/// The command whose misheard words are shown, the bent words shown for a pause that lost its
/// first sound, and how many of the former.
const SOUND_ALIKE_TARGET: &str = "lamp";
const SOUND_ALIKE_BENT: [&str; 2] = ["person", "puzzle"];
const SOUND_ALIKE_MOST: usize = 2;

const VOLUME_INTENTS: &[&str] = &["volume_up", "volume_down", "set_volume", "mute", "unmute"];

/// Whether `name` is one of the usual local commands the reference lists.
pub fn is_reference(name: &str) -> bool {
    REFERENCE
        .iter()
        .flat_map(|(_, entries)| entries.iter())
        .any(|(n, _, _)| *n == name)
}

/// The words of the JSON list `key` of `entry`.
fn words_of<'a>(entry: &'a Value, key: &str) -> Vec<&'a str> {
    let list = entry.get(key).and_then(Value::as_array);
    list.into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect()
}

/// The sound-alike line: the misheard words of the lamp, then the bent pause.
fn sound_alikes() -> String {
    let raw: Value = serde_json::from_str(BUILTIN).unwrap_or_default();
    let mut parts = Vec::new();
    let mut heard: Vec<&str> = Aliases::embedded()
        .replacements()
        .filter(|(k, v)| *v == SOUND_ALIKE_TARGET && !k.contains(' '))
        .map(|(k, _)| k)
        .collect();
    // the order of the file, which the table does not keep
    heard.sort_by_key(|k| BUILTIN.find(&format!("\"{k}\":")));
    heard.truncate(SOUND_ALIKE_MOST);
    if !heard.is_empty() {
        parts.push(format!("{} = {SOUND_ALIKE_TARGET}", heard.join(", ")));
    }
    let bent = raw.get("bent").and_then(Value::as_array);
    for entry in bent.into_iter().flatten() {
        let listed = words_of(entry, "heard");
        let shown: Vec<String> = SOUND_ALIKE_BENT
            .iter()
            .filter(|w| listed.contains(w))
            .map(|w| format!("{w} songs"))
            .collect();
        let to = entry.get("to").and_then(Value::as_str).unwrap_or("");
        let pauses = normalize(to) == "pause the music";
        if !shown.is_empty() && words_of(entry, "objects").contains(&"songs") && pauses {
            parts.push(format!(
                "{} = pause the music (while music plays)",
                shown.join(", ")
            ));
        }
    }
    parts.join("; ")
}

/// The reference as the fast tier's prompt holds it: one line per family with the phrases the
/// matcher still reads as their intent, then the sound-alikes. The same bytes on every call.
pub fn usual_commands() -> String {
    let matcher = Matcher::builtin(LearnedAliases::none());
    let mut lines = Vec::new();
    for (family, entries) in REFERENCE {
        let shown: Vec<&str> = entries
            .iter()
            .filter(|(name, _, sample)| {
                let found = matcher.matches(sample, Origin::Wake, false);
                found.is_some_and(|i| i.name == *name)
            })
            .map(|(_, phrase, _)| *phrase)
            .collect();
        if !shown.is_empty() {
            lines.push(format!("{family}: {}.", shown.join(", ")));
        }
    }
    let alikes = sound_alikes();
    if !alikes.is_empty() {
        lines.push(format!("Sound-alikes: {alikes}."));
    }
    lines.join("\n")
}

impl Matcher {
    /// The intent `text` is when it is one of the usual commands (matched as a wake session
    /// would be), else `None`: what a "Did you mean ...?" guess may be.
    pub fn reference_intent(&self, text: &str) -> Option<Intent> {
        self.matches(text, Origin::Wake, false)
            .filter(|i| is_reference(i.name))
    }
}

/// The words `intent` was matched on when they are not the words said (an alias, a repaired
/// lamp look, a bent or learned command), `None` when it stands on `text` as said.
pub fn rewrite_of(text: &str, intent: Option<&Intent>) -> Option<String> {
    let core = normalize(text);
    let intent = intent?;
    if core.is_empty() {
        return None;
    }
    let toks: Vec<&str> = core.split(' ').collect();
    if exact_row(&toks, |_| true).is_some() || intent.text.is_empty() || intent.text == core {
        return None;
    }
    Some(intent.text.clone())
}

/// The family of an intent name, to tell an undo from a new command: `volume` or `transport` for
/// the music ones, the subject for the lamp and the timers, else the name itself.
pub fn transport_or_volume(name: &str) -> &str {
    match subject_of_name(name) {
        Some(Subject::Music) if VOLUME_INTENTS.contains(&name) => "volume",
        Some(Subject::Music) => "transport",
        Some(subject) => subject.as_str(),
        None => name,
    }
}

/// [`subject_of`] for a bare intent name.
fn subject_of_name(name: &str) -> Option<Subject> {
    let known = crate::grammar::intent_names()
        .into_iter()
        .chain(["timer_add"])
        .find(|n| *n == name)?;
    subject_of(&Intent {
        name: known,
        args: Default::default(),
        text: String::new(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_guess_is_a_usual_command_and_nothing_else() {
        let m = Matcher::builtin(LearnedAliases::none());
        let name = |t: &str| m.reference_intent(t).map(|i| i.name);
        assert_eq!(name("next song"), Some("next"));
        assert_eq!(name("lamb off"), Some("lamp_off"));
        assert_eq!(name("good night"), None);
        assert_eq!(name("unmute"), None);
        assert_eq!(name("what is the weather"), None);
    }

    #[test]
    fn only_a_command_read_through_an_alias_is_a_rewrite() {
        let m = Matcher::builtin(LearnedAliases::none());
        let said = |t: &str| rewrite_of(t, m.matches(t, Origin::Wake, true).as_ref());
        assert_eq!(said("lamb off").as_deref(), Some("lamp off"));
        assert_eq!(said("lamp off"), None);
        assert_eq!(said("tell me a joke"), None);
        assert_eq!(said("person songs").as_deref(), Some("pause the music"));
    }

    #[test]
    fn families_tell_an_undo_from_a_new_command() {
        assert_eq!(transport_or_volume("mute"), "volume");
        assert_eq!(transport_or_volume("next"), "transport");
        assert_eq!(transport_or_volume("lamp_on"), "lamp");
        assert_eq!(transport_or_volume("timer_add"), "timer");
        assert_eq!(transport_or_volume("thanks"), "thanks");
    }

    #[test]
    fn every_line_of_the_reference_is_there() {
        let text = usual_commands();
        assert!(
            text.starts_with("Music commands: pause, resume, next,"),
            "{text}"
        );
        assert!(text.ends_with(
            "Sound-alikes: lamb, lump = lamp; person songs, puzzle songs = pause the music \
             (while music plays)."
        ));
        assert_eq!(text.lines().count(), 5);
    }
}
