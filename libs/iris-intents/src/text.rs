//! Normalising a transcript the way the relay does (`normalize` in `iris_intents.py`): lower
//! case, "what's" as "what is", "%" as " percent ", no apostrophes, nothing but ASCII letters,
//! digits and single spaces, and no wake or filler word at either end. Every matcher in the
//! crate reads the text this function returns, so the listener and the relay agree on what was
//! said.

use crate::unicode::is_word_char;

/// Stripped from the front of the text, repeatedly, in this order (the relay's `LEAD`).
pub(crate) const LEAD: &[&str] = &[
    "hey iris",
    "hi iris",
    "okay iris",
    "hey friday",
    "hi friday",
    "okay friday",
    "ok friday",
    "can you",
    "could you",
    "would you",
    "will you",
    "iris",
    "friday",
    "hey",
    "okay",
    "ok",
    "please",
    "just",
    "um",
    "uh",
    "so",
];

/// Stripped from the back of the text. "friday" is not here: a trailing one is not a wake.
pub(crate) const TRAIL: &[&str] = &["for me", "please", "iris"];

/// The chars of `s` from index `at` on are `word`, which is ASCII.
fn starts_with_at(chars: &[char], at: usize, word: &str) -> bool {
    word.chars()
        .enumerate()
        .all(|(i, w)| chars.get(at + i) == Some(&w))
}

/// The length in chars of a `what's` or `whats` that starts at `at` between two word
/// boundaries, or `None`: the relay's `\bwhat(?:'s|s)\b`.
fn whats_at(chars: &[char], at: usize) -> Option<usize> {
    let word_before = at
        .checked_sub(1)
        .and_then(|before| chars.get(before))
        .is_some_and(|&c| is_word_char(c));
    if word_before || !starts_with_at(chars, at, "what") {
        return None;
    }
    ["'s", "s"].into_iter().find_map(|suffix| {
        let len = "what".len() + suffix.len();
        let fits = starts_with_at(chars, at + "what".len(), suffix);
        let word_after = chars.get(at + len).is_some_and(|&c| is_word_char(c));
        (fits && !word_after).then_some(len)
    })
}

/// `text` with every whole-word "what's" and "whats" written "what is".
fn expand_whats(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len() + 8);
    let mut at = 0;
    while let Some(&c) = chars.get(at) {
        match whats_at(&chars, at) {
            Some(len) => {
                out.push_str("what is");
                at += len;
            }
            None => {
                out.push(c);
                at += 1;
            }
        }
    }
    out
}

/// `s` without one leading (or trailing) phrase from `words`, or `None` when it has none.
fn strip_edge(s: &str, words: &[&str], at_start: bool) -> Option<String> {
    for w in words {
        if s == *w {
            return Some(String::new());
        }
        if at_start {
            if let Some(rest) = s.strip_prefix(&format!("{w} ")) {
                return Some(rest.to_string());
            }
        } else if let Some(rest) = s.strip_suffix(&format!(" {w}")) {
            return Some(rest.to_string());
        }
    }
    None
}

/// Drop wake and filler words from both ends until none is left.
pub(crate) fn strip_edges(mut s: String) -> String {
    while !s.is_empty() {
        let shorter = strip_edge(&s, LEAD, true).or_else(|| strip_edge(&s, TRAIL, false));
        match shorter {
            Some(x) => s = x,
            None => break,
        }
    }
    s
}

/// The relay's `normalize(text)`: lower case, no punctuation or apostrophes, "what's" written
/// "what is", "%" written " percent ", words separated by one space, no wake or filler word
/// at either end.
pub fn normalize(text: &str) -> String {
    let lower = text
        .to_lowercase()
        .replace('\u{2019}', "'")
        .replace('%', " percent ");
    let spaced: String = expand_whats(&lower)
        .chars()
        .filter(|&c| c != '\'')
        .map(|c| {
            if c.is_ascii_lowercase() || c.is_ascii_digit() {
                c
            } else {
                ' '
            }
        })
        .collect();
    strip_edges(spaced.split_whitespace().collect::<Vec<_>>().join(" "))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn case_punctuation_and_apostrophes_go() {
        assert_eq!(normalize("Hey Iris, what's the time?"), "what is the time");
        assert_eq!(normalize("WHATS playing"), "what is playing");
        assert_eq!(normalize("what\u{2019}s up"), "what is up");
        assert_eq!(
            normalize("Set the volume to 40%"),
            "set the volume to 40 percent"
        );
        assert_eq!(normalize("rock'n'roll"), "rocknroll");
        assert_eq!(normalize("  Thanks,   Iris. "), "thanks");
    }

    #[test]
    fn whats_is_expanded_only_as_a_whole_word() {
        assert_eq!(normalize("whatsapp"), "whatsapp");
        assert_eq!(normalize("what'ss"), "whatss");
        assert_eq!(normalize("2whats"), "2whats");
        assert_eq!(normalize("_whats"), "whats");
        assert_eq!(normalize("x'what's"), "xwhat is");
        assert_eq!(normalize("whats\u{e9}"), "whats");
        assert_eq!(normalize("whats\u{345}"), "what is");
        assert_eq!(normalize("what's what's"), "what is what is");
    }

    #[test]
    fn wake_and_filler_words_are_stripped_from_both_ends() {
        assert_eq!(normalize("hey iris please just um pause"), "pause");
        assert_eq!(normalize("pause for me please iris"), "pause");
        assert_eq!(normalize("Friday, pause"), "pause");
        assert_eq!(normalize("pause Friday"), "pause friday");
        assert_eq!(normalize("okay"), "");
        assert_eq!(normalize(""), "");
    }

    #[test]
    fn text_that_is_not_ascii_becomes_a_space() {
        assert_eq!(normalize("pause\u{2014}the music"), "pause the music");
        assert_eq!(normalize("caf\u{e9} time"), "caf time");
        assert_eq!(normalize("\u{212a}\u{212a}"), "kk");
    }
}
