//! What goes to the model and how it is asked: eligibility, the mode, the conversation, the
//! prompts and the verdict. The texts are those of `iris_judge.py`.

use std::fs;
use std::path::Path;

use iris_core::text::{is_space, trim};
use iris_intents::unicode::is_word_char;
use serde_json::Value;

const NAME: &str = "iris";
/// Mishearings that are further than one edit away.
const NAME_WORDS: [&str; 2] = ["irish", "friday"];
/// Exchanges of the conversation shown to the model, the newest.
pub const DIALOG_SHOWN: usize = 4;
/// An exchange may end this long after the candidate was heard.
pub const DIALOG_SLACK_MS: i64 = 5000;
/// Characters of her reply shown.
const DIALOG_REPLY_CHARS: usize = 200;

pub const SYSTEM_PROMPT: &str = concat!(
    "You are the ears of a home assistant named Iris. You see the output of a speech ",
    "recogniser listening to a room, so the words can be garbled. Her name is often misheard: ",
    "as \"it is\", \"Eris\", \"Iri\", \"here it is\" and the like.\n",
    "Decide whether the LAST utterance is addressed to Iris: a request, a greeting or a ",
    "question to her (a thank-you or goodbye said to her counts, and 'that' or 'it' may ",
    "refer to an earlier line). Her name may be anywhere in it, or be an obvious mishearing ",
    "of it; use the earlier lines to judge. A sentence that only mentions her or talks about ",
    "her, TV or film dialogue, song lyrics, and talk to another person are NOT for her. When ",
    "unsure, it is not for her. A greeting or request that starts with an odd \"it is\" or ",
    "\"here it is\" where a name would stand (\"hey it is, play some music\") is her name ",
    "misheard: YES. \"It is\" inside an ordinary statement (\"it is going to rain\") is not.\n",
    "Answer with exactly one word: YES or NO."
);

/// Added to [`SYSTEM_PROMPT`], only for a line said while he has been talking with Iris.
pub const CONVO_RULE: &str = concat!(
    "\nHe has been talking with Iris in the last few minutes (see his conversation with her). ",
    "While that is so, a request, correction, change or question that continues that conversation ",
    "is for her even without her name, and when it plausibly does, answer YES: after she started ",
    "music, \"play from the playlist X\" or \"something slower\"; after a weather answer, \"and ",
    "tomorrow?\"; after a timer, \"make it ten\". Song lyrics, TV dialogue, talk to another person, ",
    "and talk ABOUT Iris (\"I asked Iris to play music earlier\") are still NO."
);

/// One exchange of the conversation as the prompt shows it.
#[derive(Debug, Clone, PartialEq)]
pub struct Turn {
    pub age_s: f64,
    pub said: String,
    pub reply: String,
}

/// One earlier utterance of the room.
#[derive(Debug, Clone, PartialEq)]
pub struct Line {
    pub age_s: f64,
    pub text: String,
}

/// Whether the Levenshtein distance of `a` and `b` is at most one.
fn within_one_edit(a: &str, b: &str) -> bool {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    if a.len().abs_diff(b.len()) > 1 {
        return false;
    }
    let same = a.iter().zip(&b).take_while(|(x, y)| x == y).count();
    let rest = |v: &[char], skip: usize| v.get(same + skip..).map(<[char]>::to_vec);
    match a.len().cmp(&b.len()) {
        std::cmp::Ordering::Equal => same == a.len() || rest(&a, 1) == rest(&b, 1),
        std::cmp::Ordering::Less => rest(&a, 0) == rest(&b, 1),
        std::cmp::Ordering::Greater => rest(&a, 1) == rest(&b, 0),
    }
}

/// Whether `lowered` holds "it is" between word boundaries.
fn says_it_is(lowered: &str) -> bool {
    let free = |c: Option<char>| !c.is_some_and(is_word_char);
    lowered.match_indices("it is").any(|(at, found)| {
        let before = lowered.get(..at).and_then(|t| t.chars().next_back());
        let after = lowered
            .get(at + found.len()..)
            .and_then(|t| t.chars().next());
        free(before) && free(after)
    })
}

