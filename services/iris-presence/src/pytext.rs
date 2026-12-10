//! Python's text conventions for the places the output shows them: `repr` of a string in an
//! error message, and `int()` of a command-line word.

use iris_core::text::trim;

/// Python's `repr(text)`: single quotes unless the text holds a single quote and no double
/// quote, backslash escapes for the quote, backslash, line ends and tab, `\xNN` for other
/// control characters.
pub fn repr(text: &str) -> String {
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
            c if c.is_control() => out.push_str(&format!("\\x{:02x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// Python's `int(text)` for a whole number: surrounding white space, a sign, digits with a
/// single underscore allowed between two digits. `None` where Python raises.
pub fn int(text: &str) -> Option<i64> {
    let text = trim(text);
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let chars: Vec<char> = digits.chars().collect();
    let between = |i: usize| {
        i > 0 && chars[i - 1].is_ascii_digit() && chars.get(i + 1).is_some_and(char::is_ascii_digit)
    };
    let shaped = !chars.is_empty()
        && chars
            .iter()
            .enumerate()
            .all(|(i, c)| c.is_ascii_digit() || (*c == '_' && between(i)));
    if !shaped {
        return None;
    }
    let cleaned: String = text.chars().filter(|c| *c != '_').collect();
    cleaned.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::{int, repr};

    #[test]
    fn repr_is_pythons() {
        for (text, want) in [
            ("x", "'x'"),
            ("it's", "\"it's\""),
            ("a\"b'c", "'a\"b\\'c'"),
            ("a\\b\n\t", "'a\\\\b\\n\\t'"),
            ("\u{1}", "'\\x01'"),
            ("caf\u{e9}", "'caf\u{e9}'"),
        ] {
            assert_eq!(repr(text), want, "{text:?}");
        }
    }

    #[test]
    fn int_is_pythons_for_whole_numbers() {
        let good = [("7", 7), (" +7 ", 7), ("-1", -1), ("1_0", 10), ("007", 7)];
        for (text, want) in good {
            assert_eq!(int(text), Some(want), "{text:?}");
        }
        for bad in ["", "x", "1_", "_1", "1__0", "1.5", "+", "--1", "1 2"] {
            assert_eq!(int(bad), None, "{bad:?}");
        }
    }
}
