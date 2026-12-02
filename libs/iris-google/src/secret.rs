//! A value that must never be printed, and the helpers that keep one out of text.
//!
//! `iris_core::envfile::Secret` has no public constructor (it only holds values read from an env
//! file), so this crate has its own with the same promises: `Debug` shows `Secret(<redacted>)`,
//! there is no `Display`, and [`Secret::expose`] is the only way to the text, so reading one is
//! always a deliberate act.

use std::fmt;

/// A token, a code, a client secret or a PKCE verifier.
#[derive(Clone)]
pub struct Secret(String);

impl Secret {
    /// Hold `value`.
    pub fn new(value: impl Into<String>) -> Secret {
        Secret(value.into())
    }

    /// The value itself.
    pub fn expose(&self) -> &str {
        &self.0
    }

    /// Whether the value is empty.
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Secret(<redacted>)")
    }
}

/// Whether two strings are equal, taking the same time whatever the first difference is (for
/// the OAuth `state`).
pub fn ct_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |diff, (x, y)| diff | (x ^ y)) == 0
}

/// The shortest secret [`scrub`] removes: shorter strings would also match ordinary words.
const MIN_SCRUBBED: usize = 6;

/// `text` with every occurrence of each of `secrets` replaced by `<redacted>`.
pub fn scrub(text: &str, secrets: &[&str]) -> String {
    let mut out = text.to_owned();
    for secret in secrets {
        if secret.len() >= MIN_SCRUBBED {
            out = out.replace(secret, "<redacted>");
        }
    }
    out
}

/// Text from a server, fit to put in an error: control characters become spaces and the length
/// is cut to `max` characters.
pub fn clean(text: &str, max: usize) -> String {
    let mut out: String = text
        .chars()
        .take(max)
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    if text.chars().count() > max {
        out.push_str("...");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{clean, ct_eq, scrub, Secret};

    #[test]
    fn a_secret_prints_as_redacted() {
        let secret = Secret::new("hunter2-hunter2");
        assert_eq!(format!("{secret:?}"), "Secret(<redacted>)");
        assert_eq!(secret.expose(), "hunter2-hunter2");
        assert!(!secret.is_empty());
    }

    #[test]
    fn constant_time_equality_agrees_with_equality() {
        assert!(ct_eq("abc", "abc"));
        assert!(!ct_eq("abc", "abd"));
        assert!(!ct_eq("abc", "abcd"));
        assert!(ct_eq("", ""));
    }

    #[test]
    fn scrub_removes_long_secrets_and_leaves_short_ones() {
        let text = "bad token tok-123456 and code 12";
        assert_eq!(
            scrub(text, &["tok-123456", "12"]),
            "bad token <redacted> and code 12"
        );
    }

    #[test]
    fn clean_cuts_and_flattens_server_text() {
        assert_eq!(clean("a\nb\tc", 10), "a b c");
        assert_eq!(clean("abcdef", 3), "abc...");
    }
}
