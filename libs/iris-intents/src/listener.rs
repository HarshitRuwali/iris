//! The intent the listener sends with a session, checked before the relay trusts it
//! (`listener_intent` in `iris_intents.py`), and the readings the handlers make of an intent's
//! arguments (`duration_seconds`, `call_minutes`).
//!
//! The relay takes the listener's name and arguments only as far as these checks: the name must
//! be a row of the grammar, every argument a string the row's patterns could fill, the values
//! ones the patterns would produce, and the session's origin must be allowed to run it.

use serde_json::Value;

use iris_core::text::trim;

use crate::grammar::{intent_names, row_groups, Args, LOOKS, PARTY_MODES, UNITS, WAKE_ONLY};
use crate::matcher::{allowed, has_media_word, Intent};
use crate::text::normalize;
use crate::unicode::decimal_digit;
use crate::Origin;

/// The most characters of a name to search for; longer is not a song or artist name.
const Q_MAX: usize = 200;
/// The longest count of digits the timer patterns take.
const COUNT_DIGITS: usize = 3;
/// Minutes a spoken call length may ask for (`call_minutes` clamps to these).
const CALL_MIN: u64 = 1;
const CALL_MAX: u64 = 180;

/// The count words a timer takes, with their values; the grammar's `NUMBER_WORDS` in the same
/// order.
const COUNT_VALUES: &[(&str, u64)] = &[
    ("a", 1),
    ("an", 1),
    ("one", 1),
    ("two", 2),
    ("three", 3),
    ("four", 4),
    ("five", 5),
    ("six", 6),
    ("seven", 7),
    ("eight", 8),
    ("nine", 9),
    ("ten", 10),
    ("eleven", 11),
    ("twelve", 12),
    ("fifteen", 15),
    ("twenty", 20),
    ("twenty five", 25),
    ("thirty", 30),
    ("forty", 40),
    ("forty five", 45),
    ("fifty", 50),
    ("sixty", 60),
    ("ninety", 90),
];

/// The value of a text of decimal digits in any script (Python's `int()` of a `\d` string),
/// saturating at the largest count.
fn digits_value(n: &str) -> Option<u64> {
    let digits: Vec<u32> = n.chars().map(decimal_digit).collect::<Option<_>>()?;
    let value = digits
        .iter()
        .try_fold(0u64, |acc, d| {
            acc.checked_mul(10)?.checked_add(u64::from(*d))
        })
        .unwrap_or(u64::MAX);
    (!digits.is_empty()).then_some(value)
}

/// The value of a count word ("five", "twenty five", "a").
fn number_word(word: &str) -> Option<u64> {
    COUNT_VALUES
        .iter()
        .find(|(w, _)| *w == word)
        .map(|(_, v)| *v)
}

/// The value of a count the timer patterns accept: one to three decimal digits, or a count
/// word. Nothing else is a count.
fn count_value(n: &str) -> Option<u64> {
    let short = (1..=COUNT_DIGITS).contains(&n.chars().count());
    digits_value(n).filter(|_| short).or_else(|| number_word(n))
}

fn is_count(n: &str) -> bool {
    count_value(n).is_some()
}

/// The seconds a timer intent asks for, from its groups (`n` and `u`, or `half`; `arg` looks
/// one up), or `None` when the count is not one this knows.
pub fn duration_seconds<'a>(arg: impl Fn(&str) -> Option<&'a str>) -> Option<u64> {
    let get = |key: &str| arg(key).unwrap_or("");
    if !get("half").is_empty() {
        return Some(1800);
    }
    let n = get("n");
    let count = digits_value(n).or_else(|| number_word(n))?;
    let unit = get("u");
    let per_unit = if unit.starts_with('h') {
        3600
    } else if unit.starts_with('m') {
        60
    } else {
        1
    };
    Some(count.saturating_mul(per_unit))
}

