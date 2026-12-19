//! A session json as the relay reads it.
//!
//! The listener writes `<ms>.json` into the spool and the relay's `take_job` reads it. This
//! module is that reading, key by key, with the same tolerance: every key is optional, a key it
//! does not know is ignored, a value of the wrong type for a flag is read as the default, and
//! only a few shapes make the relay give up on the file ([`ParseError`]).
//!
//! What the Python relay does, and where this mirrors it:
//!
//! | Step in `take_job` / `on_session` | Here |
//! |---|---|
//! | `json.loads(read_text())` | [`parse`]: the bytes must be UTF-8 and one JSON value |
//! | `"announce" in data` (a dict with that key) | [`Kept::Announce`], whatever else the dict holds |
//! | `data.get("audio", "")` joined to the spool path | `audio`: absent is `""`, a non-string is [`ParseError::AudioNotAString`] |
//! | `data.get("text", "").strip()` | `text`: absent is `""`, a non-string is [`ParseError::TextNotAString`], else stripped as Python's `str.strip()` |
//! | `bool(data.get("test"))` and `bool(data.get("bare"))` | [`truthy`] |
//! | `session_origin(data.get("origin"), test)` | `origin`: absent or null is `wake` for a test file and `heard` otherwise, an unknown value is `heard` |
//! | `listened_keys(data)` | `heard_ms`, `intent`, `early`, `weak`, `busy`, `name_at`, `judged`, `judge_mode` |
//!
//! `spooled_ms` is written by the listener and never read by the relay; it is kept here for
//! completeness and takes no part in a decision.
//!
//! Known differences from Python's `json`, all for input the listener never writes: Python
//! accepts the literals `NaN`, `Infinity` and `-Infinity`, a number outside the range of a
//! double, a lone surrogate escape (`"\ud800"`) and nesting deeper than 128; `serde_json`
//! rejects each, so such a file is a [`ParseError::NotJson`] here. The parity test pins these.

use iris_core::text::trim;
use iris_intents::Origin;
use iris_pyjson::truthy;
use serde_json::{Map, Value};
use std::fmt;

/// The longest announcement the relay says: `ANNOUNCE_MAX_CHARS`.
pub const ANNOUNCE_MAX_CHARS: usize = 300;

/// Where her name stood in a wake by name (the json's `name_at`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NameAt {
    /// The name alone ("Iris.").
    Alone,
    /// The name first, the command after it.
    First,
    /// The name last, the command before it.
    Last,
}

impl NameAt {
    /// The position written `word`, if it is one.
    pub fn parse(word: &str) -> Option<NameAt> {
        match word {
            "alone" => Some(NameAt::Alone),
            "first" => Some(NameAt::First),
            "last" => Some(NameAt::Last),
            _ => None,
        }
    }

    /// The word the listener writes.
    pub fn as_str(self) -> &'static str {
        match self {
            NameAt::Alone => "alone",
            NameAt::First => "first",
            NameAt::Last => "last",
        }
    }
}

/// One voice session: what `take_job` hands `on_session`.
#[derive(Clone, PartialEq)]
pub struct Session {
    /// His words, stripped. Private: never print it.
    pub text: String,
    /// The recording's name inside the spool (`<ms>.wav`), `""` when the json names none.
    pub audio: String,
    /// `"test": true` (or any truthy value): a person testing the relay.
    pub test: bool,
    /// How the session came to be.
    pub origin: Origin,
    /// `"bare": true`: the command after an acknowledged bare wake.
    pub bare: bool,
    /// Unix milliseconds at which his speech ended, 0 when absent or not a positive number.
    pub heard_ms: u64,
    /// Unix milliseconds at which the json was written, read like `heard_ms`. The relay does
    /// not read it.
    pub spooled_ms: u64,
    /// The listener's `intent`, as sent (`None` when absent or null). Checked later by
    /// `iris_intents::listener_intent`.
    pub intent: Option<Value>,
    /// `"early": true` (only a JSON true): the listener closed the capture early.
    pub early: bool,
    /// `"wake": "weak"` (only that string): a sound-alike wake. Anything else is a name wake.
    pub weak: bool,
    /// `"busy"`: utterances without a wake phrase in the 15 s before the wake. 0 when absent or
    /// not an integer.
    pub busy: u64,
    /// `"name_at"`, `None` when absent or not one of the three words.
    pub name_at: Option<NameAt>,
    /// `"judged": true` (only a JSON true): `iris-judge` decided an utterance the listener's
    /// rule ignored was meant for her. The origin stays `wake`.
    pub judged: bool,
    /// `"judge_mode"` as sent when it is a string (`"name"` or `"all"`), `""` otherwise.
    pub judge_mode: String,
}

