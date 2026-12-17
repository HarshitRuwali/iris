//! The bytes on the socket: one JSON line each way, written exactly as Python's `json.dumps`
//! writes them (`", "` and `": "` separators, everything outside printable ASCII escaped), so
//! the plugin reads the same request from either client and the size limit means the same
//! thing.
//!
//! ```text
//! -> {"target": "matrix", "message": "text"}              a post
//! -> {"target": "matrix", "message": "text", "text_only": true}
//! -> {"target": "push", "message": "text"}                 a push notification (text only)
//! -> {"target": "telegram:123", "message": "text"}         any other gateway platform, text only
//! -> {"type": "ping"}                                      a readiness check
//! -> {"type": "ping", "target": "push"}                    a readiness check for a channel
//! <- {"ok": true, ...}   or   {"ok": false, "error": "reason"}
//! <- {"ok": true, "queued": true, ...}   the homeserver is unreachable; the gateway will retry
//! <- {"ok": true, "result": {"fallback": "matrix", "reason": "..."}}   a push that went to Matrix
//! <- {"ok": true, "result": {"uncertain": true, "reason": "..."}}      a push still running at its budget
//! ```

use crate::target::Target;
use iris_core::text;
use iris_pyjson::truthy;
use serde_json::Value;

/// The most bytes a request may have on the wire, newline included: the plugin refuses more.
pub const MAX_REQUEST_BYTES: usize = 256 * 1024;

/// The most bytes read from a reply before it is refused. A reply is a few hundred bytes.
pub const MAX_REPLY_BYTES: usize = 1024 * 1024;

/// The request that asks whether the gateway could send now.
pub const PING_LINE: &str = "{\"type\": \"ping\"}\n";

/// The request that asks whether a send to the channel `target` (`push`, `telegram:1`...) could
/// go out now, or would fall back to Matrix.
pub fn ping_line(target: &Target) -> String {
    let mut line = String::from("{\"type\": \"ping\", \"target\": \"");
    push_escaped(&mut line, target.as_str());
    line.push_str("\"}\n");
    line
}

/// The bytes of a post that are not target or message, newline included.
const FRAME_BYTES: usize = "{\"target\": \"\", \"message\": \"\"}\n".len();

/// The field a text-only post adds before the closing brace.
const TEXT_ONLY_FIELD: &str = ", \"text_only\": true";

/// Whether `text` is empty or only white space, as Python's `not text.strip()`.
pub fn is_blank(text: &str) -> bool {
    text::trim(text).is_empty()
}

/// The bytes `c` takes inside a JSON string with every non-ASCII character escaped.
fn escaped_bytes(c: char) -> usize {
    match c {
        '"' | '\\' | '\n' | '\r' | '\t' | '\u{8}' | '\u{c}' => 2,
        ' '..='~' => 1,
        c if u32::from(c) < 0x1_0000 => 6,
        _ => 12,
    }
}

/// Append `text` to `out` as a JSON string body (no quotes), as `json.dumps` with its defaults.
fn push_escaped(out: &mut String, text: &str) {
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            c => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
        }
    }
}

/// The size the client measures a post at: the bytes of `{"target": ..., "message": ...}` and a
/// newline, JSON-encoded. A text-only post then adds [`TEXT_ONLY_FIELD`] (19 bytes) that this
/// does not count, as in the Python client: a text-only post within 19 bytes of the limit is
/// sent and the plugin refuses it as too large.
pub fn request_size(target: &Target, text: &str) -> usize {
    let escaped = |s: &str| s.chars().map(escaped_bytes).sum::<usize>();
    FRAME_BYTES + escaped(target.as_str()) + escaped(text)
}

/// The line that posts `text` to `target`, newline included.
pub fn request_line(target: &Target, text: &str, text_only: bool) -> String {
    let mut line = String::with_capacity(request_size(target, text) + TEXT_ONLY_FIELD.len());
    line.push_str("{\"target\": \"");
    push_escaped(&mut line, target.as_str());
    line.push_str("\", \"message\": \"");
    push_escaped(&mut line, text);
    line.push('"');
    if text_only {
        line.push_str(TEXT_ONLY_FIELD);
    }
    line.push_str("}\n");
    line
}

/// `str(value)` for the reason a reply gives: a string as it is, `None`, `True` and `False` as
/// Python spells them, anything else as compact JSON.
fn reason_text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        other => other.to_string(),
    }
}

