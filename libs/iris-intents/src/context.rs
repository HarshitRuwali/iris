//! Follow-ups that depend on what was just done ("chill", "brighter", "next", "add five
//! minutes", "again", and a "stop" that means the party or the music): the relay's
//! `context_match`. They are not in the grammar's table: they run only while the relay's focus
//! (the subject of the last action: the lamp, the music or a timer) has not expired, and only
//! in a wake or follow session, since one without a wake phrase may be the TV. While the lamp
//! is the focus a lamp phrase is read with the aliases applied (`aliases.json`: "chilly",
//! "disco more") and its look names matched one edit away (`lamp.rs`).

use std::sync::OnceLock;

use crate::aliases::Aliases;
use crate::grammar::{first_pattern, parse, Args, Node};
use crate::lamp::fuzzy_lamp;
use crate::matcher::Intent;
use crate::text::normalize;
use crate::Origin;

/// What the relay's focus is on, and so what a follow-up means.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Subject {
    Lamp,
    Music,
    Timer,
}

impl Subject {
    /// The subject named `word` (`lamp`, `music` or `timer`), if it is one.
    pub fn parse(word: &str) -> Option<Subject> {
        match word {
            "lamp" => Some(Subject::Lamp),
            "music" => Some(Subject::Music),
            "timer" => Some(Subject::Timer),
            _ => None,
        }
    }

    /// The word the relay uses for the subject.
    pub fn as_str(self) -> &'static str {
        match self {
            Subject::Lamp => "lamp",
            Subject::Music => "music",
            Subject::Timer => "timer",
        }
    }

    /// The one short question to ask for a garbled follow-up about this subject.
    pub fn prompt(self) -> &'static str {
        match self {
            Subject::Lamp => "Which light setting?",
            Subject::Music => "Louder or quieter?",
            Subject::Timer => "Sorry, what about the timer?",
        }
    }
}

/// The music intents.
const MUSIC_INTENTS: &[&str] = &[
    "pause",
    "resume",
    "play_music",
    "play_named",
    "play_artist",
    "play_playlist",
    "next",
    "previous",
    "now_playing",
    "volume_up",
    "volume_down",
    "set_volume",
    "mute",
    "unmute",
];
/// The timer intents (`timer_add` is only ever a follow-up).
const TIMER_INTENTS: &[&str] = &["timer_set", "timer_cancel", "timer_left", "timer_add"];

/// The subject an intent acts on: what the relay's focus becomes when a local handler ran it.
pub fn subject_of(intent: &Intent) -> Option<Subject> {
    let name = intent.name;
    if name.starts_with("lamp_") {
        Some(Subject::Lamp)
    } else if MUSIC_INTENTS.contains(&name) {
        Some(Subject::Music)
    } else if TIMER_INTENTS.contains(&name) {
        Some(Subject::Timer)
    } else {
        None
    }
}

/// What "again", "more" and "a bit more" repeat: the intent names that are a directional step,
/// with the subject each belongs to.
const REPEATABLE: &[(&str, Subject)] = &[
    ("volume_up", Subject::Music),
    ("volume_down", Subject::Music),
    ("next", Subject::Music),
    ("previous", Subject::Music),
    ("lamp_brighter", Subject::Lamp),
    ("lamp_dimmer", Subject::Lamp),
];

/// The subject of a directional step that "again" can repeat, or `None` for any other intent.
pub fn repeatable_subject(name: &str) -> Option<Subject> {
    REPEATABLE.iter().find(|(n, _)| *n == name).map(|(_, s)| *s)
}

/// Words that may come before a follow-up and say nothing: "now louder", "and then next".
const NOW: &[&str] = &["now", "and", "then"];
/// The verbs a value may follow: "make it red", "set it to 40 percent", "go to disco".
const VERBS: &[&[&str]] = &[
    &["make", "it"],
    &["set", "it", "to"],
    &["set", "it"],
    &["change", "it", "to"],
    &["change", "to"],
    &["switch", "it", "to"],
    &["switch", "to"],
    &["go", "to"],
    &["go"],
];

/// Where a row's patterns apply: after the filler words alone, or after a verb too.
#[derive(Clone, Copy)]
enum Lead {
    Plain,
    Verb,
}

/// A follow-up row: what it means for a subject.
struct Row {
    subject: Subject,
    /// The intent it produces.
    name: &'static str,
    /// Patterns in the order the relay tries them: the bare and plain ones after the filler
    /// words, then the bare and verbed ones after a verb.
    patterns: Vec<(Lead, Vec<Node>)>,
    /// Arguments the row supplies whatever was said.
    fixed: &'static [(&'static str, &'static str)],
}

