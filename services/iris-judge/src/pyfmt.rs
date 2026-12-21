//! Text as the Python judge writes it: `json.dumps`, `OSError` messages, `%g`, and writing to
//! the two output streams.

use std::fmt::Write as _;
use std::io::{self, Write};
use std::path::Path;

/// `text` as a quoted JSON string with `ensure_ascii=True`, the default of `json.dumps`.
pub fn ascii_string(text: &str) -> String {
    let mut out = String::from('"');
    iris_core::text::push_json_escaped(&mut out, text);
    out.push('"');
    out
}

/// `text` as a quoted JSON string with `ensure_ascii=False`.
pub fn utf8_string(text: &str) -> String {
    let mut out = String::from('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if c < ' ' => {
                let _ = write!(out, "\\u{:04x}", u32::from(c));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// What the system says about an I/O error, without the "(os error N)" Rust adds, and N.
pub fn errno_text(error: &io::Error) -> String {
    let full = error.to_string();
    match error.raw_os_error() {
        Some(code) => {
            let tail = format!(" (os error {code})");
            format!("[Errno {code}] {}", full.trim_end_matches(&tail))
        }
        None => full,
    }
}

/// `str()` of the `OSError` Python raises for `error` on `path`.
pub fn os_error(error: &io::Error, path: &Path) -> String {
    format!(
        "{}: {}",
        errno_text(error),
        iris_core::text::py_repr(&path.to_string_lossy())
    )
}

/// `format(value, "g")`: six significant digits, trailing zeros dropped, an exponent below
/// 1e-4 and from 1e6 on.
pub fn general(value: f64) -> String {
    if value == 0.0 || !value.is_finite() {
        return format!("{value}");
    }
    let sci = format!("{value:.5e}");
    let (mantissa, exponent) = sci.split_once('e').unwrap_or((sci.as_str(), "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    if !(-4..6).contains(&exponent) {
        let sign = if exponent < 0 { '-' } else { '+' };
        return format!("{}e{sign}{:02}", strip_zeros(mantissa), exponent.abs());
    }
    let places = usize::try_from(5 - exponent).unwrap_or(0);
    strip_zeros(&format!("{value:.places$}")).to_string()
}

fn strip_zeros(text: &str) -> &str {
    if text.contains('.') {
        text.trim_end_matches('0').trim_end_matches('.')
    } else {
        text
    }
}

/// One line on stdout, flushed: the journal.
pub fn say(text: &str) {
    iris_core::log::line(text);
}

/// One line on stderr. A closed stream must not stop the daemon.
pub fn complain(text: &str) {
    let _ = writeln!(io::stderr().lock(), "{text}");
}

/// A warning under the program's name.
pub fn warn(message: &str) {
    complain(&format!("iris-judge: {message}"));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strings_are_dumped_both_ways() {
        let text = "a\"b\\c\né\u{1}\u{1f600}";
        assert_eq!(ascii_string(text), r#""a\"b\\c\n\u00e9\u0001\ud83d\ude00""#);
        assert_eq!(utf8_string(text), "\"a\\\"b\\\\c\\né\\u0001\u{1f600}\"");
    }

    #[test]
    fn general_is_pythons_g() {
        for (value, want) in [
            (60.0, "60"),
            (30.5, "30.5"),
            (0.0001, "0.0001"),
            (0.00001, "1e-05"),
            (1_000_000.0, "1e+06"),
            (123_456.0, "123456"),
            (2.0 / 3.0, "0.666667"),
        ] {
            assert_eq!(general(value), want);
        }
    }

    #[test]
    fn an_os_error_reads_as_pythons() {
        let error = io::Error::from_raw_os_error(libc::ENOENT);
        assert_eq!(
            os_error(&error, Path::new("/x/y")),
            "[Errno 2] No such file or directory: '/x/y'"
        );
    }
}