/// Whether a byte is white space for Python's `bytes.strip()`.
fn is_ascii_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
}

/// What became of a post the gateway accepted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Delivery {
    /// The gateway posted it (a ping that is ready also answers this).
    Sent,
    /// The homeserver could not be reached: the gateway wrote the post to its retry queue and
    /// will send it later, in order. Not a failure, and not yet delivered.
    Queued,
    /// A `push` the gateway could not deliver to the app and sent to the Matrix home room
    /// instead, for `reason`. With `queued` the Matrix post is in the gateway's retry queue
    /// and not yet delivered. A ping that is ready only by Matrix answers this too.
    Fallback { reason: String, queued: bool },
    /// A `push` that was still running when the gateway's push budget ran out: it may or may not
    /// have reached the app, and the gateway did not send it to Matrix. Counted as sent, and not
    /// to be sent again.
    Unconfirmed { reason: String },
}

/// The reason of a reply that says `"fallback": "matrix"`, at the top (a ping) or in `result` (a
/// post); an empty string when it gives none.
fn fallback_reason(map: &serde_json::Map<String, Value>) -> Option<String> {
    let nested = map.get("result").and_then(Value::as_object);
    [Some(map), nested].into_iter().flatten().find_map(|m| {
        (m.get("fallback") == Some(&Value::String("matrix".to_owned())))
            .then(|| m.get("reason").map(reason_text).unwrap_or_default())
    })
}

/// Whether `result.uncertain` is exactly `true` (a push that timed out and may have arrived).
fn is_uncertain(map: &serde_json::Map<String, Value>) -> bool {
    map.get("result")
        .and_then(|r| r.get("uncertain"))
        .is_some_and(|u| u == &Value::Bool(true))
}

/// What a reply says: the [`Delivery`] when the gateway answered ok, else `Err` with its
/// reason, or `Err(None)` when it gave none (the caller names the failure then).
///
/// Only the first line counts. A reply that is empty, is not JSON or is not an object is a
/// failure with a reason of its own. An ok reply is [`Delivery::Queued`] only when its `queued`
/// is exactly `true`; a gateway that never queues (an older plugin) never says so, so the
/// reply is [`Delivery::Sent`] as before.
pub fn interpret(reply: &[u8]) -> Result<Delivery, Option<String>> {
    if reply.iter().all(|b| is_ascii_space(*b)) {
        return Err(Some(
            "the gateway closed the connection without a reply".to_owned(),
        ));
    }
    let first = reply.split(|b| *b == b'\n').next().unwrap_or_default();
    match serde_json::from_slice::<Value>(first) {
        Err(_) => Err(Some("the gateway sent a reply that is not JSON".to_owned())),
        Ok(Value::Object(map)) if map.get("ok").is_some_and(truthy) => {
            let queued = map.get("queued") == Some(&Value::Bool(true));
            Ok(match fallback_reason(&map) {
                None if is_uncertain(&map) => Delivery::Unconfirmed {
                    reason: map
                        .get("result")
                        .and_then(|r| r.get("reason"))
                        .map(reason_text)
                        .unwrap_or_default(),
                },
                Some(reason) => Delivery::Fallback { reason, queued },
                None if queued => Delivery::Queued,
                None => Delivery::Sent,
            })
        }
        Ok(Value::Object(map)) => Err(map.get("error").map(reason_text)),
        Ok(_) => Err(Some("unexpected reply".to_owned())),
    }
}

#[cfg(test)]
mod tests {
    use super::{
        interpret, is_blank, push_escaped, request_line, request_size, Delivery, MAX_REQUEST_BYTES,
        PING_LINE,
    };
    use crate::target::Target;

    fn escaped(text: &str) -> String {
        let mut out = String::new();
        push_escaped(&mut out, text);
        out
    }

    /// Each row is a text and what Python's `json.dumps` writes for it, minus the quotes (run
    /// in Python to get them).
    #[test]
    fn a_string_is_escaped_as_python_json_dumps_does() {
        let rows = [
            ("plain", "plain"),
            ("q\"uote\\back", "q\\\"uote\\\\back"),
            ("nl\ncr\rtab\t\u{8}\u{c}", "nl\\ncr\\rtab\\t\\b\\f"),
            ("\u{1}\u{1f}\u{7f}", "\\u0001\\u001f\\u007f"),
            ("\u{e9}\u{20ac}", "\\u00e9\\u20ac"),
            ("\u{928}", "\\u0928"),
            ("\u{1f600}", "\\ud83d\\ude00"),
            ("a/b</script> ", "a/b</script> "),
        ];
        for (text, want) in rows {
            assert_eq!(escaped(text), want, "{text:?}");
        }
    }

