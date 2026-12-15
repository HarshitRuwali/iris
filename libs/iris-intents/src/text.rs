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
    let words: Vec<&str> = spaced.split_whitespace().collect();
    strip_edges(join_playlist(&words).join(" "))
}

/// Words that, before "play list", make it the one word "playlist" (the relay's
/// `SPLIT_PLAYLIST`).
const BEFORE_SPLIT_PLAYLIST: &[&str] = &["the", "my", "a", "from", "this", "that"];

/// Whether `words[at..]` is a split "playlist": one of [`BEFORE_SPLIT_PLAYLIST`], then "play"
/// "list". The one rule the relay's normaliser and the listener's heard rule share.
pub fn split_playlist_at(words: &[&str], at: usize) -> bool {
    words
        .get(at)
        .is_some_and(|w| BEFORE_SPLIT_PLAYLIST.contains(w))
        && words.get(at + 1) == Some(&"play")
        && words.get(at + 2) == Some(&"list")
}

/// Whether `words` hold a split "playlist" (see [`split_playlist_at`]).
pub fn has_split_playlist(words: &[&str]) -> bool {
    (0..words.len()).any(|at| split_playlist_at(words, at))
}

/// `words` with every "the play list", "my play list", "a play list", "from play list", "this
/// play list" and "that play list" written with "playlist": the speech model splits the word in
/// two. The relay's `SPLIT_PLAYLIST`.
fn join_playlist<'a>(words: &[&'a str]) -> Vec<&'a str> {
    let mut out = Vec::with_capacity(words.len());
    let mut at = 0;
    while at < words.len() {
        let split = split_playlist_at(words, at);
        out.push(words[at]);
        if split {
            out.push("playlist");
            at += 3;
        } else {
            at += 1;
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_split_playlist_is_one_word_again() {
        assert_eq!(
            normalize("Leave from the play list HRC"),
            "leave from the playlist hrc"
        );
        assert_eq!(normalize("my play list"), "my playlist");
        assert_eq!(normalize("a play list x"), "a playlist x");
        assert_eq!(
            normalize("the play list play list"),
            "the playlist play list"
        );
        assert_eq!(normalize("bathe play list"), "bathe play list");
        assert_eq!(normalize("the play lists"), "the play lists");
        assert_eq!(normalize("play list"), "play list");
        // the listener's heard rule and this agree on the words before it
        assert_eq!(normalize("from play list abc"), "from playlist abc");
        assert_eq!(normalize("this play list"), "this playlist");
        assert_eq!(normalize("that play list x"), "that playlist x");
        assert_eq!(normalize("of play list"), "of play list");
        assert!(has_split_playlist(&["from", "play", "list", "abc"]));
        assert!(!has_split_playlist(&["play", "list", "abc"]));
        assert!(!has_split_playlist(&["of", "play", "list"]));
    }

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
