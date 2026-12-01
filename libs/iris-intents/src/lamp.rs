//! Lamp mishearings and the lamp phrasings only the relay reads.
//!
//! The speech model writes "lamb" or "lump" for "lamp", "chilly" for "chill", "party more" for
//! "party mode", and slips a letter in a look's name ("lavendar"). These are repaired only in
//! lamp phrases: [`match_repaired_lamp`] retries the lamp rows alone on the repaired text, and
//! the focus follow-ups read the repaired text too. Everything else is matched as it was said.
//! The relay-only phrasings ([`lamp_extra`]: "change the lamp to party mode", "lamp to music")
//! have no row in the listener's grammar and need a lamp word in the text.

use std::sync::OnceLock;

use crate::grammar::{exact_row, first_pattern, parse, Node, LOOKS, PARTY_MODES};
use crate::matcher::Intent;

/// What the speech model writes for "lamp".
const MISHEARD_LAMP: &[&str] = &["lamb", "lump", "lamps"];
/// What the speech model writes for "chill".
const MISHEARD_CHILL: &[&str] = &["chilled", "chilly", "shill"];
/// Words one edit away from a lamp name that are plain words: never read as that name.
const NOT_A_LOOK: &[&str] = &[
    "light", "lights", "right", "might", "sight", "tight", "fight", "while", "write", "whine",
    "there", "where", "these", "those", "three", "other", "about", "music", "songs", "track",
    "volume", "pause", "child", "parts", "leading", "heading", "discs", "greet",
];
/// The shortest word that is repaired by one edit.
const FUZZY_MIN: usize = 5;

/// The lamp names a one-edit slip is repaired to: the looks, the party modes and the two
/// directions, those of five letters or more.
fn fuzzy_names() -> &'static [&'static str] {
    static NAMES: OnceLock<Vec<&'static str>> = OnceLock::new();
    NAMES.get_or_init(|| {
        LOOKS
            .iter()
            .chain(PARTY_MODES)
            .chain(&["brighter", "dimmer"])
            .copied()
            .filter(|n| n.chars().count() >= FUZZY_MIN)
            .collect()
    })
}

/// True when `a` and `b` differ by at most one insertion, deletion or substitution.
fn within_one_edit(a: &str, b: &str) -> bool {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let (short, long) = if a.len() <= b.len() {
        (&a, &b)
    } else {
        (&b, &a)
    };
    if long.len() - short.len() > 1 {
        return false;
    }
    let same = short
        .iter()
        .zip(long.iter())
        .take_while(|(x, y)| x == y)
        .count();
    if short.len() == long.len() {
        short.get(same + 1..) == long.get(same + 1..)
    } else {
        short.get(same..) == long.get(same + 1..)
    }
}

/// The one lamp name `word` is a one-edit slip of, or `word` itself: only a word of five or
/// more letters, never a name or a plain word, and only when exactly one name fits.
fn fuzzy_name(word: &str) -> &str {
    if word.chars().count() < FUZZY_MIN
        || fuzzy_names().contains(&word)
        || NOT_A_LOOK.contains(&word)
    {
        return word;
    }
    let mut near = fuzzy_names().iter().filter(|n| within_one_edit(word, n));
    match (near.next(), near.next()) {
        (Some(name), None) => name,
        _ => word,
    }
}

/// `core` (normalised) with the lamp mishearings corrected; with `fuzzy` a word one edit from a
/// look or party mode name is corrected too. The caller decides when that is safe: a lamp word
/// in the text, or an active lamp focus.
pub(crate) fn repair_lamp(core: &str, fuzzy: bool) -> String {
    let mut words: Vec<&str> = core.split(' ').collect();
    for word in &mut words {
        if MISHEARD_LAMP.contains(word) {
            *word = "lamp";
        } else if MISHEARD_CHILL.contains(word) {
            *word = "chill";
        }
    }
    let before = words.clone();
    for (i, word) in words.iter_mut().enumerate() {
        let mode_before = i
            .checked_sub(1)
            .and_then(|p| before.get(p))
            .is_some_and(|w| PARTY_MODES.contains(w));
        if *word == "more" && mode_before {
            *word = "mode";
        }
    }
    let repaired = words.join(" ");
    if fuzzy {
        repaired
            .split_whitespace()
            .map(fuzzy_name)
            .collect::<Vec<_>>()
            .join(" ")
    } else {
        repaired
    }
}

