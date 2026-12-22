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
//! - [`py_repr`] is Python's `repr()` of a string, with every character `str.isprintable` refuses
//!   escaped as Python escapes it.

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

/// Whether Python's `str.isprintable()` is false for `c`: the Unicode categories Cc, Cf, Co, Zl,
/// Zp and Zs (a plain space is printable). Unassigned code points (Cn) are not listed: the table
/// would depend on the Unicode version, and only the noncharacters are named.
fn is_unprintable(c: char) -> bool {
    const RANGES: &[(u32, u32)] = &[
        (0x00, 0x1f),
        (0x7f, 0xa0),
        (0xad, 0xad),
        (0x600, 0x605),
        (0x61c, 0x61c),
        (0x6dd, 0x6dd),
        (0x70f, 0x70f),
        (0x890, 0x891),
        (0x8e2, 0x8e2),
        (0x1680, 0x1680),
        (0x180e, 0x180e),
        (0x2000, 0x200f),
        (0x2028, 0x202f),
        (0x205f, 0x2064),
        (0x2066, 0x206f),
        (0x3000, 0x3000),
        (0xe000, 0xf8ff),
        (0xfdd0, 0xfdef),
        (0xfeff, 0xfeff),
        (0xfff9, 0xfffb),
        (0xfffe, 0xffff),
        (0x110bd, 0x110bd),
        (0x110cd, 0x110cd),
        (0x13430, 0x1343f),
        (0x1bca0, 0x1bca3),
        (0x1d173, 0x1d17a),
        (0xe0001, 0xe0001),
        (0xe0020, 0xe007f),
        (0xf0000, 0x10ffff),
    ];
    let n = u32::from(c);
    RANGES.iter().any(|&(low, high)| (low..=high).contains(&n))
        || (n > 0xffff && matches!(n & 0xffff, 0xfffe | 0xffff))
}

/// Python's `repr()` of a string: single quotes unless the text holds a `'` and no `"`; a
/// backslash escape for the quote, the backslash, `\n`, `\r` and `\t`; every other character
/// `str.isprintable` refuses as `\xNN`, `\uNNNN` or `\UNNNNNNNN` by its size.
pub fn py_repr(text: &str) -> String {
    use std::fmt::Write;
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if is_unprintable(c) => {
                let n = u32::from(c);
                let _ = match n {
                    0..=0xff => write!(out, "\\x{n:02x}"),
                    0x100..=0xffff => write!(out, "\\u{n:04x}"),
                    _ => write!(out, "\\U{n:08x}"),
                };
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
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

/// Lower case, hyphens and underscores as spaces, runs of white space as one.
pub fn norm_words(text: &str) -> String {
    text.to_lowercase()
        .split(|c: char| is_space(c) || c == '-' || c == '_')
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

/// Python's `int(text)` for an environment value, or `None` when Python would raise: white space
/// is stripped, one sign is allowed, and an underscore between two digits is ignored. A number
/// too large for 64 bits is the largest one.
pub fn python_int(text: &str) -> Option<i64> {
    let text = trim(text);
    let (negative, digits) = match (text.strip_prefix('-'), text.strip_prefix('+')) {
        (Some(rest), _) => (true, rest),
        (None, Some(rest)) => (false, rest),
        (None, None) => (false, text),
    };
    let bytes = digits.as_bytes();
    let (Some(first), Some(last)) = (bytes.first(), bytes.last()) else {
        return None;
    };
    if !first.is_ascii_digit() || !last.is_ascii_digit() {
        return None;
    }
    let mut value: i64 = 0;
    let mut previous_underscore = false;
    for &b in bytes {
        match b {
            b'0'..=b'9' => {
                previous_underscore = false;
                value = value.saturating_mul(10).saturating_add(i64::from(b - b'0'));
            }
            b'_' if !previous_underscore => previous_underscore = true,
            _ => return None,
        }
    }
    Some(if negative { -value } else { value })
}

#[cfg(test)]
mod tests {
    use super::{clip, is_space, lines, push_json_escaped, py_repr, python_int, squash, trim};

    #[test]
    fn one_line_and_a_limit_count_characters() {
        assert_eq!(squash(" a\n b\t\tc "), "a b c");
        assert_eq!(clip("h\u{e9}llo", 2), "h\u{e9}");
        assert_eq!(clip("hi", 5), "hi");
        assert_eq!(clip("hi", 0), "");
    }

    #[test]
    fn whole_numbers_are_read_as_python_reads_them() {
        assert_eq!(python_int(" +1_000 "), Some(1000));
        assert_eq!(python_int("-7"), Some(-7));
        assert_eq!(python_int("99999999999999999999"), Some(i64::MAX));
        for bad in ["", "_1", "1_", "1__0", "1.5", "+ 1"] {
            assert_eq!(python_int(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn repr_is_pythons() {
        for (text, want) in [
            ("x", "'x'"),
            ("it's", "\"it's\""),
            ("a\"b'c", "'a\"b\\'c'"),
            ("a\\b\n\t\r", "'a\\\\b\\n\\t\\r'"),
            ("\u{1}\u{7f}", "'\\x01\\x7f'"),
            ("caf\u{e9}", "'caf\u{e9}'"),
            ("a\u{a0}b", "'a\\xa0b'"),
            ("\u{ad}", "'\\xad'"),
            (
                "\u{200b}\u{2028}\u{3000}\u{feff}",
                "'\\u200b\\u2028\\u3000\\ufeff'",
            ),
            ("\u{e000}\u{e0001}", "'\\ue000\\U000e0001'"),
            ("\u{1f600}\u{4e2d}", "'\u{1f600}\u{4e2d}'"),
        ] {
            assert_eq!(py_repr(text), want, "{text:?}");
        }
    }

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