/// The length in minutes a `call_start` intent asks for (`arg` looks up its `n`), clamped to
/// one minute to three hours, or `None` when it names none (the relay's default applies).
pub fn call_minutes<'a>(arg: impl Fn(&str) -> Option<&'a str>) -> Option<u64> {
    let n = arg("n").unwrap_or("");
    let count = digits_value(n).or_else(|| number_word(n))?;
    Some(count.clamp(CALL_MIN, CALL_MAX))
}

/// Why a timer intent's duration is not one the timer patterns produce ("half an hour", or a
/// count and a unit), or `""` when it is.
fn bad_duration(args: &[(&str, &str)]) -> &'static str {
    let get = |key: &str| args.iter().find(|(k, _)| *k == key).map(|(_, v)| *v);
    if let Some(half) = get("half") {
        let alone = get("n").is_none();
        return if half == "half an hour" && alone {
            ""
        } else {
            "bad half"
        };
    }
    let (n, u) = (get("n").unwrap_or(""), get("u").unwrap_or(""));
    if n.is_empty() || u.is_empty() {
        "missing duration"
    } else if is_count(n) && UNITS.contains(&u) {
        ""
    } else {
        "bad duration"
    }
}

/// `""` when `ok`, else the reason `why`.
fn unless(ok: bool, why: &'static str) -> &'static str {
    if ok {
        ""
    } else {
        why
    }
}

/// Whether `n` is a percent the relay's volume and lamp patterns could produce: one to three
/// ASCII digits, at most 100 (leading zeros allowed).
fn is_percent(n: &str) -> bool {
    let plain = !n.is_empty() && n.len() <= COUNT_DIGITS && n.bytes().all(|b| b.is_ascii_digit());
    plain && n.parse::<u32>().is_ok_and(|v| v <= 100)
}

/// Why `args` lack what intent `name` needs, or `""` when they have it.
pub fn missing_arg(name: &str, args: &[(&str, &str)]) -> &'static str {
    let get = |key: &str| args.iter().find(|(k, _)| *k == key).map(|(_, v)| *v);
    match name {
        "play_named" | "play_artist" | "play_playlist" => {
            let size = trim(get("q").unwrap_or("")).chars().count();
            unless((1..=Q_MAX).contains(&size), "bad q")
        }
        "set_volume" | "lamp_level" => unless(is_percent(get("n").unwrap_or("")), "bad n"),
        "timer_set" => bad_duration(args),
        "call_start" => get("n").map_or("", |n| unless(is_count(n), "bad n")),
        "lamp_look" => unless(get("look").is_some_and(|l| LOOKS.contains(&l)), "bad look"),
        "lamp_party" => unless(
            PARTY_MODES.contains(&get("mode").unwrap_or("party")),
            "bad mode",
        ),
        _ => "",
    }
}

/// Why the listener's `raw` intent (`{"name": ..., "args": {...}}`) is not a valid intent, or
/// `""` when it is. A fixed phrase, never the transcript.
pub fn intent_problem(raw: &Value) -> &'static str {
    checked(raw).err().unwrap_or("")
}

