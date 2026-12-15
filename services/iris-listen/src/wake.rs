//! The wake decision: whether a transcript wakes Iris, by which rule, how firmly, and what the
//! command after the wake phrase is. Every function is a pure function of the transcript.
//!
//! [`match_wake`] is the one entry point; [`wake_command`] and [`wake_strength`] are thin
//! wrappers over it, and [`barge_words`] is the same word lists applied to a partial transcript
//! while she speaks. Her name decides first: where it stands in the utterance ([`NamePos`])
//! says whether it wakes her at all (never in the middle of a sentence) and what the command
//! is. The rules are tried in this order and the first that matches decides ([`WakeRule`]): the
//! slow "It is", the loose spelling of a short utterance, a [`WAKE`] phrase at the start, her
//! name first or last, and "Friday" at the start. The strength is decided apart from the rule
//! ([`WakeStrength`]).
//!
//! The words are found once by [`words`], which lower-cases the transcript, keeps letters,
//! digits and apostrophes and remembers where each word stood in the original text. The Friday
//! rule is the exception: it reads the original text, because the punctuation after the name
//! matters, and has its own word splitter.

use crate::lev;
use std::ops::Range;

/// Wake phrases as Parakeet writes them for the owner's voice ("Hey Iris" often comes out
/// as "here it is" or "uh it is"). Leading [`FILLER`] words are skipped first. "Friday" is a
/// second name for the same assistant, but an everyday word, so it is not in this list: it wakes
/// her only at the start of an utterance, by [`friday_wake`].
pub const WAKE: &[&str] = &[
    "hey iris",
    "hi iris",
    "hey irish",
    "iris",
    "irish",
    "alice",
    "hey alice",
    "eyeris",
    "ayris",
    "aires",
    "ayres",
    "ires",
    "eris",
    "iras",
    "here it is",
    "hey it is",
    "uh it is",
    "a iris",
];

/// How Parakeet writes a slow "Iris" ("It is") and his "Hey Iris" ("Yeah it is"): wakes only
/// alone or before a comma (see [`match_wake`]), because both start everyday sentences.
pub const SLOW_WAKES: &[&str] = &["it is", "yeah it is"];

/// Her name as single words. It wakes her when it stands first or last in the utterance
/// ([`NamePos`]), never in the middle of a sentence; in a partial transcript while she speaks it
/// interrupts her wherever it stands. "Friday" is not here: it only counts at the start of an
/// utterance ([`friday_wake`]).
pub const NAMES: &[&str] = &["iris", "iris's"];

/// Address and filler words skipped in front of her name when its place in the utterance is
/// decided ([`name_position`]): the union of what the matcher skips in front of a wake phrase
/// ([`FILLER`], the start of the Friday rule) and the usual openers "yeah", "oh", "well" and
/// "please".
pub const LEAD_WORDS: &[&str] = &[
    "hey", "hi", "ok", "okay", "so", "um", "uh", "hmm", "and", "yeah", "oh", "well", "please",
];

/// Words that interrupt Iris while she speaks, even without her name (see [`barge_words`]).
pub const STOP_WORDS: &[&str] = &["stop", "wait", "quiet", "enough", "cancel", "pause"];

/// Words skipped in front of a wake phrase, and in front of the words the loose spelling is looked
/// for in. "uh" is not here, although [`friday_wake`] skips it (and [`WAKE`] holds "uh it is"):
/// "Uh, Iris, play" is a wake by her name standing first ([`LEAD_WORDS`]), not by a phrase at the
/// start.
pub const FILLER: &[&str] = &["okay", "ok", "so", "um", "hmm", "and"];

/// Edit distance within which a short utterance still counts as "iris", "hey iris" or "hi iris"
/// (see [`loose_bare_wake`]): one wrong, missing or extra letter ("iri", "eris", "irs").
const IRIS_EDITS: usize = 1;

/// A word of a transcript: its lower-case letters, digits and apostrophes, and where it stood in
/// the original text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Word {
    /// The word, lower-cased.
    pub text: String,
    /// Byte range of the word in the original text. Both ends are character boundaries.
    pub span: Range<usize>,
}

/// One lower-case character of a transcript and the byte range of the original character it was
/// made from. A character that lower-cases to several ("İ" becomes "i" and a combining dot) gives
/// several of these with the same range.
struct Lower {
    c: char,
    from: usize,
    to: usize,
}

/// `text` as lower-case characters, each with the original character it came from.
fn lowered(text: &str) -> Vec<Lower> {
    text.char_indices()
        .flat_map(|(i, c)| {
            let to = i + c.len_utf8();
            c.to_lowercase().map(move |c| Lower { c, from: i, to })
        })
        .collect()
}

/// The words of `text`: runs of letters, digits and apostrophes in the lower-cased text, each
/// with its byte range in the original. Anything else separates words, so "Hey-Iris,what" is
/// four words, "hey", "iris", "what", and a word is never empty.
pub fn words(text: &str) -> Vec<Word> {
    let mut out: Vec<Word> = Vec::new();
    let mut inside = false;
    for l in lowered(text) {
        let letter = l.c.is_alphanumeric() || l.c == '\'';
        match (letter, inside, out.last_mut()) {
            (true, true, Some(w)) => {
                w.text.push(l.c);
                w.span.end = l.to;
            }
            (true, _, _) => out.push(Word {
                text: l.c.to_string(),
                span: l.from..l.to,
            }),
            _ => {}
        }
        inside = letter;
    }
    out
}

/// Any 1 to 3 words (after the leading fillers) whose letters are within one edit of "iris",
/// "hey iris" or "hi iris" count as a bare wake: the name said on its own, then a pause, however
/// the recogniser spelled it. One edit keeps near-spellings ("Iri.", "Eris.", "Irs.", "Hey Iri")
/// and drops ordinary short words two edits away ("This.", "His.", "Paris.", "Is it?"). Only
/// Iris is matched loosely; "Friday" is never matched by spelling ([`friday_wake`]).
pub fn loose_bare_wake(words: &[&str]) -> bool {
    if words.is_empty() || words.len() > 3 {
        return false;
    }
    let joined: String = words
        .concat()
        .chars()
        .filter(|c| c.is_ascii_alphabetic())
        .collect();
    if joined.len() < 3 {
        return false;
    }
    const TARGETS: [&str; 3] = ["iris", "heyiris", "hiiris"];
    TARGETS.iter().any(|t| lev(&joined, t) <= IRIS_EDITS)
}

/// Where her name ([`NAMES`]) stands in an utterance, after the leading [`LEAD_WORDS`] are
/// dropped (see [`name_position`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NamePos {
    /// Nothing but the name is left: a bare call, "Iris." or "Hey, Iris?".
    Alone,
    /// The name is the first word left and words follow it: "Iris, play some music."
    First,
    /// The name is the last word and words come before it: "Play some music, Iris."
    Last,
    /// Anywhere else, a sentence that only mentions her: "Did you ask Iris about it?" It never
    /// wakes her, so it never appears in a [`WakeMatch`].
    Mid,
}

impl NamePos {
    /// The word used for the position in the log lines (`name_at=<pos>`) and in the spool
    /// json (`"name_at"`).
    pub fn as_str(self) -> &'static str {
        match self {
            NamePos::Alone => "alone",
            NamePos::First => "first",
            NamePos::Last => "last",
            NamePos::Mid => "mid",
        }
    }
}

/// The most words a misspelled greeting in front of her name can have ([`lead_len`]): with her
/// name they make the three words the loose rule reads at most.
const SLIP_WORDS: usize = 2;

/// How many words at the start of `all` are address or filler: the [`LEAD_WORDS`], and after
/// them a greeting the recogniser misspelled, when it stands directly in front of her name. One
/// or two words are such a greeting when, read together with her name, they are within the
/// loose spelling of "iris", "hey iris" or "hi iris" ([`loose_bare_wake`]): the "a" of "A Iris",
/// the "I" of "I Iris, play music", the "a hey" of "A hey Iris". "The Iris" and "Is Iris" are
/// not. Said alone, such words already wake her by the loose rule, so they must not stop waking
/// her when a command follows.
fn lead_len(all: &[Word]) -> usize {
    let is_lead = |w: &Word| LEAD_WORDS.contains(&w.text.as_str());
    let n = all.iter().take_while(|w| is_lead(w)).count();
    let rest = all.get(n..).unwrap_or_default();
    let Some(name) = rest.iter().position(|w| NAMES.contains(&w.text.as_str())) else {
        return n;
    };
    let greeting: Vec<&str> = rest.iter().take(name).map(|w| w.text.as_str()).collect();
    let slip =
        (1..=SLIP_WORDS).contains(&name) && loose_bare_wake(&[greeting, vec!["iris"]].concat());
    if slip {
        n + name
    } else {
        n
    }
}

/// Where her name stands in `all` ([`words`] of a transcript) and the index of the word that
/// decides it: the first word left after the leading words for [`NamePos::Alone`] and
/// [`NamePos::First`], the last word for [`NamePos::Last`], the first occurrence for
/// [`NamePos::Mid`]. `None` when the transcript does not hold her name as a word. Only a single
/// name is `Alone`: "Iris, Iris" has words after its first name and is `First`.
fn locate(all: &[Word]) -> Option<(NamePos, usize)> {
    let is_name = |w: &Word| NAMES.contains(&w.text.as_str());
    let first_name = all.iter().position(is_name)?;
    let lead = lead_len(all);
    if all.len() == lead + 1 {
        return Some((NamePos::Alone, lead));
    }
    if first_name == lead {
        return Some((NamePos::First, first_name));
    }
    match all.iter().rposition(is_name) {
        Some(last) if last + 1 == all.len() => Some((NamePos::Last, last)),
        _ => Some((NamePos::Mid, first_name)),
    }
}

/// Where her name stands in `text`: after dropping the leading [`LEAD_WORDS`], [`NamePos::Alone`]
/// when only the name is left, [`NamePos::First`] when it is the first word left and words
/// follow, [`NamePos::Last`] when it is the last word and words come before it, else
/// [`NamePos::Mid`] (also when the name stands twice and neither the first nor the last word is
/// it; a name that is both first and last is `First`). `None` when the transcript does not hold
/// her name as a word ([`NAMES`]).
pub fn name_position(text: &str) -> Option<NamePos> {
    locate(&words(text)).map(|(pos, _)| pos)
}

/// The text before the word at index `at`, with the separators in front of that word ("," ";"
/// ":" "-" and spaces) cut off and its whitespace squeezed to single spaces.
fn before_word(text: &str, all: &[Word], at: usize) -> String {
    let end = all.get(at).map_or(0, |w| w.span.start);
    let before = text.get(..end).unwrap_or_default();
    let before = before.trim_end_matches(|c: char| c.is_whitespace() || ",;:-".contains(c));
    before.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Whether `c` belongs to a word for [`friday_wake`]: a letter, a digit or an apostrophe.
fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '\'' || c == '\u{2019}'
}

/// The next word of `s` and the text after it, punctuation untouched; `None` when `s` holds
/// no more words.
fn next_word(s: &str) -> Option<(&str, &str)> {
    let s = s.trim_start_matches(|c: char| !is_word_char(c));
    if s.is_empty() {
        return None;
    }
    let end = s.find(|c: char| !is_word_char(c)).unwrap_or(s.len());
    Some(s.split_at(end))
}

/// Skip the address words ("hey", "hi", "ok", "okay") and hesitations ("um", "uh", "hmm", "so")
/// at the start of `text`. When the next word is "friday" (not "fridays"), returns whether an
/// address word was skipped and the text after "friday", punctuation untouched.
fn friday_lead(text: &str) -> Option<(bool, &str)> {
    let (mut addressed, mut rest) = (false, text);
    loop {
        let (word, after) = next_word(rest)?;
        rest = after;
        match word.to_lowercase().as_str() {
            "hey" | "hi" | "ok" | "okay" => addressed = true,
            "um" | "uh" | "hmm" | "so" => {}
            "friday" => return Some((addressed, rest)),
            _ => return None,
        }
    }
}

/// First words that open a request after a leading "Friday". Parakeet drops the comma after a
/// leading "Friday" ("Friday what time is it?", even for "Friday. What time is it?"), so
/// punctuation alone would miss him; a question word or a command verb is the other sign that
/// he is talking to her. Kept to words that rarely follow "Friday" in ordinary talk ("next",
/// "call", "show" or "start" do: "Friday next week", "Friday call is at three").
const REQUEST_STARTS: &[&str] = &[
    "what", "what's", "whats", "when", "where", "who", "how", "why", "which", "play", "pause",
    "stop", "resume", "skip", "turn", "set", "tell", "remind", "add", "send", "give", "find",
    "search", "put", "mute", "unmute", "volume", "please", "lamp", "brighten",
];

