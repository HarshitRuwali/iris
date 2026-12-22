//! The relay's text rules: what is read aloud, how a reply is cut into sentences while it streams
//! in, and what counts as the same words. Each is the Python rule of the same name.

use std::sync::OnceLock;

use iris_core::text::is_space;
use regex::Regex;

/// A long run-on piece is cut at a comma or semicolon past this length.
pub const CLAUSE_CHARS: usize = 140;
/// What Hermes answers to input that was not meant for her.
pub const IGNORE_TOKEN: &str = "[IGNORE]";

/// A regular expression written in this crate, built once. One that does not compile is a bug
/// every test would meet, so it matches nothing then instead of stopping the relay.
pub fn pattern(cell: &'static OnceLock<Option<Regex>>, text: &str) -> Option<&'static Regex> {
    cell.get_or_init(|| Regex::new(text).ok()).as_ref()
}

/// `Some(&Regex)` for a pattern literal, compiled on first use.
#[macro_export]
macro_rules! rx {
    ($text:expr) => {{
        static CELL: std::sync::OnceLock<Option<regex::Regex>> = std::sync::OnceLock::new();
        $crate::text::pattern(&CELL, $text)
    }};
}

/// Whether `text` holds a match of the pattern.
pub fn has(pattern: Option<&Regex>, text: &str) -> bool {
    pattern.is_some_and(|p| p.is_match(text))
}

/// Whether the pattern covers all of `text`.
pub fn covers(pattern: Option<&Regex>, text: &str) -> bool {
    let found = pattern.and_then(|p| p.find(text));
    found.is_some_and(|m| m.start() == 0 && m.end() == text.len())
}

/// `text` with every run of white space as one space.
pub fn squash(text: &str) -> String {
    text.split(is_space)
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

/// The first `limit` characters of `text`.
pub fn clip(text: &str, limit: usize) -> &str {
    text.char_indices()
        .nth(limit)
        .map_or(text, |(at, _)| &text[..at])
}

/// `text` squashed to one line and cut at `limit` characters.
pub fn cut(text: &str, limit: usize) -> String {
    clip(&squash(text), limit).to_string()
}

/// The lower-case words of `text`, punctuation removed (letters, digits, `_` and marks stay).
pub fn plain_words(text: &str) -> Vec<String> {
    let kept: String = text
        .to_lowercase()
        .chars()
        .filter(|c| iris_intents::unicode::is_word_char(*c) || is_space(*c))
        .collect();
    kept.split(is_space)
        .filter(|w| !w.is_empty())
        .map(str::to_string)
        .collect()
}

/// Whether the two texts are the same words: case, spacing and closing punctuation aside.
pub fn same_words(a: &str, b: &str) -> bool {
    let plain = |t: &str| {
        squash(t)
            .to_lowercase()
            .trim_end_matches(|c| ".,;:!? ".contains(c))
            .to_string()
    };
    plain(a) == plain(b)
}

/// What is read aloud: markup stripped, and no sentence that starts with "Friday" (her own voice
/// could wake her).
pub fn speech_text(text: &str) -> String {
    let bare: String = text.chars().filter(|c| !"*_`#>[]".contains(*c)).collect();
    let bare = iris_core::text::trim(&bare);
    match rx!(r"(?i)(^|[.!?]\s+)(friday)\b") {
        Some(p) => p.replace_all(bare, "${1}On ${2}").into_owned(),
        None => bare.to_string(),
    }
}

/// The sentences of `text`: cut after `.`, `!` or `?` with space after it, and at a line break.
pub fn split_sentences(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut out = Vec::new();
    let mut piece = String::new();
    let mut at = 0;
    while at < chars.len() {
        let c = chars[at];
        let after_stop = at > 0 && ".!?".contains(chars[at - 1]);
        if c == '\n' || (is_space(c) && after_stop) {
            out.push(std::mem::take(&mut piece));
            // a cut after a full stop takes the whole run of white space, one at a line break
            // the line breaks
            let more = |x: char| if after_stop { is_space(x) } else { x == '\n' };
            while at < chars.len() && more(chars[at]) {
                at += 1;
            }
            continue;
        }
        piece.push(c);
        at += 1;
    }
    out.push(piece);
    out.iter()
        .map(|s| iris_core::text::trim(s).to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

/// Whether the text up to a full stop ends in an abbreviation ("Dr.", "e.g."), or in one and the
/// line break after it.
fn abbreviated(head: &str) -> bool {
    has(rx!(r"(?i)\b(?:mr|mrs|ms|dr|st|vs|e\.g|i\.e)\.\n?$"), head)
}

/// The byte index just past the first whole sentence of `text`: past its `.`, `!` or `?` and
/// closing quotes when white space follows, or past a line break.
pub fn sentence_end(text: &str) -> Option<usize> {
    let mut from = 0;
    while let Some(m) = rx!(r#"[.!?]["')\]]*\s|\n"#)?.find_at(text, from) {
        let found = m.as_str();
        // the white space after the stop is looked at, not taken
        let end = if found == "\n" {
            m.end()
        } else {
            m.end() - found.chars().next_back().map_or(0, char::len_utf8)
        };
        if !abbreviated(&text[..end]) {
            return Some(end);
        }
        from = end;
    }
    None
}

/// The byte index just past the comma or semicolon to cut a run-on at: the last one within
/// [`CLAUSE_CHARS`] characters, else the first after.
fn clause_end(text: &str) -> Option<usize> {
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    let mut near = None;
    for (n, pair) in chars.windows(2).enumerate() {
        let ((at, c), (_, next)) = (pair[0], pair[1]);
        if !(c == ',' || c == ';') || !is_space(next) {
            continue;
        }
        if n + 1 > CLAUSE_CHARS {
            return near.or(Some(at + 1));
        }
        near = Some(at + 1);
    }
    near
}

/// Where to cut the first piece off the pending `text`: the byte index and whether it is a whole
/// sentence. `None` while it is not complete. With `last`, whatever is pending is a piece.
pub fn cut_point(text: &str, last: bool) -> Option<(usize, bool)> {
    let chars_to = |end: usize| text[..end].chars().count();
    let sentence = sentence_end(text);
    if let Some(end) = sentence.filter(|end| chars_to(*end) <= CLAUSE_CHARS) {
        return Some((end, true));
    }
    if text.chars().count() > CLAUSE_CHARS {
        if let Some(end) = clause_end(text).filter(|c| sentence.is_none_or(|s| *c < s)) {
            return Some((end, false));
        }
    }
    match sentence {
        Some(end) => Some((end, true)),
        None => last.then_some((text.len(), true)),
    }
}

/// The part of the final `reply` that `said` (the pieces already spoken) has not covered. No
/// sentence is ever said twice.
pub fn unspoken(reply: &str, said: &[String]) -> String {
    let reply = iris_core::text::trim(reply);
    if said.is_empty() {
        return reply.to_string();
    }
    let done = squash(&said.join(" "));
    let flat = squash(reply);
    if let Some(rest) = flat.strip_prefix(&done) {
        return iris_core::text::trim(rest).to_string();
    }
    let heard: Vec<String> = split_sentences(&done).iter().map(|s| squash(s)).collect();
    let left: Vec<String> = split_sentences(reply)
        .into_iter()
        .filter(|s| !heard.contains(&squash(s)))
        .collect();
    left.join(" ")
}

/// `text` without a closing "Yes or no?", and whether it had one.
pub fn without_question_tail(text: &str) -> (&str, bool) {
    match rx!(r"(?i)\s*yes or no\?\s*$").and_then(|p| p.find(text)) {
        Some(m) => (&text[..m.start()], true),
        None => (text, false),
    }
}

/// Whether Hermes found the input was not meant for her.
pub fn is_ignore(reply: &str) -> bool {
    reply.to_uppercase().contains(IGNORE_TOKEN)
}

/// "10 minutes", "1 hour 30 minutes"; without `plural` "10 minute", for "your 10 minute timer".
pub fn duration_words(seconds: u64, plural: bool) -> String {
    let mut left = seconds;
    let mut parts = Vec::new();
    for (unit, size) in [("hour", 3600), ("minute", 60), ("second", 1)] {
        let count = left / size;
        left %= size;
        if count > 0 {
            let s = if plural && count != 1 { "s" } else { "" };
            parts.push(format!("{count} {unit}{s}"));
        }
    }
    if parts.is_empty() {
        return "0 seconds".to_string();
    }
    parts.join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_sentence_needs_the_space_after_its_stop() {
        assert_eq!(sentence_end("It is 3.5 now"), None);
        assert_eq!(sentence_end("Done. Next"), Some(5));
        assert_eq!(sentence_end("Ask Dr. Who. Now"), Some(12));
        assert_eq!(sentence_end("He said \"go.\" Then"), Some(13));
        assert_eq!(sentence_end("one\ntwo"), Some(4));
        assert_eq!(split_sentences("A b. C? d\n\ne"), ["A b.", "C?", "d", "e"]);
    }

    #[test]
    fn a_run_on_is_cut_at_a_comma_and_a_short_text_waits() {
        let long = format!("{}, {} and more", "a".repeat(100), "b".repeat(60));
        assert_eq!(cut_point(&long, false), Some((101, false)));
        assert_eq!(cut_point("not yet", false), None);
        assert_eq!(cut_point("not yet", true), Some((7, true)));
        let far = format!("{}, x", "é".repeat(150));
        assert_eq!(cut_point(&far, false), Some((301, false)));
    }

    #[test]
    fn nothing_is_said_twice() {
        let said = vec!["One.".to_string(), "Two.".to_string()];
        assert_eq!(unspoken("One. Two. Three.", &said), "Three.");
        assert_eq!(unspoken("Two. Four.", &said), "Four.");
        assert_eq!(unspoken(" One. ", &[]), "One.");
    }

    #[test]
    fn she_never_starts_a_sentence_with_friday() {
        assert_eq!(
            speech_text("**Friday** is free. Friday too"),
            "On Friday is free. On Friday too"
        );
        assert_eq!(speech_text("On Fridays [x]"), "On Fridays x");
    }

    #[test]
    fn small_rules() {
        assert!(same_words("Next  song.", "next song"));
        assert_eq!(plain_words("What's, on?"), ["whats", "on"]);
        assert_eq!(clip("héllo", 2), "hé");
        assert_eq!(
            without_question_tail("Delete it. Yes or no? "),
            ("Delete it.", true)
        );
        assert_eq!(duration_words(5400, true), "1 hour 30 minutes");
        assert_eq!(duration_words(600, false), "10 minute");
        assert_eq!(duration_words(0, true), "0 seconds");
        assert!(is_ignore("noise. [ignore]"));
    }
}
