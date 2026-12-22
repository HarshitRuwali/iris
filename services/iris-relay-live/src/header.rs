//! The fast tier's reply, read: the route header that starts it, the stall it must not be, the
//! bridge line it may offer, and the guess of a garbled request. All pure.

use iris_core::text::trim;
use iris_intents::Origin;

use crate::rx;
use crate::text::{covers, has, plain_words, speech_text, squash};
use crate::work::{without_headers, HEADER_FRILLS};

/// Where a reply sends the request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Route {
    Answer,
    Lookup,
    Hermes,
    Drop,
    Ask,
    Do,
    /// A header that names no route.
    Unknown,
}

impl Route {
    fn parse(word: &str) -> Route {
        match word.to_ascii_lowercase().as_str() {
            "answer" => Route::Answer,
            "lookup" => Route::Lookup,
            "hermes" => Route::Hermes,
            "drop" => Route::Drop,
            "ask" => Route::Ask,
            "do" => Route::Do,
            _ => Route::Unknown,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Route::Answer => "answer",
            Route::Lookup => "lookup",
            Route::Hermes => "hermes",
            Route::Drop => "drop",
            Route::Ask => "ask",
            Route::Do => "do",
            Route::Unknown => "unknown",
        }
    }
}

/// A route header line.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Header {
    pub route: Route,
    /// The text after the colon.
    pub request: String,
    /// The bridge line offered after `|| say:`, unchecked.
    pub say: String,
}

/// `text` without the frills at its ends.
fn unframed(text: &str) -> &str {
    text.trim_matches(|c| HEADER_FRILLS.contains(c))
}

/// Read a header line, wrapped in quotes or not.
pub fn parse_header(line: &str) -> Header {
    let line = trim(line);
    let mut core = line.trim_start_matches(|c| HEADER_FRILLS.contains(c));
    if core != line {
        core = unframed(core);
    }
    let mut say = "";
    if let Some(found) = rx!(r"(?is)\s*\|\|\s*say\s*:\s*(.*)$").and_then(|p| p.captures(core)) {
        let whole = found.get(0).map_or(core.len(), |m| m.start());
        say = found.get(1).map_or("", |m| unframed(m.as_str()));
        core = &core[..whole];
    }
    let shape = rx!(r"(?i)^=>\s*(answer|lookup|hermes|drop|ask|do)\b\s*(?::\s*(.*))?$");
    let Some(found) = shape.and_then(|p| p.captures(core)) else {
        return Header {
            route: Route::Unknown,
            request: String::new(),
            say: String::new(),
        };
    };
    Header {
        route: Route::parse(&found[1]),
        request: trim(found.get(2).map_or("", |m| m.as_str())).to_string(),
        say: say.to_string(),
    }
}

/// What to say of an answer whose first sentence may only stall ("One moment.").
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Stall {
    /// Its first sentence is still open, or a stall may yet be followed by more.
    Wait,
    /// Nothing but a stall.
    Only,
    /// The text after a leading stall.
    Rest(String),
    /// No stall: say it all.
    None,
}

/// A first sentence still open after this much is no stall.
const STALL_HOLD_CHARS: usize = 60;

/// Look for a stall at the start of `text`; `last` when no more is coming.
pub fn after_stall(text: &str, last: bool) -> Stall {
    let first = rx!(r"(?s)^\s*(.+?[.!?…])(?:\s+|$)").and_then(|p| p.captures(text));
    if first.is_none() && !last && text.chars().count() < STALL_HOLD_CHARS {
        return Stall::Wait;
    }
    let head = first
        .as_ref()
        .map_or(text, |f| f.get(1).map_or("", |m| m.as_str()));
    let stall = rx!(concat!(
        r"(?i)^(?:(?:(?:sure|okay|ok|alright|right|yes)[,.!]?\s+)?",
        r"(?:one (?:moment|sec(?:ond)?)|let me (?:check|see|look(?: (?:into|at) (?:it|that)|",
        r" (?:it|that) up)?|find out)|give me a (?:sec(?:ond)?|moment)|hold on|",
        r"just a (?:sec(?:ond)?|moment)|checking(?: now| on (?:it|that))?|on it|",
        r"working on it|looking (?:it|that) up)(?: for you)?[.!…]*)$"
    ));
    if !covers(stall, trim(head)) {
        return Stall::None;
    }
    let end = first.and_then(|f| f.get(0).map(|m| m.end()));
    let rest = trim(end.map_or("", |end| &text[end..]));
    match (rest.is_empty(), last) {
        (true, false) => Stall::Wait,
        (true, true) => Stall::Only,
        (false, _) => Stall::Rest(rest.to_string()),
    }
}

/// Words that name no subject.
const GENERIC: &str =
    " it that this them now for you your on into up out at the a an and to of my me ";