impl fmt::Debug for Session {
    // The text is private: its length stands in for it.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Session")
            .field("text_chars", &self.text.chars().count())
            .field("audio", &self.audio)
            .field("test", &self.test)
            .field("origin", &self.origin)
            .field("bare", &self.bare)
            .field("heard_ms", &self.heard_ms)
            .field("spooled_ms", &self.spooled_ms)
            .field("intent", &self.intent.is_some())
            .field("early", &self.early)
            .field("weak", &self.weak)
            .field("busy", &self.busy)
            .field("name_at", &self.name_at)
            .field("judged", &self.judged)
            .field("judge_mode", &self.judge_mode)
            .finish()
    }
}

/// Why an announcement cannot be said: the relay's `announce_problem`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AnnounceProblem {
    /// The `announce` value is not a string.
    NotAString,
    /// It is empty once stripped.
    Empty,
    /// It is longer than [`ANNOUNCE_MAX_CHARS`] once stripped.
    TooLong,
}

impl AnnounceProblem {
    /// The words the relay logs (`announce dropped (<reason>)`).
    pub fn reason(self) -> &'static str {
        match self {
            AnnounceProblem::NotAString => "not a string",
            AnnounceProblem::Empty => "empty",
            AnnounceProblem::TooLong => "too long",
        }
    }
}

/// A spool file `{"announce": ...}`: not a session, said at once and deleted.
#[derive(Clone, PartialEq)]
pub struct Announce {
    /// The announced text, stripped, when the value is a string. Private.
    pub text: Option<String>,
    /// `"test": true`: it is only logged.
    pub test: bool,
}

impl fmt::Debug for Announce {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Announce")
            .field("text_chars", &self.text.as_ref().map(|t| t.chars().count()))
            .field("test", &self.test)
            .finish()
    }
}

impl Announce {
    /// Why this cannot be said, or `None` when it can (the relay's `announce_problem`).
    pub fn problem(&self) -> Option<AnnounceProblem> {
        match &self.text {
            None => Some(AnnounceProblem::NotAString),
            Some(text) if text.is_empty() => Some(AnnounceProblem::Empty),
            Some(text) if text.chars().count() > ANNOUNCE_MAX_CHARS => {
                Some(AnnounceProblem::TooLong)
            }
            Some(_) => None,
        }
    }

    /// The length of the text in characters, 0 when it is no string.
    pub fn chars(&self) -> usize {
        self.text.as_ref().map_or(0, |t| t.chars().count())
    }
}

/// What a session json holds.
#[derive(Clone, Debug, PartialEq)]
pub enum Kept {
    /// A voice session.
    Session(Session),
    /// An announcement from another program.
    Announce(Announce),
}

/// Why the relay cannot read a file. The first four make `take_job` fail before it moves the
/// file, so it ends up as `<name>.json.bad`; [`ParseError::TextNotAString`] fails after the move,
/// so the file stays as `<name>.json` in `voice-notes/` (see [`ParseError::stays_as_json`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParseError {
    /// The file is not valid UTF-8 (`read_text` raises).
    NotUtf8,
    /// The text is not one JSON value.
    NotJson,
    /// The JSON value is not an object (`data.get` raises).
    NotAnObject,
    /// `audio` is present and not a string (joining it to the spool path raises).
    AudioNotAString,
    /// `text` is present and not a string (`.strip()` raises, after the file was moved).
    TextNotAString,
}