/// The source of a [`Row`]: `bare` patterns are a command said alone or after a verb, `verbed`
/// ones only after a verb, `plain` ones only alone (after a verb they would mean something
/// else: "go on").
struct Spec {
    subject: Subject,
    name: &'static str,
    bare: &'static [&'static str],
    verbed: &'static [&'static str],
    plain: &'static [&'static str],
    fixed: &'static [(&'static str, &'static str)],
}

const NO: &[&str] = &[];
const LAMP: Subject = Subject::Lamp;
const MUSIC: Subject = Subject::Music;
const TIMER: Subject = Subject::Timer;

/// The follow-up rows, in the relay's order (`CONTEXT_ROWS`).
const SPECS: &[Spec] = &[
    // the lamp: a look, a party mode, brightness, power, "normal"
    Spec {
        subject: LAMP,
        name: "lamp_look",
        bare: &["(back to)? {blook}"],
        verbed: &["{look}"],
        plain: NO,
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_look",
        bare: NO,
        verbed: NO,
        plain: &[
            "(back to|go back to|return to|reset to)? (the)? (normal|default|usual)",
            "reset (it)?",
        ],
        fixed: &[("look", "default")],
    },
    Spec {
        subject: LAMP,
        name: "lamp_party",
        bare: &["(the)? {pmode} (mode)?"],
        verbed: NO,
        plain: NO,
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_brighter",
        bare: &["$LITTLE (much)? brighter (it)?", "brighten (it)? (up)?"],
        verbed: NO,
        plain: NO,
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_dimmer",
        bare: &["$LITTLE (much)? (dimmer|darker) (it)?", "dim (it)? (down)?"],
        verbed: NO,
        plain: NO,
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_level",
        bare: &["{pct} percent"],
        verbed: &["{pct}"],
        plain: &["(brightness)? (to|at)? {pct} percent", "brightness {pct}"],
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_on",
        bare: NO,
        verbed: NO,
        plain: &["(turn|switch|put)? (it)? on", "(turn|switch|put) on"],
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_off",
        bare: NO,
        verbed: NO,
        plain: &["(turn|switch|put)? (it)? off", "(turn|switch|put) off"],
        fixed: &[],
    },
    Spec {
        subject: LAMP,
        name: "lamp_music",
        bare: NO,
        verbed: NO,
        plain: &["music mode (on)?"],
        fixed: &[],
    },
    // the music: more of the same, or the neighbouring track
    Spec {
        subject: MUSIC,
        name: "next",
        bare: NO,
        verbed: NO,
        plain: &[
            "another (one)?",
            "next (one)?",
            "skip (it)?",
            "something else",
        ],
        fixed: &[],
    },
    Spec {
        subject: MUSIC,
        name: "previous",
        bare: NO,
        verbed: NO,
        plain: &["back", "go back", "previous (one)?", "(the)? last one"],
        fixed: &[],
    },
    Spec {
        subject: MUSIC,
        name: "volume_up",
        bare: NO,
        verbed: NO,
        plain: &["up", "much louder", "turn it up (more|again)"],
        fixed: &[],
    },
    Spec {
        subject: MUSIC,
        name: "volume_down",
        bare: NO,
        verbed: NO,
        plain: &["down", "much quieter", "turn it down (more|again)"],
        fixed: &[],
    },
    // the timer: add time, cancel it, how long is left
    Spec {
        subject: TIMER,
        name: "timer_add",
        bare: NO,
        verbed: NO,
        plain: &[
            "(add|plus|give it|extend it by|extend by|another) $DUR (more|extra|longer)?",
            "$DUR (more|extra|longer)",
        ],
        fixed: &[],
    },
    Spec {
        subject: TIMER,
        name: "timer_cancel",
        bare: NO,
        verbed: NO,
        plain: &["(cancel|delete|clear|stop|forget) (it|that|them)?"],
        fixed: &[],
    },
    Spec {
        subject: TIMER,
        name: "timer_left",
        bare: NO,
        verbed: NO,
        plain: &[
            "how (long|much longer|much time) (is)? (left|remaining|to go)?",
            "time (left|remaining)",
            "how long to go",
        ],
        fixed: &[],
    },
];