/// Whether the text holds the word lamp, light or lights.
pub(crate) fn has_lamp_word(core: &str) -> bool {
    core.split(' ')
        .any(|w| matches!(w, "lamp" | "light" | "lights"))
}

/// A relay-only phrasing: the intent name and its patterns.
type ExtraRow = (&'static str, Vec<Vec<Node>>);

/// The relay-only phrasings.
fn extra_rows() -> &'static [ExtraRow] {
    static ROWS: OnceLock<Vec<ExtraRow>> = OnceLock::new();
    ROWS.get_or_init(|| {
        let table: [(&str, &[&str]); 2] = [
            (
                "lamp_party",
                &["(make|turn|set|change|switch|put) $LAMPW (to|in|into|on)? (the)? {pmode} (mode)?"],
            ),
            (
                "lamp_music",
                &[
                    "$LAMPW to music (mode)?",
                    "(make|turn|set|change|switch) $LAMPW (to)? music (mode)?",
                ],
            ),
        ];
        table
            .iter()
            .map(|(name, patterns)| (*name, patterns.iter().map(|p| parse(p)).collect()))
            .collect()
    })
}

/// The intent of a relay-only lamp phrasing that is all of `core`, or `None`. The text must
/// hold a lamp word.
fn lamp_extra(core: &str) -> Option<Intent> {
    if !has_lamp_word(core) {
        return None;
    }
    let toks: Vec<&str> = core.split(' ').collect();
    extra_rows().iter().find_map(|(name, patterns)| {
        first_pattern(patterns, &toks).map(|args| Intent::new(name, args, core))
    })
}

/// The lamp intent for `core` once its mishearings are repaired, or `None`. Only the lamp rows
/// are tried on a text that was repaired, and the one-edit repair of a look name only when the
/// text holds a lamp word. The relay-only phrasings are tried on the repaired text, or on the
/// text as it was when nothing needed repair.
pub(crate) fn match_repaired_lamp(core: &str) -> Option<Intent> {
    let mut fixed = repair_lamp(core, false);
    if has_lamp_word(&fixed) {
        fixed = repair_lamp(&fixed, true);
    }
    let found = if fixed == core {
        None
    } else {
        let toks: Vec<&str> = fixed.split(' ').collect();
        exact_row(&toks, |name| name.starts_with("lamp_"))
            .map(|(name, args)| Intent::new(name, args, &fixed))
    };
    found.or_else(|| lamp_extra(&fixed))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_mishearings_of_the_lamp_and_the_modes_are_repaired() {
        assert_eq!(repair_lamp("turn on the lamb", false), "turn on the lamp");
        assert_eq!(
            repair_lamp("turn the lamps off", false),
            "turn the lamp off"
        );
        assert_eq!(repair_lamp("make it chilly", false), "make it chill");
        assert_eq!(repair_lamp("party more", false), "party mode");
        assert_eq!(repair_lamp("chill more more", false), "chill mode more");
        assert_eq!(repair_lamp("play lamb of god", false), "play lamp of god");
    }

    #[test]
    fn a_look_one_edit_away_is_repaired_only_with_the_fuzzy_flag() {
        assert_eq!(repair_lamp("lamp lavendar", false), "lamp lavendar");
        assert_eq!(repair_lamp("lamp lavendar", true), "lamp lavender");
        assert_eq!(repair_lamp("lamp lights right", true), "lamp lights right");
        assert_eq!(
            repair_lamp("lamp warn", true),
            "lamp warn",
            "short words stay"
        );
    }

    #[test]
    fn a_repaired_lamp_phrase_matches_a_lamp_row() {
        let found = match_repaired_lamp("make the lamb purplee").expect("a lamp intent");
        assert_eq!(
            (found.name, found.text.as_str()),
            ("lamp_look", "make the lamp purple")
        );
        assert_eq!(found.arg("look"), Some("purple"));
        assert!(match_repaired_lamp("make the radio purplee").is_none());
        let party = match_repaired_lamp("change the lamp to chill").expect("a relay-only phrasing");
        assert_eq!(
            (party.name, party.arg("mode")),
            ("lamp_party", Some("chill"))
        );
    }
}
