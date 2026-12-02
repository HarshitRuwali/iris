//! The small text rules of the Python relay that `iris-intents` does not hold: how a request said
//! as several commands is cut, which sentences are a bent "skip", whether a text is a yes or a
//! no, and whether it is only filler.
//!
//! Each function is a port of one in `iris_voice_relay.py`, written without a regex engine so the
//! crate needs none. The Python is the reference; the `phrases_parity` test runs both over a few
//! thousand generated texts. One known difference: Python's `re.IGNORECASE` also folds a few
//! non-ASCII letters onto ASCII ones (`ſ` for `s`), which the join words here do not.

use iris_core::text::{is_space, trim};

/// The most commands one request can hold (`COMPOUND_MAX`).
pub const COMPOUND_MAX: usize = 3;

/// The words that join two commands, in the order the relay's regex tries them (`and then`
/// before `and`).
const JOIN_WORDS: [&str; 6] = ["and then", "and also", "and", "then", "also", "plus"];

/// The words a joining sentence has, for `COMPOUND_WORD`.
const COMPOUND_WORDS: [&str; 4] = ["and", "then", "also", "plus"];

/// Python's `str.strip(" .!?")`.
fn strip_marks(text: &str) -> &str {
    text.trim_matches([' ', '.', '!', '?'])
}

/// The index after the white space that starts at `at`.
fn space_end(chars: &[char], at: usize) -> usize {
    let mut end = at;
    while chars.get(end).copied().is_some_and(is_space) {
        end += 1;
    }
    end
}

/// Whether `chars` holds `word` at `at`, letters of any case.
fn word_at(chars: &[char], at: usize, word: &str) -> bool {
    word.chars().enumerate().all(|(i, w)| {
        chars
            .get(at + i)
            .is_some_and(|c| c.eq_ignore_ascii_case(&w))
    })
}

/// A join word at `at` followed by white space (the end of the match after that white space).
fn word_then_space(chars: &[char], at: usize) -> Option<usize> {
    JOIN_WORDS.iter().find_map(|word| {
        let after = at + word.chars().count();
        (word_at(chars, at, word) && chars.get(after).copied().is_some_and(is_space))
            .then(|| space_end(chars, after))
    })
}

/// The end of the match of `COMPOUND_JOIN` that starts at `at`, if one does. The pattern is
/// `\s*[,;]?\s+(?:and then|and also|and|then|also|plus)\s+|\s*[,;]\s*`, first alternative first.
fn join_at(chars: &[char], at: usize) -> Option<usize> {
    let after_space = space_end(chars, at);
    let comma = matches!(chars.get(after_space), Some(',' | ';'));
    if comma {
        // white space, a comma, white space, a join word, white space
        let after_comma_space = space_end(chars, after_space + 1);
        if after_comma_space > after_space + 1 {
            if let Some(end) = word_then_space(chars, after_comma_space) {
                return Some(end);
            }
        }
        // the second alternative: white space, a comma, white space (maybe none)
        return Some(space_end(chars, after_space + 1));
    }
    if after_space > at {
        return word_then_space(chars, after_space);
    }
    None
}

/// The parts of `text` when it joins two to three phrases with "and", "then", a comma and the
/// like, else none (`split_compound`).
pub fn split_compound(text: &str) -> Vec<String> {
    let chars: Vec<char> = strip_marks(text).chars().collect();
    let mut pieces: Vec<String> = Vec::new();
    let (mut start, mut at) = (0, 0);
    while at < chars.len() {
        match join_at(&chars, at) {
            Some(end) if end > at => {
                pieces.push(chars.get(start..at).unwrap_or_default().iter().collect());
                start = end;
                at = end;
            }
            _ => at += 1,
        }
    }
    pieces.push(chars.get(start..).unwrap_or_default().iter().collect());
    let parts: Vec<String> = pieces
        .iter()
        .map(|p| strip_marks(p).to_string())
        .filter(|p| !p.is_empty())
        .collect();
    if (2..=COMPOUND_MAX).contains(&parts.len()) {
        parts
    } else {
        Vec::new()
    }
}

/// Whether `text` holds one of `and`, `then`, `also`, `plus` between two white-space characters
/// (`COMPOUND_WORD.search`): a sentence that joins phrases is never a bent one-word slip.
pub fn has_compound_word(text: &str) -> bool {
    let chars: Vec<char> = text.chars().collect();
    (0..chars.len()).any(|at| {
        chars.get(at).copied().is_some_and(is_space)
            && COMPOUND_WORDS.iter().any(|word| {
                let after = at + 1 + word.chars().count();
                word_at(&chars, at + 1, word) && chars.get(after).copied().is_some_and(is_space)
            })
    })
}

/// What a bent "skip" sounds like (`SKIP_SLIPS`).
const SKIP_SLIPS: [&str; 12] = [
    "skip", "skips", "skipped", "skipping", "ski", "skit", "skid", "skim", "skin", "spin", "scoop",
    "skoop",
];
/// What a bent skip is aimed at (`SKIP_TARGETS`).
const SKIP_TARGETS: [&str; 10] = [
    "song", "songs", "track", "tune", "music", "this", "that", "it", "soul", "sole",
];
/// A bent skip is a short utterance (`SKIP_SLIP_MAX_WORDS`).
const SKIP_SLIP_MAX_WORDS: usize = 8;