/// Whether `text` holds her name or a sound-alike: a word one edit from "iris", "irish",
/// "friday", or the phrase "it is".
pub fn name_like(text: &str) -> bool {
    let lowered = text.to_lowercase();
    says_it_is(&lowered)
        || lowered
            .split(|c: char| !(c.is_ascii_lowercase() || c == '\''))
            .filter(|w| !w.is_empty())
            .any(|w| NAME_WORDS.contains(&w) || within_one_edit(w, NAME))
}

/// Words as Python's `text.split()` counts them.
pub fn word_count(text: &str) -> usize {
    text.split(is_space).filter(|w| !w.is_empty()).count()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Name,
    All,
    Off,
}

impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Name => "name",
            Mode::All => "all",
            Mode::Off => "off",
        }
    }
}

/// Whether a candidate goes to the model in `mode`.
pub fn eligible(mode: Mode, text: &str) -> bool {
    match mode {
        Mode::All => true,
        Mode::Name => name_like(text),
        Mode::Off => false,
    }
}

/// `all` on odd local days of the year, `name` on even ones.
pub fn alternate_mode(yday: u32) -> Mode {
    if yday % 2 == 1 {
        Mode::All
    } else {
        Mode::Name
    }
}

/// The effective mode: the first word of the mode file wins, then `env_mode`, then
/// `alternate`; an unknown word is skipped.
pub fn load_mode(mode_file: &Path, env_mode: &str, yday: u32) -> Mode {
    let from_file = fs::read_to_string(mode_file).unwrap_or_default();
    for source in [from_file.as_str(), env_mode] {
        let word = source.split(is_space).find(|w| !w.is_empty());
        match word.map(str::to_lowercase).as_deref() {
            Some("name") => return Mode::Name,
            Some("all") => return Mode::All,
            Some("off") => return Mode::Off,
            Some("alternate") => return alternate_mode(yday),
            _ => {}
        }
    }
    alternate_mode(yday)
}

/// An exchange the relay exported.
#[derive(Debug, Clone, PartialEq)]
pub struct Exchange {
    pub at_ms: i64,
    pub said: String,
    pub reply: String,
}

fn exchange(item: &Value) -> Option<Exchange> {
    let at = item.get("at")?.as_f64()?;
    let said = item.get("said")?.as_str()?;
    if !at.is_finite() || trim(said).is_empty() {
        return None;
    }
    let reply = item
        .get("reply")
        .and_then(Value::as_str)
        .unwrap_or_default();
    Some(Exchange {
        at_ms: (at * 1000.0) as i64,
        said: said.to_string(),
        reply: reply.to_string(),
    })
}

/// The relay's recent exchanges, oldest first. A missing, partial or invalid file is no
/// conversation, and an entry that is not one is skipped.
pub fn load_dialog(path: &Path) -> Vec<Exchange> {
    let data: Option<Value> = fs::read_to_string(path)
        .ok()
        .and_then(|text| serde_json::from_str(&text).ok());
    let mut found: Vec<Exchange> = data
        .as_ref()
        .and_then(|d| d.get("exchanges"))
        .and_then(Value::as_array)
        .map(|raw| raw.iter().filter_map(exchange).collect())
        .unwrap_or_default();
    found.sort_by_key(|e| e.at_ms);
    found
}

/// `text` on one line, at most `limit` characters.
fn squash(text: &str, limit: usize) -> String {
    let words: Vec<&str> = text.split(is_space).filter(|w| !w.is_empty()).collect();
    words.join(" ").chars().take(limit).collect()
}

/// The user message: in a conversation his exchanges with her first, then the earlier lines
/// with their age in seconds, then the last utterance.
pub fn user_prompt(context: &[Line], text: &str, dialog: Option<&[Turn]>) -> String {
    let mut lines: Vec<String> = Vec::new();
    if let Some(dialog) = dialog {
        lines.push("His conversation with Iris, oldest first:".into());
        for turn in dialog {
            let age = turn.age_s;
            lines.push(format!("[{age:.0} s ago] He: {}", squash(&turn.said, 300)));
            if !trim(&turn.reply).is_empty() {
                lines.push(format!("Iris: {}", squash(&turn.reply, DIALOG_REPLY_CHARS)));
            }
        }
        if dialog.is_empty() {
            lines.push("(nothing yet)".into());
        }
        lines.push(String::new());
    }
    lines.push("Earlier in the room, oldest first:".into());
    lines.extend(
        context
            .iter()
            .map(|l| format!("[{:.0} s ago] {}", l.age_s, l.text)),
    );
    if context.is_empty() {
        lines.push("(nothing)".into());
    }
    let tail = [
        "",
        "LAST utterance:",
        "<<<",
        text,
        ">>>",
        "",
        "Is the LAST utterance for Iris? YES or NO.",
    ];
    lines.extend(tail.map(String::from));
    lines.join("\n")
}