impl ParseError {
    /// A short fixed phrase naming the reason, safe to log.
    pub fn reason(self) -> &'static str {
        match self {
            ParseError::NotUtf8 => "not-utf8",
            ParseError::NotJson => "not-json",
            ParseError::NotAnObject => "not-an-object",
            ParseError::AudioNotAString => "audio-not-a-string",
            ParseError::TextNotAString => "text-not-a-string",
        }
    }

    /// True when the relay fails only after moving the file, so it stays `<ms>.json` in
    /// `voice-notes/` instead of becoming `<ms>.json.bad`.
    pub fn stays_as_json(self) -> bool {
        self == ParseError::TextNotAString
    }
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.reason())
    }
}

impl std::error::Error for ParseError {}

/// A flag key of the json read as `bool(data.get(key))`: absent is false.
fn flag(object: &Map<String, Value>, key: &str) -> bool {
    object.get(key).is_some_and(truthy)
}

/// `heard_ms_of` of the relay: a positive number as an integer (truncated), else 0. A boolean is
/// not a number.
fn positive_ms(value: Option<&Value>) -> u64 {
    let Some(Value::Number(n)) = value else {
        return 0;
    };
    if let Some(v) = n.as_u64() {
        return v;
    }
    if n.as_i64().is_some() {
        return 0; // a negative integer
    }
    match n.as_f64() {
        // `as` saturates, as Python's int() of a large float is exact and this is only a time
        Some(v) if v > 0.0 => v as u64,
        _ => 0,
    }
}

/// `busy_of` of the relay: a non-negative integer, else 0. A float, even a whole one, a
/// boolean and a string are 0.
fn busy_of(value: Option<&Value>) -> u64 {
    match value {
        Some(Value::Number(n)) => n.as_u64().unwrap_or(0),
        _ => 0,
    }
}

/// The origin the relay gives a session (`session_origin`).
fn origin_of(value: Option<&Value>, test: bool) -> Origin {
    match value {
        None | Some(Value::Null) if test => Origin::Wake,
        Some(Value::String(word)) => Origin::parse(word).unwrap_or(Origin::Heard),
        _ => Origin::Heard,
    }
}