    #[test]
    fn the_size_counted_is_the_size_written() {
        let target = Target::room("!r\u{e9}:example.org").unwrap();
        for text in [
            "",
            "hi",
            "a\"b\\c\n",
            "\u{1}\u{7f}\u{e9}\u{928}\u{1f600}",
            &"x".repeat(1000),
        ] {
            let line = request_line(&target, text, false);
            assert_eq!(line.len(), request_size(&target, text), "{text:?}");
        }
    }

    #[test]
    fn a_post_is_written_as_python_writes_it() {
        let home = Target::home();
        assert_eq!(
            request_line(&home, "hi", false),
            "{\"target\": \"matrix\", \"message\": \"hi\"}\n"
        );
        let thread = Target::thread("!r:x", "$e").unwrap();
        assert_eq!(
            request_line(&thread, "\u{e9}\n", true),
            "{\"target\": \"matrix:!r:x:$e\", \"message\": \"\\u00e9\\n\", \"text_only\": true}\n"
        );
        assert_eq!(request_size(&home, ""), 36);
        assert_eq!(PING_LINE, "{\"type\": \"ping\"}\n");
    }

    #[test]
    fn the_text_only_field_is_not_part_of_the_size_that_is_checked() {
        let home = Target::home();
        let plain = request_line(&home, "hi", false);
        let only = request_line(&home, "hi", true);
        assert_eq!(only.len() - plain.len(), 19);
        assert_eq!(request_size(&home, "hi"), plain.len());
        assert_eq!(std::hint::black_box(MAX_REQUEST_BYTES), 262_144);
    }

    #[test]
    fn blank_is_python_strip_empty() {
        for blank in [
            "",
            " ",
            "\n",
            " \t\r\n",
            "\u{a0}",
            "\u{3000}",
            "\u{1c}\u{1f}",
        ] {
            assert!(is_blank(blank), "{blank:?}");
        }
        for text in ["a", " a ", "\u{200b}", "-"] {
            assert!(!is_blank(text), "{text:?}");
        }
    }