/// Whether `rest`, the text after a leading "Friday", opens a request: its first word is one of
/// [`REQUEST_STARTS`], or it is "can", "could", "would" or "will" followed by "you".
fn opens_request(rest: &str) -> bool {
    let Some((first, after)) = next_word(rest) else {
        return false;
    };
    let first = first.to_lowercase().replace('\u{2019}', "'");
    if REQUEST_STARTS.contains(&first.as_str()) {
        return true;
    }
    let modal = matches!(first.as_str(), "can" | "could" | "would" | "will");
    modal && next_word(after).is_some_and(|(w, _)| w.eq_ignore_ascii_case("you"))
}

/// "Friday" is her second name, but an everyday word ("see you Friday"), so it wakes her only
/// at the very start of an utterance. Address words (`hey`, `hi`, `ok`, `okay`) and hesitations
/// (`um`, `uh`, `hmm`, `so`) may come first; then "Friday" must be the next word, and it wakes
/// when it was addressed (an address word came before it), or is the last word, or is
/// immediately followed by `,` `.` `!` or `?` in the original text, or the words after it open
/// a request (`opens_request`: "Friday what time is it"). It is matched on the
/// original transcript (punctuation matters), never mid-sentence and never by loose spelling.
/// Returns the command after it, with leading punctuation removed and the original casing
/// (empty for a bare wake), or `None` when "Friday" does not wake her.
pub fn friday_wake(text: &str) -> Option<String> {
    let (addressed, rest) = friday_lead(text)?;
    let is_last = next_word(rest).is_none();
    let marked = rest.starts_with([',', '.', '!', '?']);
    if !(addressed || is_last || marked || opens_request(rest)) {
        return None;
    }
    Some(rest.trim_start_matches(is_lead_in).trim_end().to_string())
}

/// Whitespace and the punctuation that may stand between a wake word and the command that
/// follows it: `, . ! ? ; : -` and the ellipsis.
fn is_lead_in(c: char) -> bool {
    c.is_whitespace() || matches!(c, ',' | '.' | '!' | '?' | ';' | ':' | '-' | '\u{2026}')
}

/// A [`SLOW_WAKES`] phrase alone (`Some("")`) or before a comma (`Some(command)`), else
/// `None`. His slow "Iris" transcribes as "It is" and his "Hey Iris" as "Yeah it is"; only
/// those two shapes count, with nothing in front of them. A longer sentence that starts "It is
/// ..." or "Yeah it is ..." does not wake by this rule (a very short one may still wake by
/// [`loose_bare_wake`]: "It is." is within one edit of "iris").
fn slow_wake(text: &str) -> Option<String> {
    let t = text.trim();
    let low = slow_chars(t);
    let bare = low
        .iter()
        .rposition(|l| l.c.is_alphanumeric())
        .map_or(0, |i| i + 1);
    SLOW_WAKES.iter().find_map(|phrase| {
        let n = phrase.chars().count();
        if !starts_with(&low, phrase) {
            return None;
        }
        if bare == n {
            return Some(String::new());
        }
        // the cut is where the original character of the comma ends, not a length of the
        // lower-cased copy, which is not the length of the original
        let comma = low.get(n).filter(|l| l.c == ',')?;
        Some(t.get(comma.to..)?.trim().to_string())
    })
}

/// The lower-case characters of the trimmed text `t`, with the comma of a leading "yeah, it is"
/// taken out so that it reads "yeah it is". Every character still knows its place in `t`.
fn slow_chars(t: &str) -> Vec<Lower> {
    let mut low = lowered(t);
    if starts_with(&low, "yeah, it is") {
        low.remove(4);
    }
    low
}

/// Whether the lower-case characters `low` start with the characters of `prefix`.
fn starts_with(low: &[Lower], prefix: &str) -> bool {
    prefix.chars().count() <= low.len() && low.iter().zip(prefix.chars()).all(|(l, c)| l.c == c)
}

/// How firm a wake match is. The name is a wake on its own; a sound-alike is only a hint
/// that the keyword spotter can confirm (see [`crate::KwsMode`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WakeStrength {
    /// Her name "iris" or "iris's" as a word that stands alone, first or last in the utterance
    /// ([`NamePos`]), or a leading "Friday" ([`friday_wake`]).
    Name,
    /// Every other wake: a sound-alike from [`WAKE`] ("here it is", "alice", "eris", "irish"),
    /// a loose spelling of a short utterance ([`loose_bare_wake`]) or the special "It is". The
    /// listener plays no acknowledgement for it and does not turn the music down.
    Weak,
}

impl WakeStrength {
    /// The word used in the `SHADOW` and `ENFORCE` event lines.
    pub fn as_str(self) -> &'static str {
        match self {
            WakeStrength::Name => "name",
            WakeStrength::Weak => "weak",
        }
    }
}

/// Which rule of [`match_wake`] matched. The rules are tried in the order of this list, and the
/// first that matches decides, so an earlier rule can take a transcript a later one would also
/// match.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WakeRule {
    /// "It is" or "Yeah it is" alone or before a comma ([`SLOW_WAKES`]).
    SlowItIs,
    /// One to three words spelled close to "iris", "hey iris" or "hi iris" ([`loose_bare_wake`]),
    /// when no [`WAKE`] phrase is followed by more words. It comes before the phrase list, so a
    /// lone "Iris." or "Hey Iris" is matched by this rule, and so are short ordinary words such
    /// as "This." or "Paris.".
    LooseBare,
    /// A [`WAKE`] phrase at the start, after leading [`FILLER`] words; the command follows it.
    Phrase,
    /// Her name ([`NAMES`]) as a word that stands first after leading [`LEAD_WORDS`] other than
    /// a [`WAKE`] phrase, or last: the command is the text after it (first) or before it (last).
    NameAnywhere,
    /// "Friday" at the start of the utterance ([`friday_wake`]).
    Friday,
}

impl WakeRule {
    /// The word used for the rule in the `SHADOW` and `ENFORCE` event lines (`rule=<name>`).
    pub fn as_str(self) -> &'static str {
        match self {
            WakeRule::SlowItIs => "slow_it_is",
            WakeRule::LooseBare => "loose_bare",
            WakeRule::Phrase => "phrase",
            WakeRule::NameAnywhere => "name_anywhere",
            WakeRule::Friday => "friday",
        }
    }
}

/// A wake match: the command, how firm the match is, which rule made it and where her name stood.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WakeMatch {
    /// The command: the text after the wake phrase or her name, or the text before her name when
    /// it comes last; empty for a bare wake.
    pub command: String,
    /// How firm the match is.
    pub strength: WakeStrength,
    /// Which rule matched.
    pub rule: WakeRule,
    /// Where her name stood ([`NamePos::Alone`], [`NamePos::First`] or [`NamePos::Last`]) for a
    /// wake by name; `None` for "Friday" and for a sound-alike wake.
    pub name_at: Option<NamePos>,
}

/// The number of words in `phrase` when `words` starts with all of them.
fn starts_with_phrase(words: &[&str], phrase: &str) -> Option<usize> {
    let n = phrase.split(' ').count();
    let same = words.len() >= n && words.iter().zip(phrase.split(' ')).all(|(a, b)| *a == b);
    same.then_some(n)
}

/// Whether `words` starts with `phrase` and has more words after it.
fn phrase_then_more(words: &[&str], phrase: &str) -> bool {
    starts_with_phrase(words, phrase).is_some_and(|n| words.len() > n)
}

/// Where the command starts in `text`, given where the wake phrase ends (`wake_end`) and where
/// the first word after it starts (`first`). Normally that is the start of the whitespace
/// separated piece of text the word is in, so punctuation stuck to the front of it stays ("play"
/// in quotes, a bracket). When the word is stuck to the wake phrase itself ("Iris,what", "Iris-ish")
/// the command starts after the separator that follows the wake phrase.
fn command_start(text: &str, wake_end: usize, first: usize) -> usize {
    let piece = text
        .get(..first)
        .unwrap_or_default()
        .char_indices()
        .rev()
        .find(|&(_, c)| c.is_whitespace())
        .map_or(0, |(i, c)| i + c.len_utf8());
    if piece >= wake_end {
        return piece;
    }
    let between = text.get(wake_end..first).unwrap_or_default();
    between
        .char_indices()
        .find(|&(_, c)| !is_lead_in(c))
        .map_or(first, |(i, _)| wake_end + i)
}

/// The command after the `n` wake words that start `ws` (the words after the leading fillers):
/// the original text from the first word after the wake phrase ([`command_start`]) on, with its
/// whitespace squeezed to single spaces. Empty when no word follows the wake phrase.
fn phrase_command(text: &str, ws: &[Word], n: usize) -> String {
    let wake_end = n
        .checked_sub(1)
        .and_then(|i| ws.get(i))
        .map_or(0, |w| w.span.end);
    let Some(first) = ws.get(n) else {
        return String::new();
    };
    let start = command_start(text, wake_end, first.span.start);
    let command = text.get(start..).unwrap_or_default();
    command.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// The first rule that matches `text` and the command it gives. `all` is [`words`] of `text`.
fn match_rule(text: &str, all: &[Word]) -> Option<(String, WakeRule)> {
    if let Some(command) = slow_wake(text) {
        return Some((command, WakeRule::SlowItIs));
    }
    let lead = all
        .iter()
        .take_while(|w| FILLER.contains(&w.text.as_str()))
        .count();
    let ws = all.get(lead..).unwrap_or_default();
    let strs: Vec<&str> = ws.iter().map(|w| w.text.as_str()).collect();
    if loose_bare_wake(&strs) && !WAKE.iter().any(|p| phrase_then_more(&strs, p)) {
        return Some((String::new(), WakeRule::LooseBare));
    }
    if let Some(n) = WAKE.iter().find_map(|p| starts_with_phrase(&strs, p)) {
        return Some((phrase_command(text, ws, n), WakeRule::Phrase));
    }
    // Her name outside a leading phrase: match_wake has already ruled out a name in the
    // middle of a sentence and takes the command from where the name stands.
    if strs.iter().any(|w| NAMES.contains(w)) {
        return Some((text.trim().to_string(), WakeRule::NameAnywhere));
    }
    // "Friday" last and only at the start: it never changes how an Iris phrase matches
    friday_wake(text).map(|command| (command, WakeRule::Friday))
}

/// The match for a transcript whose name stands at `pos` (the word at index `at` of `all`, see
/// [`locate`]) and which `rule` matched. The name decides the command: nothing for
/// [`NamePos::Alone`], the text after it for [`NamePos::First`], the text before it for
/// [`NamePos::Last`]. A short utterance the loose rule took for the bare name stays a bare wake
/// whatever its spelling ("A iris", "I iris"), and a name last is always the name rule.
fn name_match(text: &str, all: &[Word], (pos, at): (NamePos, usize), rule: WakeRule) -> WakeMatch {
    let (pos, rule) = match (pos, rule) {
        (_, WakeRule::LooseBare) => (NamePos::Alone, rule),
        (NamePos::Last, _) => (pos, WakeRule::NameAnywhere),
        _ => (pos, rule),
    };
    let command = match pos {
        NamePos::First => phrase_command(text, all, at + 1),
        NamePos::Last => before_word(text, all, at),
        NamePos::Alone | NamePos::Mid => String::new(),
    };
    WakeMatch {
        command,
        strength: WakeStrength::Name,
        rule,
        name_at: Some(pos),
    }
}

/// Match a transcript against the wake rules ([`WakeRule`]). `None` when it does not start with a
/// wake phrase and her name "Iris" is not in it, and also when her name stands in the middle of a
/// sentence ([`NamePos::Mid`]), whatever else the utterance starts with. Otherwise the command
/// (empty for a bare wake; the original casing and punctuation, with whitespace squeezed to single
/// spaces for a command taken after a phrase or name or before a name), how firm the match is,
/// the rule that made it and where her name stood. "Friday" counts only at the start of the
/// utterance, under the rule in [`friday_wake`].
pub fn match_wake(text: &str) -> Option<WakeMatch> {
    let all = words(text);
    let named = locate(&all);
    if matches!(named, Some((NamePos::Mid, _))) {
        return None;
    }
    let (command, rule) = match_rule(text, &all)?;
    if let Some(at) = named {
        return Some(name_match(text, &all, at, rule));
    }
    let friday = friday_wake(text).is_some();
    Some(WakeMatch {
        command,
        strength: if friday {
            WakeStrength::Name
        } else {
            WakeStrength::Weak
        },
        rule,
        name_at: None,
    })
}

/// The command after the wake phrase in `text` ([`match_wake`]): `None` when it does not wake,
/// `Some("")` for a bare wake phrase.
pub fn wake_command(text: &str) -> Option<String> {
    match_wake(text).map(|m| m.command)
}

/// The strength [`match_wake`] gives a wake in `text`: [`WakeStrength::Name`] for her name
/// standing alone, first or last or a leading "Friday", else [`WakeStrength::Weak`] (also for a
/// transcript that does not wake).
pub fn wake_strength(text: &str) -> WakeStrength {
    match_wake(text).map_or(WakeStrength::Weak, |m| m.strength)
}

/// Whether a partial transcript, heard while Iris is speaking, is worth cutting her off for:
/// it holds one of her [`NAMES`] or a [`STOP_WORDS`] word, as whole words, or it starts with
/// a "Friday" wake ([`friday_wake`]: "Friday, stop" interrupts, a TV line "see you Friday"
/// does not). Other speech, such as a TV in the room, does not interrupt her.
pub fn barge_words(partial: &str) -> bool {
    // Only her real names: the WAKE sound-alikes ("here it is", "irish") are everyday TV
    // speech, and a barge-in cuts her off mid-reply.
    words(partial).iter().any(|w| {
        let w = w.text.as_str();
        NAMES.contains(&w) || STOP_WORDS.contains(&w)
    }) || friday_wake(partial).is_some()
}

/// What a barge-in asks the relay to do, written as the one line of `.barge`. The order is the
/// strength: a later, weaker kind never replaces a stronger one that has not been read yet.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum BargeKind {
    /// Stop speaking, nothing else (today's barge; also an empty or unknown `.barge`).
    Name,
    /// Pause: stop speaking and keep the rest of the reply for a resume phrase.
    Hold,
    /// Cancel every voice request in flight.
    Stop,
}