fn rows() -> &'static [Row] {
    static ROWS: OnceLock<Vec<Row>> = OnceLock::new();
    ROWS.get_or_init(|| {
        let parsed = |lead: Lead, patterns: &[&str]| -> Vec<(Lead, Vec<Node>)> {
            patterns.iter().map(|p| (lead, parse(p))).collect()
        };
        SPECS
            .iter()
            .map(|s| Row {
                subject: s.subject,
                name: s.name,
                patterns: [
                    parsed(Lead::Plain, s.bare),
                    parsed(Lead::Plain, s.plain),
                    parsed(Lead::Verb, s.bare),
                    parsed(Lead::Verb, s.verbed),
                ]
                .concat(),
                fixed: s.fixed,
            })
            .collect()
    })
}

/// "stop", "stop it" or "stop that".
fn stop_pattern() -> &'static [Vec<Node>] {
    static STOP: OnceLock<Vec<Vec<Node>>> = OnceLock::new();
    STOP.get_or_init(|| vec![parse("stop (it|that)?")])
}

/// What asks for "again": "more", "once more", "a bit more".
fn repeat_pattern() -> &'static [Vec<Node>] {
    static REPEAT: OnceLock<Vec<Vec<Node>>> = OnceLock::new();
    REPEAT.get_or_init(|| {
        vec![parse(
            "(again|more|even more|once more|one more time|(a)? (bit|little) (bit)? more)",
        )]
    })
}

/// The [`Args`] of the first of `patterns` that covers all of `toks` once the filler words
/// (and, for [`Lead::Verb`], a verb) are taken off the front; the most filler words first.
fn lead_match(patterns: &[(Lead, Vec<Node>)], toks: &[&str]) -> Option<Args> {
    let fillers = toks.iter().take_while(|w| NOW.contains(w)).count();
    patterns.iter().find_map(|(lead, nodes)| {
        let one = std::slice::from_ref(nodes);
        (0..=fillers).rev().find_map(|skip| {
            let rest = toks.get(skip..)?;
            match lead {
                Lead::Plain => first_pattern(one, rest),
                Lead::Verb => VERBS.iter().find_map(|verb| {
                    let after = rest.strip_prefix(*verb)?;
                    first_pattern(one, after)
                }),
            }
        })
    })
}

/// Whether the filler words and then `patterns` cover all of `toks`.
fn plain_cover(patterns: &[Vec<Node>], toks: &[&str]) -> bool {
    let fillers = toks.iter().take_while(|w| NOW.contains(w)).count();
    (0..=fillers).rev().any(|skip| {
        toks.get(skip..)
            .and_then(|rest| first_pattern(patterns, rest))
            .is_some()
    })
}

/// What "stop" means in the focus: end the lamp's party or music mode (only while it is in
/// one), pause the music; `None` leaves it to the global rows (cut off speech).
fn stop_intent(core: &str, subject: Subject, lamp_party: bool) -> Option<Intent> {
    let name = match subject {
        Subject::Lamp if lamp_party => "lamp_party_stop",
        Subject::Music => "pause",
        _ => return None,
    };
    Some(Intent::new(name, Args::new(), core))
}

/// The last directional step again, for "again", "more", "a bit more": only a step of the same
/// subject.
fn repeat_intent(core: &str, subject: Subject, last_step: Option<&str>) -> Option<Intent> {
    let step = last_step?;
    let (name, _) = REPEATABLE
        .iter()
        .find(|(n, s)| *n == step && *s == subject)?;
    Some(Intent::new(name, Args::new(), core))
}

/// The first row of `subject` whose pattern covers `core`, as an intent.
fn row_intent(core: &str, subject: Subject) -> Option<Intent> {
    let toks: Vec<&str> = core.split(' ').collect();
    rows()
        .iter()
        .filter(|r| r.subject == subject)
        .find_map(|row| {
            let mut args: Args = lead_match(&row.patterns, &toks)?
                .into_iter()
                .filter(|(_, v)| v.is_some())
                .collect();
            for (key, value) in row.fixed {
                args.insert(key, Some((*value).to_string()));
            }
            Some(Intent::new(row.name, args, core))
        })
}