/// The lower-case words of `text`, punctuation removed (`plain_words`): a character that is not a
/// word character or white space goes, and the rest is split on white space.
pub fn plain_words(text: &str) -> Vec<String> {
    let kept: String = text
        .to_lowercase()
        .chars()
        .filter(|c| c.is_alphanumeric() || *c == '_' || is_space(*c))
        .collect();
    kept.split(is_space)
        .filter(|w| !w.is_empty())
        .map(str::to_string)
        .collect()
}

/// Whether `text` reads as a skip the recogniser bent (`skip_slip`): a short utterance in which a
/// word that sounds like "skip" has a media noun or "this", "that", "it" within the next two
/// words. The relay acts on it only while music plays.
pub fn skip_slip(text: &str) -> bool {
    let words = plain_words(text);
    if words.len() > SKIP_SLIP_MAX_WORDS {
        return false;
    }
    words.iter().enumerate().any(|(i, word)| {
        SKIP_SLIPS.contains(&word.as_str())
            && words
                .iter()
                .skip(i + 1)
                .take(2)
                .any(|next| SKIP_TARGETS.contains(&next.as_str()))
    })
}

/// A spoken yes or no.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Answer {
    /// An affirmative.
    Yes,
    /// A negative.
    No,
}

impl Answer {
    /// The word in the line.
    pub fn as_str(self) -> &'static str {
        match self {
            Answer::Yes => "yes",
            Answer::No => "no",
        }
    }
}

/// The affirmative phrases a text may open with (`YES_START`).
const YES_START: [&str; 24] = [
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok do it",
    "okay do it",
    "go ahead",
    "do it",
    "please do",
    "confirm",
    "confirmed",
    "approved",
    "approve",
    "affirmative",
    "absolutely",
    "of course",
    "you may",
    "you can",
    "go for it",
    "proceed",
    "sounds good",
    "alright do it",
    "all right do it",
];
/// A negation anywhere in a text makes it a no (`NO_MARKERS`).
const NO_MARKERS: [&str; 17] = [
    "no",
    "nope",
    "nah",
    "don't",
    "dont",
    "do not",
    "cancel",
    "stop",
    "never mind",
    "nevermind",
    "not now",
    "hold off",
    "wait",
    "abort",
    "negative",
    "skip it",
    "leave it",
];
/// A filler word that may come before a yes (`YES_FILLERS`), each with its space.
const YES_FILLERS: [&str; 7] = ["okay ", "ok ", "um ", "uh ", "so ", "well ", "hmm "];

/// The relay's `classify_yes_no`: yes, no or neither. A negation anywhere wins over a yes ("yes,
/// but don't restart it" is a no); a text with no recognisable answer is neither.
pub fn classify_yes_no(text: &str) -> Option<Answer> {
    let lowered = text.to_lowercase().replace('\u{2019}', "'");
    let cleaned: String = lowered
        .chars()
        .map(|c| {
            if c.is_ascii_lowercase() || c == '\'' || c == ' ' {
                c
            } else {
                ' '
            }
        })
        .collect();
    let mut rest = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    if rest.is_empty() {
        return None;
    }
    let padded = format!(" {rest} ");
    if NO_MARKERS
        .iter()
        .any(|marker| padded.contains(&format!(" {marker} ")))
    {
        return Some(Answer::No);
    }
    loop {
        let starts_yes = YES_START.iter().any(|yes| {
            rest == *yes
                || rest
                    .strip_prefix(yes)
                    .is_some_and(|after| after.starts_with(' '))
        });
        if starts_yes {
            return Some(Answer::Yes);
        }
        let shorter = YES_FILLERS
            .iter()
            .find_map(|filler| rest.strip_prefix(filler))
            .map(str::to_string);
        rest = shorter?;
    }
}

/// Words that say nothing (`FILLER`).
const FILLER: [&str; 12] = [
    "okay", "ok", "uh", "um", "hmm", "mm", "ah", "oh", "yeah", "so", "and", "right",
];

/// The words of `text` as the relay's filler check counts them: lower case, anything but `a` to
/// `z` and space turned into a space.
pub fn filler_words(text: &str) -> Vec<String> {
    let cleaned: String = text
        .to_lowercase()
        .chars()
        .map(|c| {
            if c.is_ascii_lowercase() || c == ' ' {
                c
            } else {
                ' '
            }
        })
        .collect();
    cleaned.split_whitespace().map(str::to_string).collect()
}

/// Whether a wake or follow session is only filler, which the relay skips (`session skipped
/// (filler only, ...)`): no words, or only words of [`FILLER`].
pub fn is_filler_only(words: &[String]) -> bool {
    words.iter().all(|w| FILLER.contains(&w.as_str()))
}