impl BargeKind {
    /// The word `.barge` and the log line carry.
    pub fn as_str(self) -> &'static str {
        match self {
            BargeKind::Name => "name",
            BargeKind::Hold => "hold",
            BargeKind::Stop => "stop",
        }
    }

    /// What the content of a `.barge` file says: `stop`, `hold`, anything else (empty included)
    /// is [`BargeKind::Name`], so an old file keeps its old meaning.
    pub fn parse(content: &str) -> BargeKind {
        match content.trim() {
            "stop" => BargeKind::Stop,
            "hold" => BargeKind::Hold,
            _ => BargeKind::Name,
        }
    }
}

/// Whole utterances that cancel: said alone (or twice), nothing else. Normalised text, see
/// [`barge_core`]. The relay keeps the same list for its own fast path.
pub const STOP_PHRASES: &[&str] = &[
    "stop",
    "stop it",
    "stop that",
    "stop talking",
    "cancel",
    "cancel it",
    "cancel that",
    "never mind",
    "nevermind",
    "forget it",
    "forget that",
    "enough",
    "thats enough",
    "shut up",
    "be quiet",
    "quiet",
];

/// Whole utterances that pause her reply, same rules as [`STOP_PHRASES`].
pub const HOLD_PHRASES: &[&str] = &[
    "wait",
    "wait a sec",
    "wait a second",
    "wait a minute",
    "hold on",
    "hold up",
    "one sec",
    "one second",
    "just a sec",
    "just a second",
    "hang on",
    "pause",
];

/// Address words skipped in front of a barge phrase ("Okay, stop").
const BARGE_LEAD: &[&str] = &["hey", "hi", "ok", "okay", "so", "um", "uh", "hmm"];

/// The words of `text` without the address around a barge phrase: leading address words, her
/// names and "Friday", trailing "please", her names and "Friday". Apostrophes are dropped before
/// the words are cut (as the relay does), so "that's" is "thats" and "Iris's" is "iriss", which
/// is not her name on either side. Returns the text with the apostrophes gone (so the word spans
/// index it), the words that are left and whether her name or "Friday" was among the words
/// skipped.
fn barge_core(text: &str) -> (String, Vec<Word>, bool) {
    let text = text.replace(['\'', '\u{2019}'], "");
    let mut ws = words(&text);
    let is_name = |w: &Word| NAMES.contains(&w.text.as_str()) || w.text == "friday";
    let lead = |w: &Word| BARGE_LEAD.contains(&w.text.as_str()) || is_name(w);
    let skip = ws.iter().take_while(|w| lead(w)).count();
    let mut named = ws[..skip].iter().any(is_name);
    ws.drain(..skip);
    while let Some(w) = ws.last() {
        if w.text != "please" && !is_name(w) {
            break;
        }
        named |= is_name(w);
        ws.pop();
    }
    (text, ws, named)
}

/// Whether `ws` is exactly one phrase of `list`, or that phrase twice in a row.
fn is_phrase(ws: &[Word], list: &[&str]) -> bool {
    let join = |part: &[Word]| {
        part.iter()
            .map(|w| w.text.as_str())
            .collect::<Vec<_>>()
            .join(" ")
    };
    if ws.is_empty() {
        return false;
    }
    if list.contains(&join(ws).as_str()) {
        return true;
    }
    let half = ws.len() / 2;
    ws.len().is_multiple_of(2)
        && join(&ws[..half]) == join(&ws[half..])
        && list.contains(&join(&ws[..half]).as_str())
}

/// [`BargeKind::Stop`] or [`BargeKind::Hold`] when the whole utterance is a stop or a hold phrase
/// (see [`STOP_PHRASES`], [`HOLD_PHRASES`]; said once or twice, with address words, her name and
/// "please" around it ignored), else `None`: "Stop playing", "wait for me" and "pause the music"
/// are not.
pub fn whole_barge(text: &str) -> Option<BargeKind> {
    let (_, ws, _) = barge_core(text);
    if is_phrase(&ws, STOP_PHRASES) {
        Some(BargeKind::Stop)
    } else if is_phrase(&ws, HOLD_PHRASES) {
        Some(BargeKind::Hold)
    } else {
        None
    }
}

/// A stop or hold phrase that is a clause of its own at the start of a longer utterance, set
/// off by punctuation ("Stop, play some jazz instead.", "Wait, make it Tuesday."): `Stop` for a
/// stop phrase, `Name` for a hold phrase (it interrupts her speech, nothing more). "Stop playing
/// the music" has no clause break and is neither.
pub fn leading_barge(text: &str) -> Option<BargeKind> {
    let (text, ws, _) = barge_core(text);
    // a word of a longer phrase is part of it: try the longest phrases first
    let mut found: Option<(usize, BargeKind)> = None;
    for (list, kind) in [
        (STOP_PHRASES, BargeKind::Stop),
        (HOLD_PHRASES, BargeKind::Name),
    ] {
        for p in list {
            let n = p.split(' ').count();
            let same = ws.len() > n && ws[..n].iter().zip(p.split(' ')).all(|(w, s)| w.text == s);
            let broken = same
                && text[ws[n - 1].span.end..]
                    .trim_start()
                    .starts_with([',', '.', '!', '?', ';', ':', '\u{2026}']);
            if broken && found.is_none_or(|(m, _)| n > m) {
                found = Some((n, kind));
            }
        }
    }
    found.map(|(_, k)| k)
}

/// What a finished utterance does to `.barge` ([`barge_action`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BargeAction {
    /// Nothing: outside every window, or no stop or hold phrase, or a phrase the room's other
    /// voices could have said.
    None,
    /// The whole utterance is a stop or hold phrase: write this kind and consume it.
    Consume(BargeKind),
    /// The whole utterance is a stop phrase and the only thing open is the listener's own
    /// unspooled session: consume it and drop the session, write nothing (nothing of hers is
    /// in flight for the relay to cancel).
    Drop,
    /// A stop or hold phrase leads a longer utterance: write this kind, route the utterance as
    /// before.
    Lead(BargeKind),
}

/// Where a finished utterance was heard ([`barge_action`]).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct BargeCtx {
    /// She is speaking, or a barge-in was written for this capture.
    pub talking: bool,
    /// A request is in flight (`.pending`; she may be silent).
    pub pending: bool,
    /// The listener holds an open session with a command in it, not yet spooled.
    pub session: bool,
    /// Other talk is going on in the room: as many utterances with words in them without a wake
    /// phrase just before this one as make a weak wake "over other talk" (`WAKE_BUSY_S`).
    pub busy: bool,
    /// The utterance was routed as `ignored` (it is no wake, follow-up or media command).
    pub ignored: bool,
}

/// The rule for a finished utterance. Outside every window the answer is [`BargeAction::None`],
/// so a bare "stop" keeps today's routing.
///
/// - While she talks, a whole phrase is consumed as it is (her own voice is taken out of the
///   audio, and speed matters), a leading stop phrase writes `stop`, a leading hold phrase
///   `name`.
/// - While she is silent and a request is in flight, a whole phrase is consumed, but when the
///   room is busy only if her name is in it ("Iris, stop"): a TV or the far end of a call says
///   a bare "Stop." too. A leading stop phrase on an `ignored` utterance counts only when her
///   name leads it; a hold phrase that leads does nothing (nothing is speaking to interrupt).
/// - With only the listener's own session open (no request in flight, she is silent), a whole
///   stop phrase, under the same busy rule, drops that session ([`BargeAction::Drop`]); a hold
///   phrase or a leading phrase is left to the session as before.
pub fn barge_action(text: &str, ctx: BargeCtx) -> BargeAction {
    let BargeCtx {
        talking,
        pending,
        session,
        busy,
        ignored,
    } = ctx;
    if !talking && !pending && !session {
        return BargeAction::None;
    }
    let (_, _, named) = barge_core(text);
    if let Some(k) = whole_barge(text) {
        let silent_ok = !busy || named;
        return whole_in_window(k, ctx, silent_ok);
    }
    match leading_barge(text) {
        Some(k) if talking => BargeAction::Lead(k),
        Some(BargeKind::Stop) if pending && (named || !ignored) => {
            BargeAction::Lead(BargeKind::Stop)
        }
        _ => BargeAction::None,
    }
}

/// [`barge_action`] for a whole phrase of kind `k`; `silent_ok`: the room is quiet or her name is
/// in the phrase.
fn whole_in_window(k: BargeKind, ctx: BargeCtx, silent_ok: bool) -> BargeAction {
    if ctx.talking {
        BargeAction::Consume(k)
    } else if !silent_ok {
        BargeAction::None
    } else if ctx.pending {
        BargeAction::Consume(k)
    } else if k == BargeKind::Stop {
        BargeAction::Drop
    } else {
        BargeAction::None
    }
}

/// The kind a partial transcript, heard while she speaks, writes to `.barge`: `stop` when it is
/// already a whole stop phrase or leads with one, `hold` when it is a whole hold phrase,
/// `name` for her name or a stop word anywhere ([`barge_words`], today's rule), else `None`.
pub fn partial_barge(partial: &str) -> Option<BargeKind> {
    match (whole_barge(partial), leading_barge(partial)) {
        (Some(k), _) => Some(k),
        (None, Some(BargeKind::Stop)) => Some(BargeKind::Stop),
        _ if barge_words(partial) => Some(BargeKind::Name),
        _ => None,
    }
}

#[cfg(test)]
mod wake_tests {
    use super::{friday_wake, name_position, wake_command, NamePos};
    #[test]
    fn yeah_it_is_wakes_alone_or_before_a_comma() {
        assert_eq!(wake_command("Yeah it is."), Some(String::new()));
        assert_eq!(wake_command("Yeah, it is"), Some(String::new()));
        assert_eq!(
            wake_command("Yeah it is, play some music."),
            Some("play some music.".to_string())
        );
        assert_eq!(
            wake_command("Yeah, it is, what time is it?"),
            Some("what time is it?".to_string())
        );
        assert_eq!(wake_command("Yeah it is the same."), None);
    }

