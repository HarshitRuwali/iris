//! The text rules the Rust programs share with the Python ones, so one file or message reads
//! the same on both sides.
//!
//! - [`is_space`] and [`trim`] are Python's `str.isspace` and `str.strip()`: the Unicode
//!   `White_Space` characters plus the four ASCII separators U+001C to U+001F, which Python
//!   counts as white space and Rust does not.
//! - [`lines`] is Python's `str.splitlines()`: it ends a line at `\n`, `\r\n`, `\r`, VT, FF,
//!   the separators U+001C to U+001E, NEL (U+0085), U+2028 and U+2029, and gives no empty
//!   last line for a text that ends with a line ending. Rust's `str::lines` would end a line
//!   at `\n` and `\r\n` only.
//! - [`push_json_escaped`] is the body of a string as `json.dumps` writes it with its defaults:
//!   ASCII only, every other character as `\uXXXX` (a surrogate pair above the basic plane).

/// Whether Python's `str.isspace()` is true for `c`.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `text` without the white space at both ends, as Python's `str.strip()`.
pub fn trim(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// Whether `c` ends a line for Python's `str.splitlines()`.
fn ends_line(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\u{b}'
            | '\u{c}'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

/// The lines of `text`, without their line endings, as Python's `str.splitlines()`.
pub fn lines(text: &str) -> Vec<&str> {
    let mut found = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((at, c)) = chars.next() {
        if !ends_line(c) {
            continue;
        }
        found.push(text.get(start..at).unwrap_or_default());
        start = at + c.len_utf8();
        if c == '\r' && chars.next_if(|&(_, next)| next == '\n').is_some() {
            start += 1;
        }
    }
    if let Some(rest) = text.get(start..).filter(|rest| !rest.is_empty()) {
        found.push(rest);
    }
    found
}

/// Append `text` to `out` as a JSON string body (no quotes), as `json.dumps` with its defaults:
/// the quote, the backslash and the control characters with a short escape (`\n`, `\t` and so on)
/// are escaped, every character outside the printable ASCII range as `\uXXXX`.
pub fn push_json_escaped(out: &mut String, text: &str) {
    use std::fmt::Write;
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
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{is_space, lines, push_json_escaped, trim};

    #[test]
    fn json_text_is_escaped_as_python_does() {
        let mut out = String::new();
        push_json_escaped(
            &mut out,
            "a\"b\\c\n\t\u{8}\u{c}\u{1}\u{7f}w\u{e4}\u{1f600}~ ",
        );
        assert_eq!(
            out,
            "a\\\"b\\\\c\\n\\t\\b\\f\\u0001\\u007fw\\u00e4\\ud83d\\ude00~ "
        );
    }

    #[test]
    fn white_space_is_the_set_python_strips() {
        for c in [
            ' ', '\t', '\n', '\u{b}', '\u{c}', '\r', '\u{1c}', '\u{1f}', '\u{85}', '\u{a0}',
            '\u{2003}', '\u{3000}',
        ] {
            assert!(is_space(c), "{c:?} is white space in Python");
        }
        for c in ['a', '0', '=', '"', '\u{200b}', '\u{180e}', '\u{e000}'] {
            assert!(!is_space(c), "{c:?} is not white space in Python");
        }
        assert_eq!(trim("\u{1c} \t x y \u{a0}\n"), "x y");
        assert_eq!(trim("  \u{1f} "), "");
    }

    #[test]
    fn lines_split_where_python_splits() {
        assert_eq!(lines("a\nb"), ["a", "b"]);
        assert_eq!(lines("a\r\nb\r\n"), ["a", "b"]);
        assert_eq!(lines("a\rb"), ["a", "b"]);
        assert_eq!(
            lines("a\u{b}b\u{c}c\u{1c}d\u{1d}e\u{1e}f\u{85}g\u{2028}h\u{2029}i"),
            ["a", "b", "c", "d", "e", "f", "g", "h", "i"]
        );
        assert_eq!(lines("a\n\nb"), ["a", "", "b"]);
        assert_eq!(lines("\n"), [""]);
        assert_eq!(lines("a\n\r"), ["a", ""]);
        assert_eq!(lines(""), Vec::<&str>::new());
        assert_eq!(lines("no ending"), ["no ending"]);
        // U+001F is white space but does not end a line
        assert_eq!(lines("a\u{1f}b"), ["a\u{1f}b"]);
    }
}
