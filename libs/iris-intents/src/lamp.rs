//! The one-edit repair of a lamp name and the lamp phrasings only the relay reads.
//!
//! The speech model slips a letter in a look's name ("lavendar") or a party mode's. That is
//! repaired only in lamp phrases: [`match_repaired_lamp`] retries the lamp rows alone on the
//! repaired text, and the focus follow-ups read the repaired text too. The words it writes for
//! the words of a lamp command ("lamb" for "lamp", "chilly", "party more") are not here: they
//! are rows of `aliases.json`, applied before this ([`crate::aliases`]), and the repair in this
//! module is a rule and not a list of words. Everything else is matched as it was said.
//! The relay-only phrasings ([`lamp_extra`]: "change the lamp to party mode", "lamp to music")
//! have no row in the listener's grammar and need a lamp word in the text.

use std::sync::OnceLock;

use crate::grammar::{exact_row, first_pattern, parse, Node, LOOKS, PARTY_MODES};
use crate::matcher::Intent;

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

/// `core` (normalised) with every word one edit from a look or party mode name corrected
/// ([`fuzzy_name`]). The caller decides when that is safe: a lamp word in the text, or an
/// active lamp focus.
pub(crate) fn fuzzy_lamp(core: &str) -> String {
    core.split_whitespace()
        .map(fuzzy_name)
        .collect::<Vec<_>>()
        .join(" ")
}

/// Whether the text holds one of the words that make a sentence a lamp one: lamp, lamps, light
/// or lights (the relay's `LAMP_WORDS`, the same words as the grammar's lamp name).
pub(crate) fn has_lamp_word(core: &str) -> bool {
    core.split(' ')
        .any(|w| matches!(w, "lamp" | "lamps" | "light" | "lights"))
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

/// The lamp intent for `core` once a look name is repaired, or `None`. `core` has had the
/// aliases applied already (the matcher does that), so only the one-edit repair of a look or
/// party mode name is left, and only when the text holds a lamp word. Only the lamp rows are
/// tried on a text that was repaired. The relay-only phrasings are tried on the repaired text,
/// or on the text as it was when nothing needed repair.
pub(crate) fn match_repaired_lamp(core: &str) -> Option<Intent> {
    let fixed = if has_lamp_word(core) {
        fuzzy_lamp(core)
    } else {
        core.to_string()
    };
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
    fn a_look_one_edit_away_is_repaired_and_a_misheard_word_is_not() {
        assert_eq!(fuzzy_lamp("lamp lavendar"), "lamp lavender");
        assert_eq!(fuzzy_lamp("lamp lights right"), "lamp lights right");
        assert_eq!(fuzzy_lamp("lamp warn"), "lamp warn", "short words stay");
        // the words the speech model writes for a lamp command are the alias table's, not a
        // rule of this module: the same text comes back
        for said in [
            "turn on the lamb",
            "make it chilled",
            "party more",
            "the lumps",
        ] {
            assert_eq!(fuzzy_lamp(said), said, "{said}");
        }
        // "chilly" and "shill" are one edit from "chill": the repair of a name reaches them
        assert_eq!(fuzzy_lamp("make it chilly"), "make it chill");
        assert_eq!(fuzzy_lamp("make it shill"), "make it chill");
    }

    #[test]
    fn the_plural_is_a_lamp_word() {
        for said in [
            "lamp",
            "lamps",
            "light",
            "lights",
            "set the lamps to rainbow",
        ] {
            assert!(has_lamp_word(said), "{said}");
        }
        for said in ["lamb", "lampshade", "lamps2", "slights", "light-ish", ""] {
            assert!(!has_lamp_word(said), "{said}");
        }
    }

    #[test]
    fn a_lamp_phrase_with_a_slipped_look_matches_a_lamp_row() {
        let found = match_repaired_lamp("make the lamp purplee").expect("a lamp intent");
        assert_eq!(
            (found.name, found.text.as_str()),
            ("lamp_look", "make the lamp purple")
        );
        assert_eq!(found.arg("look"), Some("purple"));
        let plural = match_repaired_lamp("make the lamps lavendar").expect("the plural");
        assert_eq!(plural.arg("look"), Some("lavender"));
        assert!(match_repaired_lamp("make the radio purplee").is_none());
        assert!(match_repaired_lamp("make the radios lavendar").is_none());
        // the aliases are applied before this: "lamb" is no lamp word here
        assert!(match_repaired_lamp("make the lamb purplee").is_none());
        let party = match_repaired_lamp("change the lamp to chill").expect("a relay-only phrasing");
        assert_eq!(
            (party.name, party.arg("mode")),
            ("lamp_party", Some("chill"))
        );
        let plural = match_repaired_lamp("set the lamps to rainbo").expect("a plural party mode");
        assert_eq!(
            (plural.name, plural.arg("mode")),
            ("lamp_party", Some("rainbow"))
        );
    }
}