    #[test]
    fn bare_variants_wake() {
        for t in [
            "Iris.",
            "Iris?",
            "It is.",
            "Aires",
            "Alice.",
            "Ires.",
            "Eris.",
            "Iras",
            "Hey Iris.",
            "Hi Iris",
            "Here it is.",
            "Uh it is.",
            "Yeah it is.",
            "Yeah, it is?",
            "Irish.",
            "I ris",
            "Eyeris",
            "Hey, Iris?",
            "Okay, Iris.",
            "Irus.",
            "Airis?",
            "Hey Irus.",
            "Iriss",
        ] {
            assert_eq!(
                wake_command(t),
                Some(String::new()),
                "{t:?} should be a bare wake"
            );
        }
    }
    #[test]
    fn wake_with_command() {
        assert_eq!(
            wake_command("Iris, play some music.").as_deref(),
            Some("play some music.")
        );
        assert_eq!(
            wake_command("Alice, play some songs for a moment, will you?").as_deref(),
            Some("play some songs for a moment, will you?")
        );
        assert_eq!(
            wake_command("Okay Iris, set a timer for 10 minutes.").as_deref(),
            Some("set a timer for 10 minutes.")
        );
    }
    #[test]
    fn a_name_first_or_last_wakes_with_the_command_next_to_it() {
        for (t, command) in [
            ("Well, Iris, what time is it?", "what time is it?"),
            ("Uh, Iris, play some music.", "play some music."),
            ("Can you hear me, Iris?", "Can you hear me"),
            ("Thanks IRIS", "Thanks"),
        ] {
            assert_eq!(wake_command(t).as_deref(), Some(command), "{t:?}");
        }
    }
    #[test]
    fn a_name_mid_sentence_does_not_wake() {
        for t in [
            "Okay, but Iris, what time is it?",
            "Did you ask Iris about it?",
            "I asked Iris's opinion",
            "Alice, ask Iris to play some music.",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
            assert_eq!(name_position(t), Some(NamePos::Mid), "{t:?}");
        }
    }
    #[test]
    fn a_name_first_so_far_stays_first_as_more_words_arrive() {
        for sentence in [
            "iris play the next song",
            "hey iris what time is it",
            "well iris, set a timer for five minutes",
            "a iris what is the weather",
            "oh please iris lamp on and iris",
        ] {
            let seen: Vec<NamePos> = positions_by_prefix(sentence)
                .into_iter()
                .flatten()
                .collect();
            assert!(
                matches!(seen.first(), Some(NamePos::Alone | NamePos::First)),
                "{sentence:?}: {seen:?}"
            );
            let rest = seen.get(1..).unwrap_or_default();
            assert!(
                rest.iter().all(|p| *p == NamePos::First),
                "{sentence:?}: {seen:?}"
            );
        }
    }

    /// The name position of each prefix of `sentence`, one more word at a time.
    fn positions_by_prefix(sentence: &str) -> Vec<Option<NamePos>> {
        let words: Vec<&str> = sentence.split(' ').collect();
        (1..=words.len())
            .map(|n| name_position(&words[..n].join(" ")))
            .collect()
    }

    #[test]
    fn a_name_last_so_far_becomes_mid_when_more_words_arrive() {
        assert_eq!(name_position("pause the music iris"), Some(NamePos::Last));
        assert_eq!(
            name_position("pause the music iris and"),
            Some(NamePos::Mid)
        );
        assert_eq!(
            wake_command("pause the music iris").as_deref(),
            Some("pause the music")
        );
        assert_eq!(wake_command("pause the music iris and play jazz"), None);
    }