/// The string arguments a listener intent gave, by the group names its row fills.
type Given = Vec<(&'static str, String)>;

/// The name and string arguments of a valid listener intent, or the reason it is not one.
fn checked(raw: &Value) -> Result<(&'static str, Given), &'static str> {
    let object = raw.as_object().ok_or("not an object")?;
    let name = object
        .get("name")
        .and_then(Value::as_str)
        .and_then(|n| intent_names().into_iter().find(|row| *row == n))
        .ok_or("unknown name")?;
    let allowed_args = row_groups(name).unwrap_or_default();
    let empty = serde_json::Map::new();
    let args = match object.get("args") {
        None => &empty,
        Some(v) => v.as_object().ok_or("args not an object")?,
    };
    let keys: Vec<&'static str> = args
        .keys()
        .map(|k| allowed_args.iter().find(|a| **a == k.as_str()).copied())
        .collect::<Option<_>>()
        .ok_or("unexpected arg")?;
    let values: Vec<String> = args
        .values()
        .map(|v| v.as_str().map(str::to_string))
        .collect::<Option<_>>()
        .ok_or("non-string arg")?;
    let given: Vec<(&'static str, String)> = keys.into_iter().zip(values).collect();
    let pairs: Vec<(&str, &str)> = given.iter().map(|(k, v)| (*k, v.as_str())).collect();
    match missing_arg(name, &pairs) {
        "" => Ok((name, given)),
        why => Err(why),
    }
}

/// Why a session of this `origin` may not run `intent` locally, or `""` when it may: the same
/// rules `match` and `heard_command` apply.
pub fn origin_refusal(intent: &Intent, origin: Origin, in_context: bool) -> &'static str {
    let core = normalize(&intent.text);
    let wake_only = intent.name == "call_start"
        || (intent.name == "play_music" && WAKE_ONLY.contains(&core.as_str()));
    if !allowed(intent, origin, in_context) {
        "origin"
    } else if matches!(origin, Origin::Heard | Origin::Armed) && !has_media_word(&core) {
        "no media word"
    } else if wake_only && origin != Origin::Wake {
        "origin"
    } else {
        ""
    }
}

/// The intent the listener sent with a session, or the reason it is refused: it is invalid
/// ([`intent_problem`]) or the relay's own origin rules refuse it ([`origin_refusal`]). The
/// intent's text is `text` normalised the way `match` does it, so a handler reads the same text
/// either way. `in_context` says whether music is going (see [`allowed`]).
pub fn listener_intent(
    raw: &Value,
    text: &str,
    origin: Origin,
    in_context: bool,
) -> Result<Intent, &'static str> {
    let (name, args) = checked(raw)?;
    let args: Args = args.into_iter().map(|(k, v)| (k, Some(v))).collect();
    let intent = Intent::new(name, args, &normalize(text));
    match origin_refusal(&intent, origin, in_context) {
        "" => Ok(intent),
        why => Err(why),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::grammar::NUMBER_WORDS;
    use serde_json::json;

    fn problem(raw: Value) -> &'static str {
        intent_problem(&raw)
    }

    #[test]
    fn a_valid_intent_has_a_row_known_arguments_and_values_the_patterns_make() {
        assert_eq!(
            problem(json!({"name": "lamp_look", "args": {"look": "warm"}})),
            ""
        );
        assert_eq!(problem(json!({"name": "pause"})), "");
        assert_eq!(
            problem(json!({"name": "set_volume", "args": {"n": "007"}})),
            ""
        );
        assert_eq!(
            problem(json!({"name": "timer_set", "args": {"half": "half an hour"}})),
            ""
        );
        assert_eq!(
            problem(json!({"name": "timer_set", "args": {"n": "twenty five", "u": "min"}})),
            ""
        );
        assert_eq!(
            problem(json!({"name": "call_start", "args": {"n": "\u{663}"}})),
            ""
        );
        assert_eq!(problem(json!({"name": "lamp_party", "args": {}})), "");
    }

    #[test]
    fn a_context_row_is_no_intent_the_listener_can_send() {
        // `timer_add` is only a follow-up: a name that is not a row of the grammar is refused
        // before the arguments are looked at, so the duration check is for `timer_set` alone
        let args = json!({"n": "5", "u": "minutes"});
        assert_eq!(
            problem(json!({"name": "timer_add", "args": args})),
            "unknown name"
        );
        assert_eq!(problem(json!({"name": "timer_set", "args": args})), "");
        assert_eq!(
            problem(json!({"name": "timer_set", "args": {"n": "5"}})),
            "missing duration"
        );
        assert_eq!(
            missing_arg("timer_add", &[]),
            "",
            "no argument check of its own"
        );
        assert_eq!(missing_arg("timer_set", &[("n", "5")]), "missing duration");
    }

    #[test]
    fn an_invalid_intent_is_refused_with_a_fixed_phrase() {
        for (raw, why) in [
            (json!([]), "not an object"),
            (json!({"name": 4}), "unknown name"),
            (json!({"name": "timer_add"}), "unknown name"),
            (json!({"name": "pause", "args": []}), "args not an object"),
            (
                json!({"name": "lamp_on", "args": {"look": "red"}}),
                "unexpected arg",
            ),
            (
                json!({"name": "lamp_look", "args": {"look": 4}}),
                "non-string arg",
            ),
            (json!({"name": "lamp_look", "args": {}}), "bad look"),
            (
                json!({"name": "lamp_look", "args": {"look": "dim"}}),
                "bad look",
            ),
            (json!({"name": "lamp_level", "args": {"n": "150"}}), "bad n"),
            (
                json!({"name": "lamp_party", "args": {"mode": "off"}}),
                "bad mode",
            ),
            (json!({"name": "play_named", "args": {"q": "  "}}), "bad q"),
            (
                json!({"name": "timer_set", "args": {"n": "5"}}),
                "missing duration",
            ),
            (
                json!({"name": "timer_set", "args": {"n": "5", "u": "fortnights"}}),
                "bad duration",
            ),
            (
                json!({"name": "timer_set", "args": {"half": "an hour"}}),
                "bad half",
            ),
        ] {
            assert_eq!(problem(raw.clone()), why, "{raw}");
        }
    }

    #[test]
    fn the_origin_rules_refuse_what_a_session_may_not_run() {
        let ok = json!({"name": "lamp_look", "args": {"look": "warm"}});
        assert!(listener_intent(&ok, "lamp warm", Origin::Wake, false).is_ok());
        assert_eq!(
            listener_intent(&ok, "lamp warm", Origin::Heard, false).err(),
            Some("origin")
        );
        let volume = json!({"name": "volume_up"});
        assert_eq!(
            listener_intent(&volume, "louder", Origin::Armed, false).map(|i| i.name),
            Ok("volume_up")
        );
        assert_eq!(
            listener_intent(&volume, "turn it up", Origin::Armed, false).err(),
            Some("no media word")
        );
        let play = json!({"name": "play_music"});
        assert_eq!(
            listener_intent(&play, "play", Origin::Follow, false).err(),
            Some("origin")
        );
        assert!(listener_intent(&play, "play some music", Origin::Follow, false).is_ok());
        let call = json!({"name": "call_start", "args": {}});
        assert_eq!(
            listener_intent(&call, "on a call", Origin::Follow, false).err(),
            Some("origin")
        );
    }

    #[test]
    fn the_count_words_are_the_grammars_in_the_grammars_order() {
        let words: Vec<&str> = COUNT_VALUES.iter().map(|(w, _)| *w).collect();
        assert_eq!(words, NUMBER_WORDS);
    }

    #[test]
    fn durations_and_call_lengths_are_read_from_the_arguments() {
        let seconds = |n: &'static str, u: &'static str| {
            duration_seconds(|k| match k {
                "n" => Some(n),
                "u" => Some(u),
                _ => None,
            })
        };
        assert_eq!(seconds("10", "minutes"), Some(600));
        assert_eq!(seconds("an", "hour"), Some(3600));
        assert_eq!(seconds("twenty five", "secs"), Some(25));
        assert_eq!(seconds("fourteen", "minutes"), None);
        assert_eq!(
            duration_seconds(|k| (k == "half").then_some("half an hour")),
            Some(1800)
        );
        assert_eq!(call_minutes(|k| (k == "n").then_some("500")), Some(180));
        assert_eq!(call_minutes(|k| (k == "n").then_some("0")), Some(1));
        assert_eq!(call_minutes(|_| None), None);
    }
}