/// The system message.
pub fn system_prompt(in_conversation: bool) -> String {
    if in_conversation {
        format!("{SYSTEM_PROMPT}{CONVO_RULE}")
    } else {
        SYSTEM_PROMPT.to_string()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Verdict {
    Yes,
    No,
    Unparsed,
}

/// The first word of the model's reply, upper-cased.
pub fn parse_verdict(reply: &str) -> Verdict {
    let first = reply
        .split(|c: char| !c.is_ascii_alphabetic())
        .find(|w| !w.is_empty());
    match first.map(str::to_ascii_uppercase).as_deref() {
        Some("YES") => Verdict::Yes,
        Some("NO") => Verdict::No,
        _ => Verdict::Unparsed,
    }
}

/// Whether an answer at `answered_ms` is too old to act on.
pub fn is_late(heard_ms: i64, answered_ms: i64, max_age_s: f64) -> bool {
    heard_ms > 0 && (answered_ms.saturating_sub(heard_ms)) as f64 > max_age_s * 1000.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn name_like_as_the_python_tests_have_it() {
        for text in [
            "hey Iris what's up",
            "good morning it is what's the weather",
            "Eris turn off the lamp",
            "hey Iri play music",
            "irs please",
            "is that you Iras",
            "the Irish pub",
            "see you Friday",
        ] {
            assert!(name_like(text), "{text}");
        }
        for text in [
            "what do you want for dinner",
            "this is it",
            "I think it was fine",
            "his story is long",
            "play it again",
            "bit isn't",
            "",
        ] {
            assert!(!name_like(text), "{text}");
        }
    }

    #[test]
    fn one_edit_is_the_levenshtein_distance() {
        // the textbook table, one row per character of `a`
        fn distance(a: &[char], b: &[char]) -> usize {
            let mut row: Vec<usize> = (0..=b.len()).collect();
            for (i, x) in a.iter().enumerate() {
                let mut next = vec![i + 1];
                for (j, y) in b.iter().enumerate() {
                    let change = row[j] + usize::from(x != y);
                    next.push((row[j + 1] + 1).min(next[j] + 1).min(change));
                }
                row = next;
            }
            row[b.len()]
        }
        let words = iris_core::enumerate::strings(&["i", "r", "s", "x"], 5);
        for a in &words {
            let left: Vec<char> = a.chars().collect();
            let right: Vec<char> = NAME.chars().collect();
            assert_eq!(
                within_one_edit(a, NAME),
                distance(&left, &right) <= 1,
                "{a}"
            );
        }
    }

    #[test]
    fn verdicts_and_staleness() {
        assert_eq!(parse_verdict("Yes, it is"), Verdict::Yes);
        assert_eq!(parse_verdict("  no.\n"), Verdict::No);
        for odd in ["maybe", "", "???"] {
            assert_eq!(parse_verdict(odd), Verdict::Unparsed);
        }
        assert!(!is_late(1000, 1000 + 5999, 6.0));
        assert!(is_late(1000, 1000 + 6001, 6.0));
        assert!(!is_late(0, 1_000_000, 6.0));
    }

    #[test]
    fn ages_round_half_to_even_as_python_does() {
        let line = |age_s| Line {
            age_s,
            text: "x".into(),
        };
        let prompt = user_prompt(&[line(3.5), line(2.5)], "y", None);
        assert!(prompt.contains("[4 s ago] x\n[2 s ago] x\n"), "{prompt}");
    }

    #[test]
    fn the_prompt_outside_a_conversation() {
        let context = [Line {
            age_s: 30.0,
            text: "first".into(),
        }];
        assert_eq!(
            user_prompt(&context, "last", None),
            "Earlier in the room, oldest first:\n[30 s ago] first\n\nLAST utterance:\n<<<\n\
             last\n>>>\n\nIs the LAST utterance for Iris? YES or NO."
        );
        assert!(user_prompt(&[], "x", None).contains("\n(nothing)\n"));
    }
}