    #[test]
    fn the_name_position_ignores_leading_address_and_filler_words() {
        for (t, pos) in [
            ("Iris", Some(NamePos::Alone)),
            (
                "Hey, hey, okay so um uh hmm and yeah oh well please Iris.",
                Some(NamePos::Alone),
            ),
            ("A iris", Some(NamePos::Alone)),
            ("Well, Iris, play", Some(NamePos::First)),
            ("Iris, play Iris", Some(NamePos::First)),
            ("Hey, play, Iris", Some(NamePos::Last)),
            ("Play Iris by the Goo Goo Dolls, Iris", Some(NamePos::Last)),
            ("Play Iris by the Goo Goo Dolls", Some(NamePos::Mid)),
            ("Tell Iris and Iris to go", Some(NamePos::Mid)),
            ("Alice, Iris", Some(NamePos::Last)),
            ("Irish, play", None),
            ("", None),
        ] {
            assert_eq!(name_position(t), pos, "{t:?}");
        }
    }
    #[test]
    fn friday_at_the_start_wakes_with_the_command_after_it() {
        for (t, command) in [
            ("Friday, pause the music.", "pause the music."),
            ("Hey Friday pause the music", "pause the music"),
            ("Okay Friday what time is it?", "what time is it?"),
            ("OK, Friday, next song.", "next song."),
            ("Um, Friday, what's the weather?", "what's the weather?"),
            ("friday, STOP the song", "STOP the song"),
            ("Hi Friday: set a timer.", "set a timer."),
            ("Uh hey Friday play some jazz", "play some jazz"),
            ("Hey, hey Friday, volume down.", "volume down."),
            ("Friday!pause the music", "pause the music"),
            // how Parakeet writes him: the comma after a leading "Friday" is dropped
            ("Friday what time is it?", "what time is it?"),
            ("Friday What time is it?", "What time is it?"),
            ("Friday play some music", "play some music"),
            ("Friday can you pause the music", "can you pause the music"),
            ("Friday what's the weather", "what's the weather"),
            ("Friday what’s on today", "what’s on today"),
            ("Friday volume down", "volume down"),
            ("Friday lamp on", "lamp on"),
            ("Friday turn off the lights", "turn off the lights"),
        ] {
            assert_eq!(wake_command(t).as_deref(), Some(command), "{t:?}");
            assert_eq!(friday_wake(t).as_deref(), Some(command), "{t:?}");
        }
    }
    #[test]
    fn friday_on_its_own_is_a_bare_wake() {
        for t in [
            "Friday.",
            "Friday",
            "Hey Friday",
            "friday?",
            "Friday!",
            "Okay, Friday.",
            "Um, Friday",
            "  Friday  ",
        ] {
            assert_eq!(wake_command(t), Some(String::new()), "{t:?}");
            assert_eq!(friday_wake(t), Some(String::new()), "{t:?}");
        }
    }
    #[test]
    fn friday_anywhere_else_does_not_wake() {
        for t in [
            "Friday is the deadline for the report.",
            "See you Friday.",
            "So Friday night we went out.",
            "And Friday we'll go.",
            "Fridays are busy.",
            "The meeting moved to Friday, I think.",
            "TGIF, Friday at last",
            "Is Friday, Saturday or Sunday the day off?",
            "Friday's meeting was cancelled.",
            "Friday’s meeting was cancelled.",
            "Um Friday is fine.",
            "Um, so Friday we leave.",
            "Hey, what about Friday?",
            "Thank you Friday.",
            "Friday night, Friday night",
            "See you Friday, the report is due then.",
            "Okay see you Friday.",
            "Fry day.",
            "Friday will be busy.",
            "Friday next week we fly.",
            "Friday call is at three.",
            "Friday can't come soon enough.",
            "Friday can be a holiday.",
            "Friday works for me.",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
            assert_eq!(friday_wake(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn friday_is_never_matched_by_spelling() {
        // "Iris" has a loose bare wake; "Friday" is an everyday word and has none
        for t in [
            "Fryday.",
            "Fri day",
            "Freyday",
            "Hey Fryday",
            "Frida.",
            "Friday-ish",
            "Hey Fridays",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn iris_wakes_as_before_next_to_friday() {
        for t in [
            "See you Friday, Iris.",
            "Is Friday okay, Iris?",
            "Iris, what is on for Friday?",
        ] {
            assert!(wake_command(t).is_some(), "{t:?} should wake");
        }
        assert_eq!(
            wake_command("Iris, what is on for Friday?").as_deref(),
            Some("what is on for Friday?")
        );
        // her name last sends the words before it, with the Friday wording untouched
        assert_eq!(
            wake_command("See you Friday, Iris.").as_deref(),
            Some("See you Friday")
        );
    }
    #[test]
    fn names_that_sound_like_iris_do_not_wake() {
        // the loose wake allows one edit from "iris": "travis" is three, "davis" and
        // "marvin" are further, so ordinary names on TV stay asleep
        for t in [
            "Travis",
            "Travis.",
            "Hey Travis",
            "Davis",
            "Marvin?",
            "Harvest",
            "Travis Scott is on tour",
            "Marvin said it was fine",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
    }
    #[test]
    fn sentences_do_not_wake() {
        for t in [
            "It is raining outside today.",
            "Is it done?",
            "What time is it?",
            "That's fine.",
            "This is fun.",
            "I was talking about lunch.",
            "Okay, so",
            "Yes.",
            "No.",
            "Play some music.",
            "Why the hell then you're not able to listen to me?",
        ] {
            assert_eq!(wake_command(t), None, "{t:?} must not wake");
        }
    }
}

#[cfg(test)]
mod barge_tests {
    use super::{barge_words, match_wake, name_position, NamePos};

    #[test]
    fn her_name_or_a_stop_word_interrupts() {
        for t in [
            "iris stop",
            "Iris",
            "wait wait",
            "Friday, stop",
            "Friday, tell me more about it",
            "Hey Friday",
            "friday",
            "Okay Friday what time is it",
            "stop",
            "hold on, cancel that",
            "that is enough",
            "pause",
            "quiet please",
            "Iris's turn",
        ] {
            assert!(barge_words(t), "{t:?} should interrupt");
        }
    }

    #[test]
    fn her_name_interrupts_wherever_it_stands() {
        for t in [
            "did you ask iris about it",
            "tell iris to stop",
            "i was talking to iris's friend",
            "she said iris and then left",
        ] {
            assert!(barge_words(t), "{t:?} should interrupt");
            assert_eq!(name_position(t), Some(NamePos::Mid), "{t:?}");
            assert_eq!(match_wake(t), None, "{t:?}");
        }
    }

    #[test]
    fn other_speech_does_not() {
        for t in [
            "and then she said the box was",
            "uh yeah",
            "okay so",
            "",
            "the quietest room in the stopwatch",
            "waiting for the bus",
            "here it is", // a WAKE sound-alike, but everyday TV speech
            "the irish pub on the corner",
            "see you friday",
            "Friday is the deadline for the report",
            "so friday night we went out",
            "the meeting moved to friday, i think",
            "fridays are busy",
        ] {
            assert!(!barge_words(t), "{t:?} must not interrupt");
        }
    }
}

#[cfg(test)]
mod strength_tests {
    use super::{match_wake, wake_command, wake_strength, NamePos, WakeStrength};

    /// Every transcript the wake tests above expect to wake, with the strength it should have.
    const NAME: &[&str] = &[
        "Iris.",
        "Iris?",
        "Hey Iris.",
        "Hi Iris",
        "Hey, Iris?",
        "Okay, Iris.",
        "Iris, play some music.",
        "Okay Iris, set a timer for 10 minutes.",
        "Well, Iris is kind of difficult for you to catch on.",
        "Can you hear me, Iris?",
        "Iris's turn",
        "See you Friday, Iris.",
        "Iris, what is on for Friday?",
        "Here it is, Iris.",
        "Friday, pause the music.",
        "Hey Friday pause the music",
        "Okay Friday what time is it?",
        "Friday what time is it?",
        "Friday.",
        "Hey Friday",
    ];

    const WEAK: &[&str] = &[
        "It is.",
        "It is, what time is it?",
        "Yeah it is.",
        "Yeah, it is.",
        "Yeah it is",
        "Yeah it is, play some music.",
        "Aires",
        "Alice.",
        "Alice, play some songs for a moment, will you?",
        "Hey Alice, stop the music.",
        "Ires.",
        "Eris.",
        "Iras",
        "Here it is.",
        "Hey it is.",
        "Uh it is.",
        "Irish.",
        "Hey Irish, what time is it?",
        "I ris",
        "Eyeris",
        "Irus.",
        "Airis?",
        "Hey Irus.",
        "Iriss",
        "Ayris",
    ];

    #[test]
    fn her_name_and_the_friday_start_are_name_wakes() {
        for t in NAME {
            let m = match_wake(t).unwrap_or_else(|| panic!("{t:?} should wake"));
            assert_eq!(m.strength, WakeStrength::Name, "{t:?}");
            assert_eq!(wake_strength(t), WakeStrength::Name, "{t:?}");
        }
    }

    #[test]
    fn the_sound_alikes_the_loose_match_and_it_is_are_weak_wakes() {
        for t in WEAK {
            let m = match_wake(t).unwrap_or_else(|| panic!("{t:?} should wake"));
            assert_eq!(m.strength, WakeStrength::Weak, "{t:?}");
            assert_eq!(wake_strength(t), WakeStrength::Weak, "{t:?}");
        }
    }

    #[test]
    fn the_command_is_what_wake_command_returns() {
        for t in NAME.iter().chain(WEAK) {
            assert_eq!(match_wake(t).map(|m| m.command), wake_command(t), "{t:?}");
        }
    }

    #[test]
    fn what_does_not_wake_has_no_match() {
        for t in [
            "What time is it?",
            "Yeah it is the same.",
            "I mean, yeah, it is saying that.",
            "Yeah it is what it is.",
            "It is raining outside today.",
            "See you Friday.",
            "Friday is the deadline for the report.",
            "Travis",
            "Play some music.",
            "",
        ] {
            assert_eq!(match_wake(t), None, "{t:?}");
            assert_eq!(wake_command(t), None, "{t:?}");
        }
    }

    #[test]
    fn a_name_last_outranks_a_sound_alike_at_the_start_and_a_name_mid_sentence_is_no_wake() {
        // "Alice" would be weak on its own; the word "Iris" last makes the utterance a name wake
        assert_eq!(
            wake_strength("Alice, stop the song, Iris."),
            WakeStrength::Name
        );
        assert_eq!(
            wake_strength("Alice, tell her to stop the song."),
            WakeStrength::Weak
        );
        // in the middle of the sentence the name is only a mention: no wake at all
        let t = "Alice, tell Iris to stop the song.";
        assert_eq!(match_wake(t), None);
        assert_eq!(wake_strength(t), WakeStrength::Weak);
    }

    #[test]
    fn the_name_position_is_set_for_a_wake_by_name_only() {
        for (t, at) in [
            ("Iris.", Some(NamePos::Alone)),
            ("Iris, play some music.", Some(NamePos::First)),
            ("Play some music, Iris.", Some(NamePos::Last)),
            ("Friday, pause the music.", None),
            ("Alice, play some music.", None),
            ("Eris.", None),
            ("It is.", None),
        ] {
            let m = match_wake(t).unwrap_or_else(|| panic!("{t:?} should wake"));
            assert_eq!(m.name_at, at, "{t:?}");
        }
    }

    #[test]
    fn the_words_are_labelled_for_the_event_lines() {
        assert_eq!(WakeStrength::Name.as_str(), "name");
        assert_eq!(WakeStrength::Weak.as_str(), "weak");
    }
}

#[cfg(test)]
mod loose_tests {
    use super::loose_bare_wake;

    #[test]
    fn loose_wake_only_for_short_utterances() {
        assert!(loose_bare_wake(&["iriss"]));
        assert!(!loose_bare_wake(&["iris", "is", "a", "name"]));
        assert!(!loose_bare_wake(&[]));
    }

    #[test]
    fn loose_wake_is_one_edit_from_iris() {
        for w in [
            &["iri"][..],
            &["eris"],
            &["irs"],
            &["hey", "iri"],
            &["hi", "iri"],
            &["i", "ris"],
        ] {
            assert!(loose_bare_wake(w), "{w:?} is one edit away");
        }
        for w in [
            &["this"][..],
            &["his"],
            &["paris"],
            &["chris"],
            &["virus"],
            &["fries"],
            &["is", "it"],
            &["hey", "sis"],
            &["iron"],
            &["tries"],
            &["i", "was"],
        ] {
            assert!(!loose_bare_wake(w), "{w:?} is two edits away");
        }
    }

    #[test]
    fn loose_wake_is_for_iris_only() {
        assert!(loose_bare_wake(&["iris"]));
        assert!(loose_bare_wake(&["hey", "irus"]));
        assert!(!loose_bare_wake(&["friday"]));
        assert!(!loose_bare_wake(&["hey", "friday"]));
        assert!(!loose_bare_wake(&["fryday"]));
        assert!(!loose_bare_wake(&["travis"]));
        assert!(!loose_bare_wake(&["davis"]));
        assert!(!loose_bare_wake(&["marvin"]));
    }
}

#[cfg(test)]
mod table_tests {
    use super::NamePos::{Alone, First, Last};
    use super::WakeRule::{Friday, LooseBare, NameAnywhere, Phrase, SlowItIs};
    use super::{
        match_wake, name_position, wake_command, wake_strength, NamePos, WakeRule, WakeStrength,
    };

    const NAME: WakeStrength = WakeStrength::Name;
    const WEAK: WakeStrength = WakeStrength::Weak;

    /// What a transcript is expected to match: the command, the strength, the rule and where her
    /// name stood, or `None` when it does not wake.
    type Want = Option<(&'static str, WakeStrength, WakeRule, Option<NamePos>)>;

    /// A wake with no name position: a sound-alike, the slow "it is" or "Friday".
    const fn wakes(command: &'static str, strength: WakeStrength, rule: WakeRule) -> Want {
        Some((command, strength, rule, None))
    }

    /// A wake by her name, standing at `at`.
    const fn by_name(command: &'static str, rule: WakeRule, at: NamePos) -> Want {
        Some((command, NAME, rule, Some(at)))
    }

    /// One row per transcript: how [`match_wake`] treats it. The table is the one place that
    /// states which transcripts wake her, by which rule and with which command; rows with a name
    /// that does not wake (`None`) say what the owner does not want to wake her.
    const TABLE: &[(&str, Want)] = &[
        // name phrase with a command
        (
            "Iris, play some music.",
            by_name("play some music.", Phrase, First),
        ),
        (
            "Hey Iris, what time is it?",
            by_name("what time is it?", Phrase, First),
        ),
        (
            "hi iris set a timer for ten minutes",
            by_name("set a timer for ten minutes", Phrase, First),
        ),
        (
            "IRIS, STOP THE MUSIC",
            by_name("STOP THE MUSIC", Phrase, First),
        ),
        (
            "iris   play   some   music",
            by_name("play some music", Phrase, First),
        ),
        (
            "Okay Iris, set a timer for 10 minutes.",
            by_name("set a timer for 10 minutes.", Phrase, First),
        ),
        (
            "Okay, Iris, what's the weather?",
            by_name("what's the weather?", Phrase, First),
        ),
        ("So, hey Iris, lamp on", by_name("lamp on", Phrase, First)),
        ("Um, Iris, next song", by_name("next song", Phrase, First)),
        (
            "Hmm Iris what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "And Iris, how are you",
            by_name("how are you", Phrase, First),
        ),
        ("Ok iris volume down", by_name("volume down", Phrase, First)),
        ("iRiS, PLAY", by_name("PLAY", Phrase, First)),
        (
            "Iris,\tplay\nsome music",
            by_name("play some music", Phrase, First),
        ),
        (
            "Iris,\u{a0}play some music",
            by_name("play some music", Phrase, First),
        ),
        (
            "Iris, \u{212A}elvin",
            by_name("\u{212a}elvin", Phrase, First),
        ),
        (
            "Iris, caf\u{e9} au lait",
            by_name("caf\u{e9} au lait", Phrase, First),
        ),
        ("Iris \u{1f3b5} play", by_name("play", Phrase, First)),
        ("Iris - play AC", by_name("play AC", Phrase, First)),
        ("Iris ... play", by_name("play", Phrase, First)),
        (
            "Iris, \"play\" the song",
            by_name("\"play\" the song", Phrase, First),
        ),
        (
            "Iris, (play) the song",
            by_name("(play) the song", Phrase, First),
        ),
        ("Iris, -play", by_name("-play", Phrase, First)),
        ("Iris, play AC/DC", by_name("play AC/DC", Phrase, First)),
        (
            "Okay so um Iris, what's up",
            by_name("what's up", Phrase, First),
        ),
        ("Okay. Iris, lamp off", by_name("lamp off", Phrase, First)),
        // the command starts at the first word after the wake phrase
        (
            "Hey Iris,what time is it",
            by_name("what time is it", Phrase, First),
        ),
        ("Iris, play AC - DC", by_name("play AC - DC", Phrase, First)),
        (
            "Iris, set a timer - 5 minutes",
            by_name("set a timer - 5 minutes", Phrase, First),
        ),
        (
            "Okay Iris, set a 5-minute timer",
            by_name("set a 5-minute timer", Phrase, First),
        ),
        (
            "Hey-Iris what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "OK-Iris what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "Iris, play \u{1f3b5} music",
            by_name("play \u{1f3b5} music", Phrase, First),
        ),
        (
            "Iris,what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "Iris;what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "Iris,(what) time is it",
            by_name("(what) time is it", Phrase, First),
        ),
        ("Iris-ish", by_name("ish", Phrase, First)),
        ("Okay-so Iris, lamp on", by_name("lamp on", Phrase, First)),
        (
            "- Iris, what time is it",
            by_name("what time is it", Phrase, First),
        ),
        (
            "Alice,play some music",
            wakes("play some music", WEAK, Phrase),
        ),
        // bare name wakes
        ("Iris.", by_name("", LooseBare, Alone)),
        ("Iris?", by_name("", LooseBare, Alone)),
        ("IRIS!", by_name("", LooseBare, Alone)),
        ("iris", by_name("", LooseBare, Alone)),
        ("Hey Iris", by_name("", LooseBare, Alone)),
        ("Hey, Iris?", by_name("", LooseBare, Alone)),
        ("Hi Iris", by_name("", LooseBare, Alone)),
        ("Okay, Iris.", by_name("", LooseBare, Alone)),
        ("Iris,", by_name("", LooseBare, Alone)),
        ("  Iris  ", by_name("", LooseBare, Alone)),
        ("Iris's", by_name("", LooseBare, Alone)),
        // sound-alike phrases
        (
            "Alice, play some songs for a moment, will you?",
            wakes("play some songs for a moment, will you?", WEAK, Phrase),
        ),
        (
            "Hey Alice, stop the music.",
            wakes("stop the music.", WEAK, Phrase),
        ),
        ("Alice.", wakes("", WEAK, Phrase)),
        ("Here it is.", wakes("", WEAK, Phrase)),
        (
            "Here it is, Iris.",
            by_name("Here it is", NameAnywhere, Last),
        ),
        (
            "Here it is, the report you wanted",
            wakes("the report you wanted", WEAK, Phrase),
        ),
        ("Hey it is time to go", wakes("time to go", WEAK, Phrase)),
        ("Hey it is.", wakes("", WEAK, LooseBare)),
        ("Uh it is.", wakes("", WEAK, Phrase)),
        (
            "Uh it is, what time is it?",
            wakes("what time is it?", WEAK, Phrase),
        ),
        ("Irish.", wakes("", WEAK, LooseBare)),
        (
            "Hey Irish, what time is it?",
            wakes("what time is it?", WEAK, Phrase),
        ),
        ("Aires, play music", wakes("play music", WEAK, Phrase)),
        ("Aires", wakes("", WEAK, Phrase)),
        ("Ayres, lamp on", wakes("lamp on", WEAK, Phrase)),
        ("Ires.", wakes("", WEAK, LooseBare)),
        ("Eris, next song", wakes("next song", WEAK, Phrase)),
        ("Iras", wakes("", WEAK, LooseBare)),
        ("Ayris", wakes("", WEAK, Phrase)),
        ("Eyeris", wakes("", WEAK, Phrase)),
        (
            "A iris, what time is it",
            by_name("what time is it", Phrase, First),
        ),
        ("A iris.", by_name("", LooseBare, Alone)),
        ("I iris.", by_name("", LooseBare, Alone)),
        // a misspelled greeting in front of her name, then a command: "Hi Iris, play music"
        (
            "I iris, play music.",
            by_name("play music.", NameAnywhere, First),
        ),
        (
            "Hay Iris, what time is it?",
            by_name("what time is it?", NameAnywhere, First),
        ),
        ("A hey Iris, stop.", by_name("stop.", NameAnywhere, First)),
        ("The iris, play music.", None),
        ("Is Iris playing music?", None),
        ("I ris.", wakes("", WEAK, LooseBare)),
        ("Irus.", wakes("", WEAK, LooseBare)),
        ("Airis?", wakes("", WEAK, LooseBare)),
        ("Hey Irus.", wakes("", WEAK, LooseBare)),
        ("Iriss", wakes("", WEAK, LooseBare)),
        // slow wake
        ("It is.", wakes("", WEAK, SlowItIs)),
        (
            "It is, what time is it?",
            wakes("what time is it?", WEAK, SlowItIs),
        ),
        ("Yeah it is.", wakes("", WEAK, SlowItIs)),
        ("Yeah, it is.", wakes("", WEAK, SlowItIs)),
        (
            "Yeah it is, play some music.",
            wakes("play some music.", WEAK, SlowItIs),
        ),
        (
            "Yeah, it is, what time is it?",
            wakes("what time is it?", WEAK, SlowItIs),
        ),
        ("IT IS, PLAY", wakes("PLAY", WEAK, SlowItIs)),
        ("It is,play", wakes("play", WEAK, SlowItIs)),
        (
            "  It is, play some music  ",
            wakes("play some music", WEAK, SlowItIs),
        ),
        ("It is raining outside today.", None),
        ("Yeah it is the same.", None),
        ("It is fine", None),
        ("It is  ,  what", None),
        ("Yeah it is what it is.", None),
        ("I mean, yeah, it is saying that.", None),
        ("...It is, play", None),
        ("Yeah,it is, play", None),
        (
            "It is, \u{212A}elvin",
            wakes("\u{212A}elvin", WEAK, SlowItIs),
        ),
        (
            "It is, \u{130}stanbul",
            wakes("\u{130}stanbul", WEAK, SlowItIs),
        ),
        (
            "Yeah, it is, \u{212A}elvin",
            wakes("\u{212A}elvin", WEAK, SlowItIs),
        ),
        (
            "Yeah it is, \u{130}stanbul rocks",
            wakes("\u{130}stanbul rocks", WEAK, SlowItIs),
        ),
        // name first after a lead word that is not a phrase filler: the command follows it
        (
            "Well, Iris is kind of difficult for you to catch on.",
            by_name(
                "is kind of difficult for you to catch on.",
                NameAnywhere,
                First,
            ),
        ),
        (
            "Uh, Iris, play some music.",
            by_name("play some music.", NameAnywhere, First),
        ),
        (
            "Well, Iris, what time is it?",
            by_name("what time is it?", NameAnywhere, First),
        ),
        ("Yeah Iris play", by_name("play", NameAnywhere, First)),
        (
            "Oh, please, Iris, lamp on",
            by_name("lamp on", NameAnywhere, First),
        ),
        (
            "Iris's skip the song",
            by_name("skip the song", NameAnywhere, First),
        ),
        (
            "Iris, tell Iris to stop",
            by_name("tell Iris to stop", Phrase, First),
        ),
        ("Iris, play Iris", by_name("play Iris", Phrase, First)),
        ("Iris, Iris", by_name("Iris", Phrase, First)),
        // name alone: nothing but the name is left once the lead words are dropped
        ("Oh, well Iris.", by_name("", NameAnywhere, Alone)),
        ("Please, Iris?", by_name("", NameAnywhere, Alone)),
        ("Yeah, okay, Iris!", by_name("", NameAnywhere, Alone)),
        ("Uh, Iris,", by_name("", NameAnywhere, Alone)),
        ("Hey, hey Iris's...", by_name("", NameAnywhere, Alone)),
        // name last: the command is the text before it
        (
            "Can you hear me, Iris?",
            by_name("Can you hear me", NameAnywhere, Last),
        ),
        (
            "Play some music, Iris.",
            by_name("Play some music", NameAnywhere, Last),
        ),
        (
            "play the next song iris",
            by_name("play the next song", NameAnywhere, Last),
        ),
        (
            "See you Friday, Iris.",
            by_name("See you Friday", NameAnywhere, Last),
        ),
        ("Thanks IRIS", by_name("Thanks", NameAnywhere, Last)),
        (
            "Skip the song, um, Iris",
            by_name("Skip the song, um", NameAnywhere, Last),
        ),
        (
            "What time is it - Iris?",
            by_name("What time is it", NameAnywhere, Last),
        ),
        (
            "Tell me a joke, Iris's",
            by_name("Tell me a joke", NameAnywhere, Last),
        ),
        (
            "  Can   you  hear\tme ,  Iris  ",
            by_name("Can you hear me", NameAnywhere, Last),
        ),
        (
            "Okay, can you hear me, Iris?",
            by_name("Okay, can you hear me", NameAnywhere, Last),
        ),
        (
            "Play Iris by the Goo Goo Dolls, Iris",
            by_name("Play Iris by the Goo Goo Dolls", NameAnywhere, Last),
        ),
        (
            "Tell me a joke Iris, Iris",
            by_name("Tell me a joke Iris", NameAnywhere, Last),
        ),
        // name mid-sentence: only a mention, no wake
        ("Okay, but Iris, what time is it?", None),
        ("Did you ask Iris about it?", None),
        ("Tell Iris to play something", None),
        ("I asked Iris's opinion", None),
        ("Alice, ask Iris to play some music.", None),
        ("Hey, did Iris say anything?", None),
        ("What do you think of Iris, really?", None),
        ("Can you hear me, Iris, please?", None),
        ("Play Iris by the Goo Goo Dolls", None),
        ("Tell Iris and Iris to stop", None),
        ("Um, tell Iris, um, to stop", None),
        ("Hmm, I think Iris, I mean, Iris would know", None),
        ("friday, tell Iris to stop", None),
        // friday
        (
            "Friday, pause the music.",
            wakes("pause the music.", NAME, Friday),
        ),
        (
            "Hey Friday pause the music",
            wakes("pause the music", NAME, Friday),
        ),
        (
            "Okay Friday what time is it?",
            wakes("what time is it?", NAME, Friday),
        ),
        ("OK, Friday, next song.", wakes("next song.", NAME, Friday)),
        (
            "Um, Friday, what's the weather?",
            wakes("what's the weather?", NAME, Friday),
        ),
        (
            "friday, STOP the song",
            wakes("STOP the song", NAME, Friday),
        ),
        (
            "Hi Friday: set a timer.",
            wakes("set a timer.", NAME, Friday),
        ),
        (
            "Uh hey Friday play some jazz",
            wakes("play some jazz", NAME, Friday),
        ),
        (
            "Hey, hey Friday, volume down.",
            wakes("volume down.", NAME, Friday),
        ),
        (
            "Friday!pause the music",
            wakes("pause the music", NAME, Friday),
        ),
        (
            "Friday what time is it?",
            wakes("what time is it?", NAME, Friday),
        ),
        (
            "Friday What time is it?",
            wakes("What time is it?", NAME, Friday),
        ),
        (
            "Friday can you pause the music",
            wakes("can you pause the music", NAME, Friday),
        ),
        (
            "Friday what\u{2019}s on today",
            wakes("what\u{2019}s on today", NAME, Friday),
        ),
        ("Friday lamp on", wakes("lamp on", NAME, Friday)),
        ("Friday.", wakes("", NAME, Friday)),
        ("Friday", wakes("", NAME, Friday)),
        ("Hey Friday", wakes("", NAME, Friday)),
        ("friday?", wakes("", NAME, Friday)),
        ("  Friday  ", wakes("", NAME, Friday)),
        ("See you Friday.", None),
        ("Friday is the deadline for the report.", None),
        ("So Friday night we went out.", None),
        ("Fridays are busy.", None),
        ("Friday\u{2019}s meeting was cancelled.", None),
        ("Friday next week we fly.", None),
        ("Friday works for me.", None),
        ("Hey Fryday", None),
        ("Fryday.", None),
        ("Hey Fridays", None),
        // no wake
        ("", None),
        ("   ", None),
        ("\n\t", None),
        ("...", None),
        ("?!", None),
        ("'", None),
        ("What time is it?", None),
        ("Play some music.", None),
        ("Is it done?", None),
        ("That's fine.", None),
        ("This is fun.", None),
        ("Okay, so", None),
        ("Yes.", None),
        ("Travis", None),
        ("Hey Travis", None),
        ("Davis", None),
        ("Marvin?", None),
        ("Harvest", None),
        ("Travis Scott is on tour", None),
        ("Irises are blooming", None),
        ("the irish pub on the corner", None),
        ("I\u{307}ris, play", None),
        ("\u{130}ris, play", None),
        ("\u{ed}ris, play", None),
        ("\u{ff29}\u{ff52}\u{ff49}\u{ff53}", None),
        // sound-alikes two edits from "iris" are not a wake
        ("This.", None),
        ("His.", None),
        ("Paris.", None),
        ("Chris.", None),
        ("Virus.", None),
        ("Fries.", None),
        ("Is it?", None),
        ("Hey, sis.", None),
        ("Iron.", None),
        ("Tries.", None),
        ("Hiss.", None),
        ("Us.", None),
        ("Ice.", None),
        ("Rice?", None),
        ("Risk.", None),
        ("Hey, is it?", None),
        ("I was.", None),
        ("Um this", None),
        ("Irk.", None),
        ("Irises.", None),
        ("Arisa.", None),
        ("Hey Arisa", None),
        ("Ir.", None),
        // near-spellings one edit from "iris" still wake, weakly and silently
        ("Iri.", wakes("", WEAK, LooseBare)),
        ("Eris.", wakes("", WEAK, LooseBare)),
        ("Irs.", wakes("", WEAK, LooseBare)),
        ("Hey Iri", wakes("", WEAK, LooseBare)),
        ("Hey Irs", wakes("", WEAK, LooseBare)),
        ("Aris.", wakes("", WEAK, LooseBare)),
        ("Hey Aris", wakes("", WEAK, LooseBare)),
        ("Hi Iri.", wakes("", WEAK, LooseBare)),
        // known false wakes that remain: one edit from "iris" ("itis", "kris")
        ("So it is.", wakes("", WEAK, LooseBare)),
        ("Kris.", wakes("", WEAK, LooseBare)),
    ];

    /// A table row's wake as `match_wake` gives it: command, strength, rule and name position.
    type Got = Option<(String, WakeStrength, WakeRule, Option<NamePos>)>;

    /// What `match_wake` gives for `text`, in the shape of a table row.
    fn got(text: &str) -> Got {
        match_wake(text).map(|m| (m.command, m.strength, m.rule, m.name_at))
    }

    /// A table row's expectation, with the command owned.
    fn owned(want: Want) -> Got {
        want.map(|(command, strength, rule, at)| (command.to_string(), strength, rule, at))
    }

    #[test]
    fn every_transcript_matches_as_the_table_says() {
        let wrong: Vec<String> = TABLE
            .iter()
            .filter(|(text, want)| got(text) != owned(*want))
            .map(|(text, want)| format!("{text:?}: want {want:?}, got {:?}", got(text)))
            .collect();
        assert!(wrong.is_empty(), "\n{}", wrong.join("\n"));
    }

    #[test]
    fn the_table_covers_every_rule_both_strengths_and_the_no_wake_case() {
        for rule in [SlowItIs, LooseBare, Phrase, NameAnywhere, Friday] {
            let seen = TABLE
                .iter()
                .any(|(_, w)| w.is_some_and(|(_, _, r, _)| r == rule));
            assert!(seen, "no row for {rule:?}");
        }
        for strength in [NAME, WEAK] {
            let seen = TABLE
                .iter()
                .any(|(_, w)| w.is_some_and(|(_, s, _, _)| s == strength));
            assert!(seen, "no row for {strength:?}");
        }
        assert!(TABLE.iter().any(|(_, w)| w.is_none()));
    }

    #[test]
    fn the_table_has_a_row_for_every_name_position_and_a_name_mid_sentence() {
        for at in [Alone, First, Last] {
            let seen = TABLE
                .iter()
                .any(|(_, w)| w.is_some_and(|(_, _, _, a)| a == Some(at)));
            assert!(seen, "no row for a name {at:?}");
        }
        let mid = TABLE
            .iter()
            .any(|(t, w)| w.is_none() && name_position(t) == Some(NamePos::Mid));
        assert!(mid, "no row for a name mid-sentence");
    }

    #[test]
    fn only_a_wake_by_name_has_a_name_position() {
        for (text, want) in TABLE {
            let Some((_, strength, rule, at)) = want else {
                continue;
            };
            let by_name = *strength == NAME && *rule != Friday;
            assert_eq!(at.is_some(), by_name, "{text:?}");
        }
    }

    #[test]
    fn no_transcript_is_listed_twice() {
        let mut seen = std::collections::HashSet::new();
        for (text, _) in TABLE {
            assert!(seen.insert(*text), "{text:?} is listed twice");
        }
    }

    #[test]
    fn the_wrappers_agree_with_the_entry_point_on_every_row() {
        for (text, want) in TABLE {
            assert_eq!(wake_command(text).as_deref(), want.map(|w| w.0), "{text:?}");
            let strength = want.map_or(WEAK, |w| w.1);
            assert_eq!(wake_strength(text), strength, "{text:?}");
        }
    }

    #[test]
    fn the_rules_are_labelled_for_the_event_lines() {
        for (rule, word) in [
            (SlowItIs, "slow_it_is"),
            (LooseBare, "loose_bare"),
            (Phrase, "phrase"),
            (NameAnywhere, "name_anywhere"),
            (Friday, "friday"),
        ] {
            assert_eq!(rule.as_str(), word);
        }
    }
}

#[cfg(test)]
mod robustness_tests {
    use super::{barge_words, friday_wake, match_wake, wake_strength};

    /// Characters whose lower-case form differs in length from their own or is not one character
    /// (the Kelvin sign, a dotted capital I, a capital Sigma, a digraph capital), the characters
    /// the rules look at, and invisible or non-ASCII separators.
    const TRICKY: &[char] = &[
        '\u{212A}', '\u{130}', '\u{3a3}', '\u{1c5}', '\u{df}', 'i', 't', 's', 'y', 'e', ' ', ',',
        '.', '-', '\'', '\u{2019}', '\u{a0}', '\u{200b}',
    ];

    /// Every string of up to `len` characters over [`TRICKY`], the empty one included.
    fn strings(len: usize) -> Vec<String> {
        let mut all = vec![String::new()];
        let mut layer = vec![String::new()];
        for _ in 0..len {
            layer = layer
                .iter()
                .flat_map(|s| TRICKY.iter().map(move |c| format!("{s}{c}")))
                .collect();
            all.extend(layer.iter().cloned());
        }
        all
    }

    #[test]
    fn no_short_transcript_makes_a_matcher_panic() {
        for t in strings(4) {
            let _ = (
                match_wake(&t),
                wake_strength(&t),
                barge_words(&t),
                friday_wake(&t),
            );
        }
    }

    /// `head` is a slow wake that ends in its comma: the command of `head` followed by `tail` is
    /// the trimmed `tail`, or nothing when `tail` holds no letter or digit (a bare wake).
    fn slow_command_follows_the_comma(head: &str, tail: &str) {
        let text = format!("{head}{tail}");
        let words = tail.to_lowercase().chars().any(char::is_alphanumeric);
        let want = if words { tail.trim() } else { "" };
        let m = match_wake(&text).unwrap_or_else(|| panic!("{text:?} should wake"));
        assert_eq!(m.command, want, "{text:?}");
    }

    #[test]
    fn the_slow_wake_command_is_the_text_after_its_comma_whatever_follows() {
        let tails = strings(3);
        for head in [
            "It is,",
            "it is,",
            "IT IS,",
            "Yeah it is,",
            "Yeah, it is,",
            " Yeah, it is,",
        ] {
            tails
                .iter()
                .for_each(|tail| slow_command_follows_the_comma(head, tail));
        }
    }
}

/// Properties of the wake decision: each states, over generated transcripts, the rule that a
/// fixed defect broke.
#[cfg(test)]
mod property_tests {
    use super::{
        barge_words, friday_wake, match_wake, name_position, wake_command, wake_strength, words,
        NamePos, WakeRule, WakeStrength, FILLER, LEAD_WORDS, NAMES, SLOW_WAKES, WAKE,
    };
    use proptest::prelude::*;

    /// Words of a request that are no part of the wake vocabulary: none of the wake phrases,
    /// her names, the leading words or "Friday", and none within an edit of "iris".
    const PLAIN: &[&str] = &[
        "play", "set", "what", "time", "timer", "minutes", "music", "turn", "the", "lamp", "off",
        "volume", "up", "down", "stop", "next",
    ];

    /// Whitespace between the words of a request.
    const GAPS: &[&str] = &[" ", "  ", "\t", " \n "];

    fn plain_word() -> impl Strategy<Value = &'static str> {
        prop::sample::select(PLAIN)
    }

    /// `1..=max` plain words, joined by the given gaps, and the same words joined by one space.
    fn plain_run(max: usize) -> impl Strategy<Value = (String, String)> {
        prop::collection::vec((plain_word(), prop::sample::select(GAPS)), 1..=max).prop_map(
            |parts| {
                let mut spaced = String::new();
                let mut single = String::new();
                for (i, (word, gap)) in parts.iter().enumerate() {
                    if i > 0 {
                        spaced.push_str(gap);
                        single.push(' ');
                    }
                    spaced.push_str(word);
                    single.push_str(word);
                }
                (spaced, single)
            },
        )
    }

    /// What may stand between a wake word and the command after it, with or without spaces.
    fn lead_in() -> impl Strategy<Value = &'static str> {
        prop::sample::select(
            &[
                " ",
                ", ",
                ",",
                ".",
                "! ",
                "? ",
                " - ",
                "-",
                "... ",
                "; ",
                ": ",
                "  ,  ",
                "\u{2026} ",
            ][..],
        )
    }

    /// The wake phrases and her name that a request is put after.
    const WAKE_PHRASES: &[&str] = &[
        "iris",
        "hey iris",
        "hi iris",
        "okay iris",
        "hey irish",
        "alice",
        "hey alice",
        "here it is",
        "hey it is",
        "uh it is",
        "so hey iris",
    ];

    /// A wake phrase or her name, in any letter case, its words joined as speech or a hyphen
    /// would join them.
    fn wake_phrase() -> impl Strategy<Value = String> {
        (
            prop::sample::select(WAKE_PHRASES),
            prop::sample::select(&[" ", "-", "  "][..]),
            prop::sample::select(&[0u8, 1, 2][..]),
        )
            .prop_map(|(phrase, join, case)| {
                let joined = phrase.replace(' ', join);
                match case {
                    0 => joined,
                    1 => joined.to_uppercase(),
                    _ => joined[..1].to_uppercase() + &joined[1..],
                }
            })
    }

    /// A request whose first word may carry an opening quote or bracket, and the text the
    /// command is expected to be: the same with whitespace squeezed to single spaces.
    fn request() -> impl Strategy<Value = (String, String)> {
        let opener = prop::sample::select(&["", "", "\"", "(", "["][..]);
        let extra = prop::sample::select(&["", " - 5-minute", " AC - DC"][..]);
        (opener, plain_run(5), extra).prop_map(|(open, (spaced, single), extra)| {
            (
                format!("{open}{spaced}{extra}"),
                format!("{open}{single}{extra}"),
            )
        })
    }

    /// Any text: arbitrary characters, and the ones whose lower-case form differs in length
    /// from their own (the Kelvin sign, a dotted capital I, capital Sigma, a digraph) mixed
    /// with the characters the wake rules look at.
    fn any_transcript() -> impl Strategy<Value = String> {
        let tricky = prop::sample::select(
            &[
                '\u{212A}', '\u{130}', '\u{3a3}', '\u{1c5}', '\u{df}', 'i', 't', 's', 'y', 'e',
                ' ', ',', '.', '-', '\'', '\u{2019}', '\u{a0}', '\u{200b}',
            ][..],
        );
        let any_char = prop_oneof![3 => tricky, 1 => any::<char>()];
        prop::collection::vec(any_char, 0..14).prop_map(|cs| cs.into_iter().collect())
    }

    proptest! {
        #[test]
        fn the_command_after_a_wake_phrase_is_the_text_from_its_first_word_on(
            wake in wake_phrase(),
            sep in lead_in(),
            (said, want) in request(),
        ) {
            let text = format!("{wake}{sep}{said}");
            let m = match_wake(&text);
            prop_assert!(m.is_some(), "{text:?} should wake");
            prop_assert_eq!(&m.unwrap().command, &want, "{:?}", text);
            prop_assert_eq!(wake_command(&text), Some(want));
        }

        #[test]
        fn the_command_before_her_name_said_last_is_the_text_in_front_of_it(
            (said, want) in plain_run(5),
            sep in prop::sample::select(&[" ", ", ", " - ", "; ", ": "][..]),
            name in prop::sample::select(&["Iris", "iris", "IRIS", "Iris."][..]),
        ) {
            let text = format!("{said}{sep}{name}");
            let m = match_wake(&text);
            prop_assert!(m.is_some(), "{text:?} should wake");
            let m = m.unwrap();
            prop_assert_eq!(m.command, want);
            prop_assert_eq!(m.name_at, Some(NamePos::Last));
        }

        #[test]
        fn her_name_in_the_middle_of_a_sentence_never_wakes(
            (before, _) in plain_run(3),
            (after, _) in plain_run(3),
            name in prop::sample::select(NAMES),
            sep in lead_in(),
        ) {
            let text = format!("{before}{sep}{name}{sep}{after}");
            prop_assert_eq!(match_wake(&text), None, "{:?}", text);
            prop_assert_eq!(name_position(&text), Some(NamePos::Mid));
            prop_assert_eq!(wake_strength(&text), WakeStrength::Weak);
        }

        #[test]
        fn no_transcript_makes_a_matcher_panic_or_a_word_leave_its_text(text in any_transcript()) {
            let _ = (match_wake(&text), wake_strength(&text), barge_words(&text), friday_wake(&text));
            let mut from = 0;
            for w in words(&text) {
                prop_assert!(!w.text.is_empty());
                prop_assert!(w.span.start >= from && w.span.start < w.span.end, "{:?}", w);
                prop_assert!(text.get(w.span.clone()).is_some(), "{:?} is not on character boundaries of {:?}", w, text);
                from = w.span.end;
            }
        }

        #[test]
        fn a_slow_wake_with_a_comma_gives_the_text_after_the_comma_whatever_follows(
            head in prop::sample::select(&[
                "It is,", "it is,", "IT IS,", "Yeah it is,", "Yeah, it is,", " Yeah, it is,",
            ][..]),
            tail in any_transcript().prop_filter("no R, so no name in the tail", |t| !t.contains(['r', 'R'])),
        ) {
            let text = format!("{head}{tail}");
            let letters = tail.to_lowercase().chars().any(char::is_alphanumeric);
            let want = if letters { tail.trim() } else { "" };
            let m = match_wake(&text);
            prop_assert!(m.is_some(), "{text:?} should wake");
            prop_assert_eq!(m.unwrap().command, want, "{:?}", text);
        }

        #[test]
        fn a_slow_wake_is_only_a_wake_alone_or_before_a_comma(
            phrase in prop::sample::select(SLOW_WAKES),
            commas in any::<bool>(),
            upper in any::<bool>(),
            marks in "[?.! ]{0,2}",
            (said, _) in plain_run(4),
        ) {
            let phrase = if commas { phrase.replacen("yeah ", "yeah, ", 1) } else { phrase.to_string() };
            let phrase = if upper { phrase.to_uppercase() } else { phrase };
            let alone = format!("{phrase}{marks}");
            let m = match_wake(&alone);
            prop_assert!(m.is_some_and(|m| m.command.is_empty() && m.rule == WakeRule::SlowItIs), "{alone:?}");
            // two or more more words and no comma: a sentence that starts that way, not a wake
            let more = format!("{phrase} {said} again");
            prop_assert_eq!(match_wake(&more), None, "{:?}", more);
        }
    }

    /// Whether `a` is `b` or one inserted, dropped or changed letter away from it, written out
    /// directly and not by an edit-distance table.
    fn within_one_edit(a: &str, b: &str) -> bool {
        let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
        match a.len().abs_diff(b.len()) {
            0 => a.iter().zip(&b).filter(|(x, y)| x != y).count() <= 1,
            1 => {
                let (long, short) = if a.len() > b.len() {
                    (&a, &b)
                } else {
                    (&b, &a)
                };
                (0..long.len()).any(|i| {
                    long.iter()
                        .enumerate()
                        .filter(|(j, _)| *j != i)
                        .map(|(_, c)| c)
                        .eq(short.iter())
                })
            }
            _ => false,
        }
    }

    /// The loose rule written out again: one to three words whose letters, joined, are at least
    /// three and within one edit of "iris", "hey iris" or "hi iris".
    fn reference_loose_wake(words: &[String]) -> bool {
        let joined: String = words
            .concat()
            .chars()
            .filter(char::is_ascii_alphabetic)
            .collect();
        (1..=3).contains(&words.len())
            && joined.len() >= 3
            && ["iris", "heyiris", "hiiris"]
                .iter()
                .any(|t| within_one_edit(&joined, t))
    }

    /// Words the other rules wake on, so that a loose-spelling check is not about them.
    fn is_wake_vocabulary(word: &str) -> bool {
        WAKE.iter()
            .flat_map(|p| p.split(' '))
            .chain(SLOW_WAKES.iter().flat_map(|p| p.split(' ')))
            .chain(NAMES.iter().copied())
            .chain(LEAD_WORDS.iter().copied())
            .chain(FILLER.iter().copied())
            .any(|w| w == word)
            || word == "friday"
    }

    /// One to three words made by changing "iris", "hey iris" or "hi iris" by up to two letters
    /// and cutting it up, or by plain lower-case letters.
    fn spelled_words() -> impl Strategy<Value = Vec<String>> {
        let edits = prop::collection::vec((0u8..3, 0usize..10, prop::char::range('a', 'z')), 0..=2);
        let mutant = (
            prop::sample::select(&["iris", "heyiris", "hiiris"][..]),
            edits,
            prop::collection::vec(0usize..9, 2),
        )
            .prop_map(|(base, edits, cuts)| {
                let mut s: Vec<char> = base.chars().collect();
                for (kind, at, c) in edits {
                    let at = at % (s.len() + 1);
                    match kind {
                        0 => s.insert(at, c),
                        1 if at < s.len() => {
                            s.remove(at);
                        }
                        _ if at < s.len() => s[at] = c,
                        _ => {}
                    }
                }
                let mut cuts: Vec<usize> = cuts.into_iter().map(|c| c % (s.len() + 1)).collect();
                cuts.sort_unstable();
                let (a, b) = (cuts[0], cuts[1]);
                [&s[..a], &s[a..b], &s[b..]]
                    .iter()
                    .filter(|p| !p.is_empty())
                    .map(|p| p.iter().collect())
                    .collect()
            });
        prop_oneof![mutant, prop::collection::vec("[a-z]{1,7}", 1..=3)]
    }

    proptest! {
        #[test]
        fn a_short_utterance_wakes_by_its_spelling_only_within_one_edit_of_the_name(
            words in spelled_words(),
            mark in prop::sample::select(&["", ".", "?", "!"][..]),
        ) {
            prop_assume!(!words.is_empty() && !words.iter().any(|w| is_wake_vocabulary(w)));
            let text = format!("{}{mark}", words.join(" "));
            prop_assert_eq!(match_wake(&text).is_some(), reference_loose_wake(&words), "{:?}", text);
        }
    }
}

#[cfg(test)]
mod stop_hold_tests {
    use super::{
        barge_action, leading_barge, partial_barge, whole_barge, BargeAction, BargeCtx, BargeKind,
    };
    use super::{HOLD_PHRASES, STOP_PHRASES};
    use BargeKind::{Hold, Name, Stop};

    #[test]
    fn whole_stop_phrases_as_parakeet_writes_them() {
        for t in [
            "Stop.",
            "stop",
            "Stop it.",
            "Stop that!",
            "Stop talking.",
            "Never mind.",
            "Nevermind.",
            "Never mind!",
            "Forget it.",
            "Cancel.",
            "Cancel that.",
            "Enough.",
            "That's enough.",
            "That\u{2019}s enough.",
            "Thats enough",
            "Shut up.",
            "Be quiet.",
            "Quiet.",
            "Iris, stop.",
            "Stop, Iris.",
            "Okay, stop it.",
            "Hey Iris, never mind.",
            "Stop, please.",
            "Stop stop.",
            "Stop, stop!",
            "Friday, stop.",
            "Um, cancel that.",
            "  STOP  ",
        ] {
            assert_eq!(whole_barge(t), Some(Stop), "{t:?}");
        }
    }

    #[test]
    fn whole_hold_phrases_as_parakeet_writes_them() {
        for t in [
            "Wait.",
            "Wait, wait.",
            "Wait a sec.",
            "Wait a second.",
            "Wait a minute.",
            "Hold on.",
            "Hold on, hold on.",
            "Hold up.",
            "One sec.",
            "One second.",
            "Just a sec.",
            "Just a second!",
            "Hang on.",
            "Pause.",
            "Iris, hold on.",
            "Okay, wait.",
            "Hold on, Iris.",
        ] {
            assert_eq!(whole_barge(t), Some(Hold), "{t:?}");
        }
    }

    #[test]
    fn a_phrase_with_more_in_it_is_not_whole() {
        for t in [
            "Stop playing.",
            "Stop playing the music.",
            "Wait for me.",
            "Pause the music.",
            "Cancel the timer.",
            "Stop the music.",
            "Never mind the weather.",
            "Hold on to that.",
            "Hold on, let me think.",
            "Stop, play some jazz instead.",
            "Wait, make it Tuesday.",
            "Enough with the news.",
            "Quiet down.",
            "Be quiet for an hour.",
            "Stop stop stop.",
            "Stop wait.",
            "Don't stop.",
            "Non-stop.",
            "Iris.",
            "Iris",
            "Okay.",
            "",
            "   ",
            "Please.",
            "the stopwatch",
        ] {
            assert_eq!(whole_barge(t), None, "{t:?}");
        }
    }

    #[test]
    fn every_listed_phrase_is_whole_and_twice() {
        for p in STOP_PHRASES {
            assert_eq!(whole_barge(p), Some(Stop), "{p}");
            assert_eq!(whole_barge(&format!("{p}, {p}.")), Some(Stop), "{p} twice");
        }
        for p in HOLD_PHRASES {
            assert_eq!(whole_barge(p), Some(Hold), "{p}");
            assert_eq!(whole_barge(&format!("{p}, {p}.")), Some(Hold), "{p} twice");
        }
    }

    #[test]
    fn a_stop_that_leads_is_stop_and_a_hold_that_leads_is_name() {
        for t in [
            "Stop, play some jazz instead.",
            "Okay, stop. Play something else.",
            "Never mind, I will do it myself.",
            "Cancel that, set a timer for ten minutes.",
            "Iris, stop. What time is it?",
        ] {
            assert_eq!(leading_barge(t), Some(Stop), "{t:?}");
        }
        for t in [
            "Wait, make it Tuesday.",
            "Hold on, what was that?",
            "Hang on. Let me see.",
        ] {
            assert_eq!(leading_barge(t), Some(Name), "{t:?}");
        }
        for t in [
            "Stop playing the music.",
            "Wait for me.",
            "Pause the music.",
            "Stop it from happening again.",
            "I said stop, loudly.",
            "Stop.",
            "",
        ] {
            assert_eq!(leading_barge(t), None, "{t:?}");
        }
    }

    const NONE: BargeCtx = BargeCtx {
        talking: false,
        pending: false,
        session: false,
        busy: false,
        ignored: false,
    };

    #[test]
    fn nothing_changes_outside_the_windows() {
        for t in [
            "Stop.",
            "Wait.",
            "Never mind.",
            "Stop, play jazz.",
            "Iris, stop.",
        ] {
            assert_eq!(barge_action(t, NONE), BargeAction::None, "{t:?}");
        }
    }

    #[test]
    fn a_whole_phrase_is_consumed_while_she_talks_or_a_request_works() {
        for ctx in [
            BargeCtx {
                talking: true,
                ..NONE
            },
            BargeCtx {
                pending: true,
                ..NONE
            },
            BargeCtx {
                talking: true,
                pending: true,
                ..NONE
            },
        ] {
            assert_eq!(barge_action("Stop.", ctx), BargeAction::Consume(Stop));
            assert_eq!(barge_action("Hold on.", ctx), BargeAction::Consume(Hold));
        }
    }

    #[test]
    fn a_leading_phrase_is_written_but_routed_and_a_hold_only_while_she_talks() {
        let talking = BargeCtx {
            talking: true,
            ..NONE
        };
        let pending = BargeCtx {
            pending: true,
            ..NONE
        };
        assert_eq!(
            barge_action("Stop, play jazz.", talking),
            BargeAction::Lead(Stop)
        );
        assert_eq!(
            barge_action("Wait, make it Tuesday.", talking),
            BargeAction::Lead(Name)
        );
        assert_eq!(
            barge_action("Wait, make it Tuesday.", pending),
            BargeAction::None
        );
        assert_eq!(
            barge_action(
                "Stop playing.",
                BargeCtx {
                    talking: true,
                    pending: true,
                    ..NONE
                }
            ),
            BargeAction::None
        );
        // not an ignored utterance: it is a follow-up or a wake, so the stop is his
        assert_eq!(
            barge_action("Stop, play jazz.", pending),
            BargeAction::Lead(Stop)
        );
    }

    #[test]
    fn in_a_busy_room_a_silent_request_is_cancelled_only_by_a_phrase_with_her_name() {
        let busy = BargeCtx {
            pending: true,
            busy: true,
            ignored: true,
            ..NONE
        };
        for t in ["Stop.", "Quiet.", "Wait.", "Okay, stop it.", "Never mind."] {
            assert_eq!(barge_action(t, busy), BargeAction::None, "{t:?}");
        }
        assert_eq!(
            barge_action("Iris, stop.", busy),
            BargeAction::Consume(Stop)
        );
        assert_eq!(
            barge_action("Stop, Iris.", busy),
            BargeAction::Consume(Stop)
        );
        assert_eq!(
            barge_action("Friday, hold on.", busy),
            BargeAction::Consume(Hold)
        );
        // not busy: the bare phrase is fine
        let quiet = BargeCtx {
            busy: false,
            ..busy
        };
        assert_eq!(barge_action("Stop.", quiet), BargeAction::Consume(Stop));
        // while she talks the bare phrase stays, busy or not
        let talking = BargeCtx {
            talking: true,
            busy: true,
            ..NONE
        };
        assert_eq!(barge_action("Stop.", talking), BargeAction::Consume(Stop));
    }

    #[test]
    fn a_leading_stop_on_an_ignored_utterance_in_silence_needs_her_name() {
        let ig = BargeCtx {
            pending: true,
            ignored: true,
            ..NONE
        };
        assert_eq!(barge_action("Stop, play some jazz.", ig), BargeAction::None);
        assert_eq!(
            barge_action("Quiet, the kids are asleep.", ig),
            BargeAction::None
        );
        assert_eq!(
            barge_action("Iris, stop, play some jazz.", ig),
            BargeAction::Lead(Stop)
        );
        let talking = BargeCtx {
            talking: true,
            ignored: true,
            ..NONE
        };
        assert_eq!(
            barge_action("Stop, play some jazz.", talking),
            BargeAction::Lead(Stop)
        );
    }

    #[test]
    fn a_stop_drops_the_open_session_and_a_hold_leaves_it() {
        let open = BargeCtx {
            session: true,
            ..NONE
        };
        assert_eq!(barge_action("Never mind.", open), BargeAction::Drop);
        assert_eq!(barge_action("Hold on.", open), BargeAction::None);
        assert_eq!(barge_action("Stop, play jazz.", open), BargeAction::None);
        let busy = BargeCtx { busy: true, ..open };
        assert_eq!(barge_action("Never mind.", busy), BargeAction::None);
        assert_eq!(barge_action("Iris, never mind.", busy), BargeAction::Drop);
        // a request in flight as well: written to .barge, not just dropped
        assert_eq!(
            barge_action(
                "Never mind.",
                BargeCtx {
                    pending: true,
                    ..open
                }
            ),
            BargeAction::Consume(Stop)
        );
    }

    #[test]
    fn a_partial_writes_stop_hold_or_name() {
        for t in [
            "Stop.",
            "stop",
            "Iris, stop.",
            "okay, stop it.",
            "never mind",
            "stop, play some",
        ] {
            assert_eq!(partial_barge(t), Some(Stop), "{t:?}");
        }
        for t in ["Wait.", "hold on", "Hold on.", "Iris, wait.", "Wait, wait."] {
            assert_eq!(partial_barge(t), Some(Hold), "{t:?}");
        }
        // today's rule: her name or a stop word anywhere is a name
        for t in [
            "Iris, what's",
            "iris",
            "Stop playing the",
            "tell iris to",
            "wait for me",
            "pause the music",
        ] {
            assert_eq!(partial_barge(t), Some(Name), "{t:?}");
        }
        for t in ["and then she said", "", "see you friday", "hold on to that"] {
            assert_eq!(partial_barge(t), None, "{t:?}");
        }
        // a wait inside a longer partial is a name, as before
        assert_eq!(partial_barge("Wait, make it"), Some(Name));
    }

    #[test]
    fn apostrophes_and_a_trailing_friday_are_handled_as_the_relay_does() {
        assert_eq!(whole_barge("That's enough."), Some(Stop));
        assert_eq!(whole_barge("That\u{2019}s enough"), Some(Stop));
        assert_eq!(whole_barge("Stop, Friday."), Some(Stop));
        assert_eq!(whole_barge("Hold on Friday"), Some(Hold));
        // "Iris's" is "iriss" once the apostrophe goes: not her name on either side
        assert_eq!(whole_barge("Stop Iris's"), None);
        assert_eq!(whole_barge("Iris's stop"), None);
    }

    #[test]
    fn the_kinds_order_by_strength_and_parse_leniently() {
        assert!(Stop > Hold && Hold > Name);
        assert_eq!(BargeKind::parse(""), Name);
        assert_eq!(BargeKind::parse("stop\n"), Stop);
        assert_eq!(BargeKind::parse("hold"), Hold);
        assert_eq!(BargeKind::parse("garbage"), Name);
        for k in [Name, Hold, Stop] {
            assert_eq!(BargeKind::parse(k.as_str()), k);
        }
    }
}