/// The bridge line to say for the model's offer `raw`, `""` when it is refused: two to eight
/// words that start with a look-up verb and name something from his words, no answer, promise,
/// number or question.
pub fn bridge_line(raw: &str, said: &str, request: &str) -> String {
    let line = squash(raw);
    let line = line
        .trim_matches(|c| " \t\"'`*_".contains(c))
        .trim_end_matches(|c| ".!… ".contains(c));
    let words = line.split_whitespace().count();
    let refused = rx!(concat!(
        r"(?i)\b(?:i|we|will|won't|gonna|going|done|finished|found|result|results|answer|answers|",
        r"here|there|yes|no|sure|okay|ok|sorry|please|soon|shortly|back|iris|friday|hermes|",
        r"have|has|had|is|are|was|were|you'll|you've|it's|that's)\b|['’]ll\b|['’]m\b|[\d,;:]"
    ));
    let lead = rx!(r"(?i)^(?:Checking|Looking|Searching|Reading|Finding|Fetching|Pulling)\b");
    let shape = (2..=8).contains(&words)
        && !line.contains('?')
        && !line.contains("=>")
        && !line.contains("||");
    if !shape || !has(lead, line) || has(refused, line) {
        return String::new();
    }
    let start = |w: &str| w.chars().take(5).collect::<String>();
    let heard: Vec<String> = plain_words(&format!("{said} {request}"))
        .iter()
        .map(|w| start(w))
        .collect();
    let names = plain_words(line)
        .iter()
        .skip(1)
        .filter(|w| !GENERIC.contains(&format!(" {w} ")))
        .any(|w| heard.contains(&start(w)));
    if names {
        format!("{line}.")
    } else {
        String::new()
    }
}

/// A model's words cleaned for use as a command: markup, quotes and line breaks out, at most
/// `most` words, no closing punctuation.
fn cleaned(raw: &str, most: usize) -> String {
    let text = speech_text(&squash(&without_headers(raw)));
    let text = text.replace('"', "").replace("=>", "");
    let text = text.trim_matches(|c| " \t'`*_?!.,;:".contains(c));
    let words: Vec<&str> = text.split_whitespace().take(most).collect();
    let joined = words.join(" ");
    joined.trim_matches(|c| " ,;:.".contains(c)).to_string()
}

/// The guess of `=> ask` as it is spoken.
pub fn guess_words(raw: &str) -> String {
    cleaned(raw, 8)
}

/// The request of `=> do`.
pub fn do_words(raw: &str) -> String {
    cleaned(raw, 30)
}

/// What the refusals look at of a request.
#[derive(Clone, Copy, Debug)]
pub struct Heard<'a> {
    pub text: &'a str,
    pub origin: Origin,
    /// Her name stood first, last or alone.
    pub named: bool,
    pub bare: bool,
    pub weak_busy: bool,
}

/// Why `=> ask` is not offered: only a wake session in which her name stood may have one.
pub fn ask_refusal(req: Heard<'_>) -> Option<String> {
    if req.origin != Origin::Wake {
        return Some(format!("{} session", req.origin.as_str()));
    }
    (!req.named).then(|| "name not said".to_string())
}

/// Why `=> do` is not offered: a follow-up may have one too.
pub fn do_refusal(req: Heard<'_>) -> Option<String> {
    if req.origin == Origin::Follow {
        return None;
    }
    ask_refusal(req)
}

/// Why `=> drop` is not honoured.
pub fn drop_refusal(req: Heard<'_>) -> Option<&'static str> {
    if req.bare {
        return Some("bare wake");
    }
    if req.origin != Origin::Follow && !req.weak_busy {
        return Some("wake session");
    }
    let name =
        rx!(r"(?i)\b(?:iris|irish|eris|ires|iras|friday|fried\s+day|frady|freddy|fridays)\b");
    if has(name, req.text) {
        return Some("name heard");
    }
    (req.text.split_whitespace().count() < 4).then_some("short")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_drop_stands_only_for_speech_that_was_not_hers() {
        let heard = Heard {
            text: "they won again last night",
            origin: Origin::Follow,
            named: false,
            bare: false,
            weak_busy: false,
        };
        assert_eq!(drop_refusal(heard), None);
        assert_eq!(
            drop_refusal(Heard {
                bare: true,
                ..heard
            }),
            Some("bare wake")
        );
        assert_eq!(
            drop_refusal(Heard {
                text: "all right then",
                ..heard
            }),
            Some("short")
        );
        let named = "so Irish said it was fine";
        assert_eq!(
            drop_refusal(Heard {
                text: named,
                ..heard
            }),
            Some("name heard")
        );
        let wake = Heard {
            origin: Origin::Wake,
            ..heard
        };
        assert_eq!(drop_refusal(wake), Some("wake session"));
        assert_eq!(
            drop_refusal(Heard {
                weak_busy: true,
                ..wake
            }),
            None
        );
        assert_eq!(ask_refusal(wake).as_deref(), Some("name not said"));
        assert_eq!(ask_refusal(heard).as_deref(), Some("follow session"));
        assert_eq!(do_refusal(heard), None);
    }
}