/// The intent for a short follow-up that only means something after the last action, or
/// `None`. `subject` is the relay's active focus, `lamp_party` whether the lamp is in a party
/// or music mode, `last_step` the name of the relay's last directional intent ("again", "more"
/// and "a bit more" repeat it when it is of the same subject). Only wake and follow sessions.
/// While the lamp is the focus the aliases of the table embedded in the crate are applied to a
/// lamp phrase ([`Matcher::context_match`](crate::Matcher::context_match) reads the table the
/// matcher holds instead).
pub fn context_match(
    text: &str,
    origin: Origin,
    subject: Subject,
    lamp_party: bool,
    last_step: Option<&str>,
) -> Option<Intent> {
    context_with(
        Aliases::embedded(),
        text,
        origin,
        subject,
        lamp_party,
        last_step,
    )
}

/// [`context_match`] with the alias table `aliases`, which a lamp phrase is read through.
pub(crate) fn context_with(
    aliases: &Aliases,
    text: &str,
    origin: Origin,
    subject: Subject,
    lamp_party: bool,
    last_step: Option<&str>,
) -> Option<Intent> {
    if !matches!(origin, Origin::Wake | Origin::Follow) {
        return None;
    }
    let mut core = normalize(text);
    if subject == Subject::Lamp {
        core = fuzzy_lamp(&aliases.apply(&core));
    }
    if core.is_empty() {
        return None;
    }
    let toks: Vec<&str> = core.split(' ').collect();
    if plain_cover(stop_pattern(), &toks) {
        stop_intent(&core, subject, lamp_party)
    } else if plain_cover(repeat_pattern(), &toks) {
        repeat_intent(&core, subject, last_step)
    } else {
        row_intent(&core, subject)
    }
}

/// A first word that makes a short text a request or a question of its own: it goes to Hermes.
const REQUEST_WORDS: &[&str] = &[
    "what", "whats", "who", "whose", "when", "where", "why", "how", "which", "is", "are", "was",
    "can", "could", "would", "will", "do", "does", "did", "tell", "show", "give", "read", "check",
    "search", "find", "look", "open", "remind", "call", "send", "text", "email", "play", "weather",
    "news", "set", "add", "remove", "delete", "create", "write", "turn", "switch", "put", "make",
    "start", "stop", "pause", "resume", "thanks", "thank", "bye", "goodbye", "yes", "no", "yeah",
    "yep", "nope", "okay", "sure",
];
/// The most words a garbled follow-up has.
const SHORT_MAX_WORDS: usize = 3;