    #[test]
    fn a_reply_is_ok_only_when_ok_is_true_in_the_python_sense() {
        let ok = [
            &br#"{"ok": true}"#[..],
            br#"{"ok": true, "result": {"success": true}}"#,
            br#"{"ok": 1}"#,
            br#"{"ok": "yes"}"#,
            br#"{"ok": [0]}"#,
            b"{\"ok\": true}\nextra lines are ignored",
        ];
        for reply in ok {
            assert_eq!(
                interpret(reply),
                Ok(Delivery::Sent),
                "{}",
                String::from_utf8_lossy(reply)
            );
        }
        let refused: [(&[u8], Option<&str>); 9] = [
            (
                br#"{"ok": false, "error": "no such room"}"#,
                Some("no such room"),
            ),
            (br#"{"ok": false}"#, None),
            (br#"{"error": "boom"}"#, Some("boom")),
            (br#"{"ok": 0, "error": ""}"#, Some("")),
            (br#"{"ok": null, "error": null}"#, Some("None")),
            (br#"{"ok": "", "error": 7}"#, Some("7")),
            (br#"{"ok": [], "error": true}"#, Some("True")),
            (br#"{"ok": false, "error": ["a", 1]}"#, Some("[\"a\",1]")),
            (br#"{}"#, None),
        ];
        for (reply, want) in refused {
            assert_eq!(
                interpret(reply),
                Err(want.map(str::to_owned)),
                "{}",
                String::from_utf8_lossy(reply)
            );
        }
    }

    #[test]
    fn an_ok_reply_with_queued_true_is_queued_and_nothing_else_is() {
        let queued = [
            &br#"{"ok": true, "queued": true}"#[..],
            br#"{"ok": true, "queued": true, "result": {"queued": true, "id": "1-2-3.json"}}"#,
        ];
        for reply in queued {
            assert_eq!(
                interpret(reply),
                Ok(Delivery::Queued),
                "{}",
                String::from_utf8_lossy(reply)
            );
        }
        // only a real `true`, and only on an ok reply
        let not_queued = [
            &br#"{"ok": true, "queued": false}"#[..],
            br#"{"ok": true, "queued": 1}"#,
            br#"{"ok": true, "queued": "true"}"#,
            br#"{"ok": true, "result": {"queued": true}}"#,
        ];
        for reply in not_queued {
            assert_eq!(
                interpret(reply),
                Ok(Delivery::Sent),
                "{}",
                String::from_utf8_lossy(reply)
            );
        }
        assert_eq!(
            interpret(br#"{"ok": false, "queued": true, "error": "no"}"#),
            Err(Some("no".to_owned()))
        );
    }

    #[test]
    fn a_reply_that_is_not_an_answer_is_a_failure_with_its_own_reason() {
        let empty = Err(Some(
            "the gateway closed the connection without a reply".to_owned(),
        ));
        for blank in [&b""[..], b"\n", b" \t\r\n\x0b\x0c"] {
            assert_eq!(interpret(blank), empty, "{blank:?}");
        }
        let not_json = Err(Some("the gateway sent a reply that is not JSON".to_owned()));
        for junk in [
            &b"hello"[..],
            b"{\"ok\": true",
            b"\xff\xfe",
            b"\nsecond line only",
        ] {
            assert_eq!(interpret(junk), not_json, "{junk:?}");
        }
        let unexpected = Err(Some("unexpected reply".to_owned()));
        for other in [&b"[true]"[..], b"true", b"\"ok\"", b"7", b"null"] {
            assert_eq!(interpret(other), unexpected, "{other:?}");
        }
    }

    #[test]
    fn a_reply_that_says_fallback_matrix_is_a_fallback_with_its_reason() {
        let fell = |reason: &str, queued: bool| {
            Ok(Delivery::Fallback {
                reason: reason.to_owned(),
                queued,
            })
        };
        // a sent post, a queued post and a ping carry the keys in different places
        assert_eq!(
            interpret(
                br#"{"ok": true, "result": {"success": true, "fallback": "matrix", "reason": "no push adapter"}}"#
            ),
            fell("no push adapter", false),
        );
        assert_eq!(
            interpret(
                br#"{"ok": true, "queued": true, "result": {"queued": true, "id": "1", "fallback": "matrix", "reason": "r"}}"#
            ),
            fell("r", true),
        );
        assert_eq!(
            interpret(br#"{"ok": true, "fallback": "matrix", "reason": "adapter missing"}"#),
            fell("adapter missing", false),
        );
        assert_eq!(
            interpret(br#"{"ok": true, "result": {"fallback": "matrix"}}"#),
            fell("", false),
        );
    }

    #[test]
    fn anything_else_in_the_fallback_field_is_not_a_fallback() {
        for reply in [
            &br#"{"ok": true, "result": {"fallback": "telegram", "reason": "r"}}"#[..],
            br#"{"ok": true, "result": {"fallback": true}}"#,
            br#"{"ok": true, "result": {"reason": "r"}}"#,
            br#"{"ok": true, "result": "matrix"}"#,
        ] {
            assert_eq!(interpret(reply), Ok(Delivery::Sent), "{reply:?}");
        }
        // a refusal stays a refusal whatever else it says
        assert_eq!(
            interpret(br#"{"ok": false, "fallback": "matrix", "error": "no"}"#),
            Err(Some("no".to_owned())),
        );
    }

    #[test]
    fn an_uncertain_push_is_unconfirmed_and_only_when_exactly_true() {
        assert_eq!(
            interpret(
                br#"{"ok": true, "result": {"success": true, "platform": "push", "uncertain": true, "reason": "push send still running after 20s"}}"#
            ),
            Ok(Delivery::Unconfirmed {
                reason: "push send still running after 20s".to_owned()
            }),
        );
        for reply in [
            &br#"{"ok": true, "result": {"uncertain": false}}"#[..],
            br#"{"ok": true, "result": {"uncertain": "true"}}"#,
            br#"{"ok": true, "uncertain": true}"#,
        ] {
            assert_eq!(interpret(reply), Ok(Delivery::Sent), "{reply:?}");
        }
    }

    #[test]
    fn the_channel_ping_line_is_the_ping_with_the_target() {
        let line = |t: &str| super::ping_line(&Target::parse(t).unwrap());
        assert_eq!(line("push"), "{\"type\": \"ping\", \"target\": \"push\"}\n");
        assert_eq!(
            line("telegram:caf\u{e9}"),
            "{\"type\": \"ping\", \"target\": \"telegram:caf\\u00e9\"}\n"
        );
    }
}
