//! Invariants of the intent grammar that its callers rely on without a check (catalogue:
//! `docs/invariants.md`). The parity run against the Python module compares the two matchers on
//! the same input; it never composes them (normalise twice, match a normalised text), so a
//! property both share cannot show up there as a difference. These checks do.

use iris_core::enumerate::{all_chars, strings};
use iris_intents::unicode::decimal_digit;
use iris_intents::{
    call_minutes, duration_seconds, normalize, Aliases, LearnedAliases, Matcher, Origin,
    NUMBER_WORDS, UNITS,
};

/// Pieces of an utterance that reach every rule of `normalize`: the word "what" and an "s"
/// (the `what's` rule), an apostrophe and an underscore (word characters the rule reads
/// differently), a space, her name and a filler (stripped at the edges), `%`, a letter that
/// lower-cases to two characters, and a plain word.
const PIECES: &[&str] = &[
    "what", "s", "'", "_", " ", "iris", "please", "%", "\u{130}", "x",
];

/// Whether `text` holds `word` as a whole word.
fn has_word(text: &str, word: &str) -> bool {
    text.split(' ').any(|w| w == word)
}

/// `normalize` is idempotent exactly when its result does not hold the word `whats`, for every
/// text of up to four pieces of [`PIECES`] (bounded). Argument, for every text: the result is
/// lower-case ASCII letters, digits and single spaces with no wake or filler word at either end,
/// so a second pass changes nothing but a whole word `whats`, which it writes `what is`. The first
/// pass leaves such a word when an apostrophe or underscore stood inside or before it
/// (`w'hats`, `_whats`): the `what's` rule ran before they were removed. The result holds only
/// `[a-z0-9 ]`, with no space at either end and none doubled.
#[test]
fn normalize_is_idempotent_except_on_a_whats_it_made() {
    let mut whats = Vec::new();
    for text in strings(PIECES, 4) {
        let once = normalize(&text);
        let ascii = once
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b' ');
        assert!(
            ascii && !once.starts_with(' ') && !once.ends_with(' '),
            "{text:?}"
        );
        assert!(!once.contains("  "), "{text:?}");
        let twice = normalize(&once);
        assert_eq!(
            twice == once,
            !has_word(&once, "whats"),
            "{text:?}: {once:?} {twice:?}"
        );
        if twice != once {
            whats.push(text);
        }
    }
    assert!(whats.contains(&"_whats".to_string()), "{whats:?}");
    assert!(whats.contains(&"what's'".to_string()) || whats.contains(&"what''s".to_string()));
}

/// The matcher the relay runs, without learned aliases.
fn matcher() -> Matcher {
    Matcher::builtin(LearnedAliases::none())
}

/// Matching a text and matching its normalised form give the same intent for every text of up to
/// four pieces of a set built from a matching command (bounded), except where `normalize` is not
/// idempotent (the test above): there the second normalisation writes `what is` and the match can
/// differ.
#[test]
fn matching_a_normalised_text_is_matching_the_text() {
    let pieces = [
        "_what",
        "what",
        "s",
        "'",
        " the time",
        " playing",
        "iris ",
        "%",
    ];
    let m = matcher();
    let mut differ = Vec::new();
    for text in strings(&pieces, 4) {
        let once = normalize(&text);
        let (direct, again) = (
            m.matches(&text, Origin::Wake, true),
            m.matches(&once, Origin::Wake, true),
        );
        if direct.map(|i| i.name) != again.map(|i| i.name) {
            assert!(has_word(&once, "whats"), "{text:?}");
            differ.push(text);
        }
    }
    assert!(
        differ.contains(&"_whats the time".to_string()),
        "{differ:?}"
    );
}

/// The counterexample on its own: "w'hats the time" matches nothing, its normalised form
/// "whats the time" matches `time`. Both matchers behave so (the Python module's `normalize`
/// is the same). Whether to fix it is a change to both, and to the parity run.
#[test]
#[ignore = "counterexample: matches(\"w'hats the time\") is None, matches(normalize(it)) is time"]
fn matching_never_depends_on_normalising_first() {
    let m = matcher();
    let text = "w'hats the time";
    assert_eq!(normalize(text), "whats the time");
    assert_eq!(
        m.matches(text, Origin::Wake, true).map(|i| i.name),
        m.matches(&normalize(text), Origin::Wake, true)
            .map(|i| i.name)
    );
}

