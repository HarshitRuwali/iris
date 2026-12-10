//! How Python reads a JSON value, for the Rust programs that replace Python ones.
//!
//! The Python relay and the Matrix plugin test what they decoded with `if value:` and
//! `bool(value)`. A Rust program that must decide the same way cannot use Rust's idea of a
//! boolean; [`truthy`] is Python's, in one place, so the Matrix client and the spool reader do
//! not each carry a copy. [`push_escaped`] is how `json.dumps` writes a string, for the programs
//! that write a file or a line the Python side reads back.

use serde_json::Value;

/// Python's truth value of a JSON value: `null`, `false`, zero (`0`, `0.0`, `-0.0`), the empty
/// string, the empty array and the empty object are false; everything else is true.
pub fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_none_or(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Append `text` to `out` as a JSON string body (no quotes), as `json.dumps` with its defaults.
pub fn push_escaped(out: &mut String, text: &str) {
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

#[cfg(test)]
mod tests {
    use super::{push_escaped, truthy};

    fn of(json: &str) -> bool {
        truthy(&serde_json::from_str(json).expect("json"))
    }

    #[test]
    fn a_table_of_values_as_python_reads_them() {
        for (json, want) in [
            ("null", false),
            ("false", false),
            ("true", true),
            ("0", false),
            ("-0", false),
            ("0.0", false),
            ("-0.0", false),
            ("0e5", false),
            ("1", true),
            ("-1", true),
            ("0.5", true),
            ("1e-320", true),
            ("18446744073709551615", true),
            ("-9223372036854775808", true),
            (r#""""#, false),
            (r#"" ""#, true),
            (r#""0""#, true),
            (r#""false""#, true),
            ("[]", false),
            ("[0]", true),
            ("[[]]", true),
            ("{}", false),
            (r#"{"a":null}"#, true),
        ] {
            assert_eq!(of(json), want, "{json}");
        }
    }

    #[test]
    fn a_string_is_escaped_as_json_dumps_does() {
        for (text, want) in [
            ("plain", "plain"),
            ("a\"b\\c", "a\\\"b\\\\c"),
            ("\n\r\t\u{8}\u{c}", "\\n\\r\\t\\b\\f"),
            ("\u{1}\u{7f}", "\\u0001\\u007f"),
            ("caf\u{e9} \u{1f600}", "caf\\u00e9 \\ud83d\\ude00"),
        ] {
            let mut out = String::new();
            push_escaped(&mut out, text);
            assert_eq!(out, want, "{text:?}");
        }
    }
}
