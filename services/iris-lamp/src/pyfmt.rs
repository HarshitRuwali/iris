//! Python's text formats, so a message, a reply and a state file read exactly as the Python
//! program wrote them: `repr()` of a string, `json.dumps` with its default `ensure_ascii`,
//! `str.isdigit` on a command word, a number of seconds as `f"{seconds}"`, and the name of an
//! OS error class.

use iris_core::text::push_json_escaped;
use std::fmt::Write;
use std::io;
use std::time::Duration;

/// Python's `repr()` of a string: single quotes unless the text holds a `'` and no `"`.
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
            c if c.is_control() => {
                let n = c as u32;
                let _ = match n {
                    0..=0xff => write!(out, "\\x{n:02x}"),
                    _ => write!(out, "\\u{n:04x}"),
                };
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

/// A JSON string as `json.dumps` writes it: ASCII only, `\uXXXX` for everything else.
pub fn json_string(text: &str) -> String {
    let mut out = String::from('"');
    push_json_escaped(&mut out, text);
    out.push('"');
    out
}

/// Whether `word` is made of ASCII digits only (and is not empty), as `str.isdigit` is for the
/// digits a person types.
pub fn is_digits(word: &str) -> bool {
    !word.is_empty() && word.bytes().all(|b| b.is_ascii_digit())
}

/// The value of a run of ASCII digits, saturating: the callers clamp it to a small range.
pub fn digits_value(word: &str) -> i64 {
    word.bytes().fold(0i64, |n, b| {
        n.saturating_mul(10).saturating_add(i64::from(b - b'0'))
    })
}

/// A number of seconds as Python prints a whole number or a short float (`45`, `0.5`).
pub fn secs(d: Duration) -> String {
    let s = d.as_secs_f64();
    if s.fract() == 0.0 {
        format!("{}", d.as_secs())
    } else {
        format!("{s}")
    }
}

/// The text of an OS error as Python's `strerror` has it, without Rust's ` (os error N)`.
pub fn strerror(e: &io::Error) -> String {
    let text = e.to_string();
    match text.rfind(" (os error ") {
        Some(at) => text[..at].to_string(),
        None => text,
    }
}

/// The name of the Python exception class an OS error would have been.
pub fn os_error_name(e: &io::Error) -> &'static str {
    match e.kind() {
        io::ErrorKind::PermissionDenied => "PermissionError",
        io::ErrorKind::NotFound => "FileNotFoundError",
        io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => "TimeoutError",
        io::ErrorKind::BrokenPipe => "BrokenPipeError",
        io::ErrorKind::ConnectionRefused => "ConnectionRefusedError",
        _ if e.raw_os_error() == Some(libc::EISDIR) => "IsADirectoryError",
        _ => "OSError",
    }
}