/// The pinned current behaviour of the counterexample, so a change to it is seen.
#[test]
fn a_whats_made_by_normalising_is_matched_only_on_the_second_pass() {
    let m = matcher();
    assert_eq!(normalize("w'hats the time"), "whats the time");
    assert_eq!(m.matches("w'hats the time", Origin::Wake, true), None);
    let second = m.matches("whats the time", Origin::Wake, true);
    assert_eq!(second.map(|i| i.name), Some("time"));
}

/// The seconds a unit word stands for, as the timer patterns use them.
fn unit_seconds(unit: &str) -> u64 {
    match unit {
        "second" | "seconds" | "sec" | "secs" => 1,
        "minute" | "minutes" | "min" | "mins" => 60,
        "hour" | "hours" | "hr" | "hrs" => 3600,
        other => panic!("unit {other:?} is new: give it its seconds"),
    }
}

/// Every count a timer pattern can produce (one to three ASCII digits, or a count word) with every
/// unit: `duration_seconds` is the count times the unit, at most 999 hours, with no overflow; and
/// `call_minutes` is the count clamped to one minute to three hours (exhaustive). Digits of other
/// scripts reduce to these: `digits_value` reads each character's digit value alone, and every
/// character with a value gives the duration of its ASCII digit (checked for every char).
#[test]
fn every_timer_count_gives_a_bounded_duration() {
    let mut counts: Vec<(String, u64)> =
        strings(&["0", "1", "2", "3", "4", "5", "6", "7", "8", "9"], 3)
            .into_iter()
            .filter(|n| !n.is_empty())
            .map(|n| {
                let value = n.parse().expect("digits");
                (n, value)
            })
            .collect();
    for word in NUMBER_WORDS {
        let args = |k: &str| match k {
            "n" => Some(*word),
            "u" => Some("seconds"),
            _ => None,
        };
        let value = duration_seconds(args).expect("a count word has a value");
        counts.push((word.to_string(), value));
    }
    for (n, value) in &counts {
        for unit in UNITS {
            let args = |k: &str| match k {
                "n" => Some(n.as_str()),
                "u" => Some(*unit),
                _ => None,
            };
            let seconds = duration_seconds(args).expect("a count and a unit");
            assert_eq!(seconds, value * unit_seconds(unit), "{n} {unit}");
            assert!(seconds <= 999 * 3600, "{n} {unit}");
        }
        let minutes = call_minutes(|k| (k == "n").then_some(n.as_str())).expect("a count");
        assert_eq!(minutes, (*value).clamp(1, 180), "{n}");
    }
    let half = duration_seconds(|k| (k == "half").then_some("half an hour"));
    assert_eq!(half, Some(1800));
    for c in all_chars().filter(|c| !c.is_ascii()) {
        let Some(d) = decimal_digit(c) else { continue };
        let (wide, ascii) = (c.to_string(), d.to_string());
        let of = |n: &str| {
            duration_seconds(|k| match k {
                "n" => Some(n),
                "u" => Some("min"),
                _ => None,
            })
        };
        assert_eq!(of(&wide), of(&ascii), "{c:?}");
    }
}

/// The alias table applied to an already aliased text changes nothing, for every text of up to
/// three words of the table's own vocabulary and one word outside it (bounded); the two passes
/// of `apply` always reach the fixed point there. No replacement in the embedded table holds a
/// key (checked), so a chain longer than two would have to be built across word boundaries.
#[test]
fn applying_the_alias_table_twice_is_applying_it_once() {
    let table = Aliases::builtin();
    let mut vocabulary: Vec<String> = Vec::new();
    for (key, value) in table.replacements() {
        for word in key.split(' ').chain(value.split(' ')) {
            if !vocabulary.iter().any(|w| w == word) {
                vocabulary.push(word.to_string());
            }
        }
        for (other, _) in table.replacements() {
            let padded = format!(" {value} ");
            assert!(
                !padded.contains(&format!(" {other} ")),
                "{value:?} holds {other:?}"
            );
        }
    }
    vocabulary.push("zz".to_string());
    let words: Vec<&str> = vocabulary.iter().map(String::as_str).collect();
    for seq in iris_core::enumerate::sequences(&words, 3) {
        let text = seq.join(" ");
        let once = table.apply(&text);
        assert_eq!(table.apply(&once), once, "{text:?}");
    }
}