/// The one short question to ask for a garbled follow-up while `subject` is the focus: the
/// text is one to three words that look like a mishearing, not a request.
pub fn short_unmatched(text: &str, subject: Subject) -> Option<&'static str> {
    let normal = normalize(text);
    let mut words = normal.split_whitespace();
    let first = words.next()?;
    let count = 1 + words.count();
    (count <= SHORT_MAX_WORDS && !REQUEST_WORDS.contains(&first)).then(|| subject.prompt())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn follow(text: &str, subject: Subject) -> Option<(&'static str, Vec<(String, String)>)> {
        context_match(text, Origin::Wake, subject, false, None).map(|i| {
            let args = i
                .args
                .iter()
                .filter_map(|(k, v)| v.clone().map(|v| (k.to_string(), v)))
                .collect();
            (i.name, args)
        })
    }

    #[test]
    fn a_look_a_mode_and_a_level_are_read_in_the_lamp_focus() {
        let look = |v: &str| (String::from("look"), String::from(v));
        assert_eq!(
            follow("warm", Subject::Lamp),
            Some(("lamp_look", vec![look("warm")]))
        );
        assert_eq!(
            follow("make it red", Subject::Lamp),
            Some(("lamp_look", vec![look("red")]))
        );
        assert_eq!(
            follow("make it cool", Subject::Lamp),
            Some(("lamp_look", vec![look("cool")]))
        );
        assert_eq!(
            follow("cool", Subject::Lamp),
            None,
            "cool alone is a remark"
        );
        assert_eq!(
            follow("normal", Subject::Lamp),
            Some(("lamp_look", vec![look("default")]))
        );
        assert_eq!(
            follow("40 percent", Subject::Lamp).map(|f| f.0),
            Some("lamp_level")
        );
        assert_eq!(
            follow("set it to 40", Subject::Lamp).map(|f| f.0),
            Some("lamp_level")
        );
        assert_eq!(follow("go on", Subject::Lamp), None);
        assert_eq!(follow("lamb", Subject::Lamp), None);
        assert_eq!(
            follow("chilly", Subject::Lamp).map(|f| f.0),
            Some("lamp_party")
        );
        assert_eq!(
            follow("now and then brighter", Subject::Lamp).map(|f| f.0),
            Some("lamp_brighter")
        );
    }

    #[test]
    fn a_lamp_phrase_is_read_through_the_aliases_in_the_lamp_focus_only() {
        let mode = |m: &str| Some(("lamp_party", vec![("mode".to_string(), m.to_string())]));
        for said in [
            "chilly",
            "chilled",
            "shill",
            "chill more",
            "chilly more",
            "chilled more",
        ] {
            assert_eq!(follow(said, Subject::Lamp), mode("chill"), "{said}");
        }
        assert_eq!(follow("disco more", Subject::Lamp), mode("disco"));
        assert_eq!(follow("chilly", Subject::Music), None);
        assert_eq!(follow("chilly", Subject::Timer), None);
    }

    #[test]
    fn the_table_the_caller_holds_decides_what_is_repaired() {
        let ask = |aliases: &Aliases, said| {
            context_with(aliases, said, Origin::Wake, Subject::Lamp, false, None).map(|i| i.name)
        };
        let none = Aliases::none();
        for said in ["chilled", "lamb chilled", "disco more"] {
            assert_eq!(ask(&none, said), None, "{said}: no table, no repair");
        }
        let mine = Aliases::from_json(r#"{"replace": {"wam": "warm"}}"#).unwrap();
        assert_eq!(ask(&mine, "wam"), Some("lamp_look"));
        assert_eq!(
            ask(&mine, "chilled"),
            None,
            "the embedded rows are not mixed in"
        );
        assert_eq!(
            context_match("wam", Origin::Wake, Subject::Lamp, false, None),
            None,
            "the free function reads the embedded table"
        );
    }

    #[test]
    fn music_and_timer_follow_ups_belong_to_their_focus() {
        assert_eq!(follow("next", Subject::Music).map(|f| f.0), Some("next"));
        assert_eq!(follow("next", Subject::Lamp), None);
        assert_eq!(follow("up", Subject::Music).map(|f| f.0), Some("volume_up"));
        let add = follow("add five minutes", Subject::Timer).expect("add time");
        assert_eq!(add.0, "timer_add");
        assert!(add.1.contains(&("n".to_string(), "five".to_string())));
        assert_eq!(
            follow("cancel it", Subject::Timer).map(|f| f.0),
            Some("timer_cancel")
        );
        assert_eq!(
            follow("how long is left", Subject::Timer).map(|f| f.0),
            Some("timer_left")
        );
    }

    #[test]
    fn stop_and_again_depend_on_the_focus() {
        let ctx = |text, subject, party, step| {
            context_match(text, Origin::Wake, subject, party, step).map(|i| i.name)
        };
        assert_eq!(ctx("stop", Subject::Music, false, None), Some("pause"));
        assert_eq!(
            ctx("stop", Subject::Lamp, true, None),
            Some("lamp_party_stop")
        );
        assert_eq!(ctx("stop", Subject::Lamp, false, None), None);
        assert_eq!(ctx("stop that", Subject::Timer, false, None), None);
        assert_eq!(
            ctx("again", Subject::Music, false, Some("volume_up")),
            Some("volume_up")
        );
        assert_eq!(
            ctx("a bit more", Subject::Lamp, false, Some("lamp_dimmer")),
            Some("lamp_dimmer")
        );
        assert_eq!(ctx("again", Subject::Lamp, false, Some("volume_up")), None);
        assert_eq!(ctx("again", Subject::Music, false, None), None);
    }

    #[test]
    fn only_wake_and_follow_sessions_read_a_follow_up() {
        for origin in [Origin::Armed, Origin::Heard] {
            assert!(context_match("next", origin, Subject::Music, false, None).is_none());
        }
        assert!(context_match("next", Origin::Follow, Subject::Music, false, None).is_some());
    }

    #[test]
    fn a_short_garble_gets_the_focus_question_and_a_request_does_not() {
        assert_eq!(
            short_unmatched("blorp", Subject::Lamp),
            Some("Which light setting?")
        );
        assert_eq!(
            short_unmatched("what time", Subject::Music),
            None,
            "a question"
        );
        assert_eq!(short_unmatched("one two three four", Subject::Timer), None);
        assert_eq!(short_unmatched("", Subject::Timer), None);
        assert_eq!(
            subject_of(&Intent::new("lamp_on", Args::new(), "")),
            Some(Subject::Lamp)
        );
        assert_eq!(repeatable_subject("next"), Some(Subject::Music));
        assert_eq!(Subject::parse("lamp"), Some(Subject::Lamp));
    }
}