/// The number of words of `text` as Python's `len(text.split())` counts them.
pub fn word_count(text: &str) -> usize {
    trim(text).split(is_space).filter(|w| !w.is_empty()).count()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parts(text: &str) -> Vec<String> {
        split_compound(text)
    }

    #[test]
    fn a_request_said_as_two_or_three_commands_is_cut_at_its_joins() {
        for (text, want) in [
            (
                "turn on the lamp and skip the song",
                vec!["turn on the lamp", "skip the song"],
            ),
            ("lamp on and then next", vec!["lamp on", "next"]),
            ("lamp on and also next", vec!["lamp on", "next"]),
            ("lamp on, then next", vec!["lamp on", "next"]),
            ("lamp on; next", vec!["lamp on", "next"]),
            ("lamp on, next", vec!["lamp on", "next"]),
            ("lamp on plus next", vec!["lamp on", "next"]),
            ("lamp on also next", vec!["lamp on", "next"]),
            (
                "lamp on, and then next, pause",
                vec!["lamp on", "next", "pause"],
            ),
            ("  Lamp on AND Next.  ", vec!["Lamp on", "Next"]),
            ("lamp on  ,  next", vec!["lamp on", "next"]),
            ("lamp on\tand\tnext", vec!["lamp on", "next"]),
            ("a ,and b", vec!["a", "and b"]),
            ("a and, b", vec!["a and", "b"]),
            ("a andthen b", vec![]),
            ("a and thenx b", vec!["a", "thenx b"]),
            ("a and then", vec!["a", "then"]),
            ("lamp on and next and pause and stop", vec![]),
            ("lamp on", vec![]),
            ("", vec![]),
            ("and", vec![]),
            (", and ,", vec![]),
            ("play rock and roll", vec!["play rock", "roll"]),
            ("rock!, roll?", vec!["rock", "roll"]),
        ] {
            assert_eq!(parts(text), want, "{text:?}");
        }
    }

    #[test]
    fn a_compound_word_needs_white_space_on_both_sides() {
        for (text, want) in [
            ("lamp on and next", true),
            ("lamp on then next", true),
            ("lamp on AND next", true),
            ("lamp on also next", true),
            ("lamp on plus next", true),
            ("lamp on\tand\tnext", true),
            ("and next", false),
            ("lamp on and", false),
            ("band next", false),
            ("lamp on, and next", true),
            ("lamp on,and next", false),
            ("handsome next", false),
            ("", false),
        ] {
            assert_eq!(has_compound_word(text), want, "{text:?}");
        }
    }

    #[test]
    fn a_bent_skip_is_a_short_utterance_with_a_target_close_by() {
        for (text, want) in [
            ("Ski the song.", true),
            ("I'm spin the song", true),
            ("skip this on", true),
            ("Scoop the soul.", true),
            ("skip", false),
            ("skip the", false),
            ("skip now please then song", false),
            ("skipping it", true),
            ("one two three four five six seven skip song", false),
            ("one two three four five six skip song", true),
            ("", false),
        ] {
            assert_eq!(skip_slip(text), want, "{text:?}");
        }
    }

    #[test]
    fn plain_words_drop_punctuation_and_keep_underscores() {
        assert_eq!(plain_words("Ski, the SONG!"), ["ski", "the", "song"]);
        assert_eq!(plain_words("don't"), ["dont"]);
        assert_eq!(plain_words("a_b  c"), ["a_b", "c"]);
        assert!(plain_words("...").is_empty());
    }

    #[test]
    fn yes_and_no_as_the_relay_hears_them() {
        for (text, want) in [
            ("yes", Some(Answer::Yes)),
            ("Yes, please.", Some(Answer::Yes)),
            ("yeah sure", Some(Answer::Yes)),
            ("okay do it", Some(Answer::Yes)),
            ("um yes", Some(Answer::Yes)),
            ("uh so yeah", Some(Answer::Yes)),
            ("go ahead", Some(Answer::Yes)),
            ("sounds good to me", Some(Answer::Yes)),
            ("yes but don't restart it", Some(Answer::No)),
            ("no", Some(Answer::No)),
            ("Nope.", Some(Answer::No)),
            ("stop", Some(Answer::No)),
            ("never mind", Some(Answer::No)),
            ("it's a yes", None),
            ("yesterday", None),
            ("maybe", None),
            ("", None),
            ("   ", None),
            ("don\u{2019}t do it", Some(Answer::No)),
            ("12345", None),
        ] {
            assert_eq!(classify_yes_no(text), want, "{text:?}");
        }
    }

    #[test]
    fn filler_only_text_is_skipped() {
        for (text, only) in [
            ("okay", true),
            ("Um, yeah.", true),
            ("so and right", true),
            ("", true),
            ("...", true),
            ("123", true),
            ("okay lamp", false),
            ("uh what time is it", false),
        ] {
            assert_eq!(is_filler_only(&filler_words(text)), only, "{text:?}");
        }
        assert_eq!(filler_words("Um, yeah. Okay!").len(), 3);
    }

    #[test]
    fn words_are_counted_as_python_splits_them() {
        assert_eq!(word_count("  a  b\tc\u{a0}d "), 4);
        assert_eq!(word_count(""), 0);
        assert_eq!(word_count("one"), 1);
    }
}