/// Read one spool or `voice-notes/` file the way the relay's `take_job` does.
pub fn parse(bytes: &[u8]) -> Result<Kept, ParseError> {
    let text = std::str::from_utf8(bytes).map_err(|_| ParseError::NotUtf8)?;
    let value: Value = serde_json::from_str(text).map_err(|_| ParseError::NotJson)?;
    let Value::Object(object) = value else {
        return Err(ParseError::NotAnObject);
    };
    let test = flag(&object, "test");
    if let Some(announced) = object.get("announce") {
        return Ok(Kept::Announce(Announce {
            text: announced.as_str().map(|t| trim(t).to_string()),
            test,
        }));
    }
    let audio = match object.get("audio") {
        None => String::new(),
        Some(Value::String(name)) => name.clone(),
        Some(_) => return Err(ParseError::AudioNotAString),
    };
    let text = match object.get("text") {
        None => String::new(),
        Some(Value::String(words)) => trim(words).to_string(),
        Some(_) => return Err(ParseError::TextNotAString),
    };
    Ok(Kept::Session(Session {
        text,
        audio,
        test,
        origin: origin_of(object.get("origin"), test),
        bare: flag(&object, "bare"),
        heard_ms: positive_ms(object.get("heard_ms")),
        spooled_ms: positive_ms(object.get("spooled_ms")),
        intent: object.get("intent").filter(|v| !v.is_null()).cloned(),
        early: object.get("early") == Some(&Value::Bool(true)),
        weak: object.get("wake").and_then(Value::as_str) == Some("weak"),
        busy: busy_of(object.get("busy")),
        name_at: object
            .get("name_at")
            .and_then(Value::as_str)
            .and_then(NameAt::parse),
        judged: object.get("judged") == Some(&Value::Bool(true)),
        judge_mode: object
            .get("judge_mode")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn session(body: &str) -> Session {
        match parse(body.as_bytes()) {
            Ok(Kept::Session(s)) => s,
            other => panic!("not a session: {other:?}"),
        }
    }

    #[test]
    fn the_listeners_own_shapes_are_read_key_by_key() {
        // the json spool_body writes for a wake by name that is a complete command
        let s = session(
            r#"{"text":"Iris, what time is it?","audio":"1700000000123.wav","origin":"wake","bare":true,"wake":"name","busy":2,"name_at":"first","heard_ms":1700000000000,"spooled_ms":1700000000123,"early":true,"intent":{"name":"time","args":{}}}"#,
        );
        assert_eq!(s.text, "Iris, what time is it?");
        assert_eq!(s.audio, "1700000000123.wav");
        assert_eq!(s.origin, Origin::Wake);
        assert!(s.bare && s.early && !s.weak && !s.test);
        assert_eq!((s.busy, s.name_at), (2, Some(NameAt::First)));
        assert_eq!(
            (s.heard_ms, s.spooled_ms),
            (1_700_000_000_000, 1_700_000_000_123)
        );
        assert_eq!(s.intent, Some(json!({"name": "time", "args": {}})));
    }

    #[test]
    fn an_older_listeners_json_has_only_the_first_keys() {
        let s = session(r#"{"text":"stop the song","audio":"5.wav","origin":"heard"}"#);
        assert_eq!(s.origin, Origin::Heard);
        assert_eq!((s.heard_ms, s.spooled_ms, s.busy), (0, 0, 0));
        assert!(!s.bare && !s.early && !s.weak && s.name_at.is_none() && s.intent.is_none());
        assert!(!s.judged && s.judge_mode.is_empty());
    }

    #[test]
    fn the_judge_keys_are_a_json_true_and_a_string() {
        let s = session(r#"{"judged":true,"judge_mode":"all"}"#);
        assert!(s.judged);
        assert_eq!(s.judge_mode, "all");
        for value in ["1", r#""true""#, "null", "[true]", "false"] {
            assert!(
                !session(&format!(r#"{{"judged":{value}}}"#)).judged,
                "{value}"
            );
        }
        for value in ["3", "null", r#"["name"]"#, "true"] {
            let s = session(&format!(r#"{{"judge_mode":{value}}}"#));
            assert_eq!(s.judge_mode, "", "{value}");
        }
    }

    #[test]
    fn a_table_of_origins() {
        let cases = [
            (r#"{"origin":"wake"}"#, Origin::Wake),
            (r#"{"origin":"follow"}"#, Origin::Follow),
            (r#"{"origin":"armed"}"#, Origin::Armed),
            (r#"{"origin":"heard"}"#, Origin::Heard),
            // a missing or unknown origin is the least trusted
            (r"{}", Origin::Heard),
            (r#"{"origin":null}"#, Origin::Heard),
            (r#"{"origin":"Wake"}"#, Origin::Heard),
            (r#"{"origin":""}"#, Origin::Heard),
            (r#"{"origin":5}"#, Origin::Heard),
            (r#"{"origin":["wake"]}"#, Origin::Heard),
            // a test file with no origin is a wake, so hand-written files keep working
            (r#"{"test":true}"#, Origin::Wake),
            (r#"{"test":true,"origin":null}"#, Origin::Wake),
            (r#"{"test":true,"origin":"armed"}"#, Origin::Armed),
            (r#"{"test":true,"origin":"nope"}"#, Origin::Heard),
            (r#"{"test":false}"#, Origin::Heard),
        ];
        for (body, want) in cases {
            assert_eq!(session(body).origin, want, "{body}");
        }
    }

    #[test]
    fn flags_read_as_python_truthiness_and_early_only_as_true() {
        for (value, want) in [
            ("true", true),
            ("false", false),
            ("null", false),
            ("0", false),
            ("0.0", false),
            ("-0.0", false),
            ("1", true),
            ("-1", true),
            ("0.5", true),
            (r#""""#, false),
            (r#""no""#, true),
            ("[]", false),
            ("[0]", true),
            ("{}", false),
            (r#"{"a":1}"#, true),
        ] {
            let s = session(&format!(r#"{{"test":{value},"bare":{value}}}"#));
            assert_eq!((s.test, s.bare), (want, want), "{value}");
            // early is a JSON true and nothing else
            let s = session(&format!(r#"{{"early":{value}}}"#));
            assert_eq!(s.early, value == "true", "early {value}");
        }
        assert!(!session("{}").test);
    }

    #[test]
    fn the_listener_keys_have_the_relays_defaults() {
        for (body, heard, busy, weak, name_at) in [
            (r#"{"heard_ms":1500}"#, 1500, 0, false, None),
            (r#"{"heard_ms":1500.9}"#, 1500, 0, false, None),
            (r#"{"heard_ms":0.5}"#, 0, 0, false, None),
            (r#"{"heard_ms":-3}"#, 0, 0, false, None),
            (r#"{"heard_ms":true}"#, 0, 0, false, None),
            (r#"{"heard_ms":"1500"}"#, 0, 0, false, None),
            (r#"{"heard_ms":null}"#, 0, 0, false, None),
            (
                r#"{"heard_ms":18446744073709551615}"#,
                u64::MAX,
                0,
                false,
                None,
            ),
            (r#"{"busy":3}"#, 0, 3, false, None),
            (r#"{"busy":-2}"#, 0, 0, false, None),
            (r#"{"busy":2.0}"#, 0, 0, false, None),
            (r#"{"busy":true}"#, 0, 0, false, None),
            (r#"{"busy":"3"}"#, 0, 0, false, None),
            (r#"{"wake":"weak"}"#, 0, 0, true, None),
            (r#"{"wake":"name"}"#, 0, 0, false, None),
            (r#"{"wake":"Weak"}"#, 0, 0, false, None),
            (r#"{"wake":5}"#, 0, 0, false, None),
            (r#"{"name_at":"alone"}"#, 0, 0, false, Some(NameAt::Alone)),
            (r#"{"name_at":"last"}"#, 0, 0, false, Some(NameAt::Last)),
            (r#"{"name_at":"First"}"#, 0, 0, false, None),
            (r#"{"name_at":""}"#, 0, 0, false, None),
            (r#"{"name_at":5}"#, 0, 0, false, None),
        ] {
            let s = session(body);
            assert_eq!(
                (s.heard_ms, s.busy, s.weak, s.name_at),
                (heard, busy, weak, name_at),
                "{body}"
            );
        }
    }

    #[test]
    fn an_intent_is_kept_as_sent_and_null_is_absent() {
        assert_eq!(session(r#"{"intent":null}"#).intent, None);
        assert_eq!(session(r#"{"intent":{}}"#).intent, Some(json!({})));
        assert_eq!(session(r#"{"intent":"time"}"#).intent, Some(json!("time")));
        assert_eq!(session(r#"{"intent":[]}"#).intent, Some(json!([])));
    }

    #[test]
    fn text_is_stripped_the_way_python_strips() {
        assert_eq!(session(r#"{"text":"  hi \n"}"#).text, "hi");
        assert_eq!(session("{\"text\":\"\\u00a0\\u2003x\\u001f\"}").text, "x");
        assert_eq!(session(r#"{"text":"   "}"#).text, "");
        assert_eq!(session("{}").text, "");
        assert_eq!(
            session(r#"{"text":"play ünïcode ♪"}"#).text,
            "play ünïcode ♪"
        );
    }

    #[test]
    fn unknown_keys_and_a_repeated_key_are_tolerated() {
        let s = session(r#"{"text":"a","future":{"x":[1,2]},"text":"b"}"#);
        assert_eq!(s.text, "b", "the last of a repeated key wins, as in Python");
    }

    #[test]
    fn an_announcement_is_not_a_session_whatever_else_the_file_holds() {
        let kept = parse(br#"{"announce":"  Your tea is ready  ","text":"x","audio":5}"#);
        let Ok(Kept::Announce(a)) = kept else {
            panic!("not an announcement: {kept:?}");
        };
        assert_eq!(a.text.as_deref(), Some("Your tea is ready"));
        assert_eq!(a.problem(), None);
        assert!(!a.test);
        let a = |body: &str| match parse(body.as_bytes()) {
            Ok(Kept::Announce(a)) => a,
            other => panic!("{other:?}"),
        };
        assert_eq!(
            a(r#"{"announce":""}"#).problem(),
            Some(AnnounceProblem::Empty)
        );
        assert_eq!(
            a(r#"{"announce":"  "}"#).problem(),
            Some(AnnounceProblem::Empty)
        );
        assert_eq!(
            a(r#"{"announce":5}"#).problem(),
            Some(AnnounceProblem::NotAString)
        );
        assert_eq!(
            a(r#"{"announce":null}"#).problem(),
            Some(AnnounceProblem::NotAString)
        );
        let long = format!(r#"{{"announce":"{}"}}"#, "x".repeat(301));
        assert_eq!(a(&long).problem(), Some(AnnounceProblem::TooLong));
        let edge = format!(r#"{{"announce":"{}"}}"#, "x".repeat(300));
        assert_eq!(a(&edge).problem(), None);
        assert_eq!(a(&edge).chars(), 300);
        assert!(a(r#"{"announce":"hi","test":true}"#).test);
        assert_eq!(AnnounceProblem::TooLong.reason(), "too long");
    }

    #[test]
    fn a_file_the_relay_cannot_read_is_rejected_for_the_relays_reason() {
        let cases: [(&[u8], ParseError); 12] = [
            (b"", ParseError::NotJson),
            (b"   ", ParseError::NotJson),
            (b"{", ParseError::NotJson),
            (b"{\"text\":\"a\"} trailing", ParseError::NotJson),
            // a byte order mark is valid UTF-8, and Python's json.loads refuses it
            (b"\xef\xbb\xbf{}", ParseError::NotJson),
            (b"{\"text\":\"\xff\"}", ParseError::NotUtf8),
            (b"[]", ParseError::NotAnObject),
            (br#""text""#, ParseError::NotAnObject),
            (b"5", ParseError::NotAnObject),
            (b"null", ParseError::NotAnObject),
            (br#"{"audio":5}"#, ParseError::AudioNotAString),
            (br#"{"text":5}"#, ParseError::TextNotAString),
        ];
        for (bytes, want) in cases {
            assert_eq!(
                parse(bytes).unwrap_err(),
                want,
                "{:?}",
                String::from_utf8_lossy(bytes)
            );
        }
        // audio is read first: a file with both wrong fails before it is moved
        assert_eq!(
            parse(br#"{"audio":null,"text":null}"#).unwrap_err(),
            ParseError::AudioNotAString
        );
        assert!(ParseError::TextNotAString.stays_as_json());
        assert!(!ParseError::AudioNotAString.stays_as_json());
        assert_eq!(ParseError::NotAnObject.to_string(), "not-an-object");
    }

    #[test]
    fn a_recording_name_is_kept_whatever_it_looks_like() {
        assert_eq!(session(r#"{"audio":""}"#).audio, "");
        assert_eq!(session(r#"{"audio":"../x.wav"}"#).audio, "../x.wav");
        assert_eq!(session("{}").audio, "");
    }

    #[test]
    fn debug_never_shows_the_words() {
        let s = session(r#"{"text":"my secret words","audio":"1.wav"}"#);
        let shown = format!("{s:?}");
        assert!(!shown.contains("secret"), "{shown}");
        assert!(shown.contains("text_chars: 15"), "{shown}");
        let a = Announce {
            text: Some("secret note".into()),
            test: false,
        };
        assert!(!format!("{a:?}").contains("secret"));
    }
}
