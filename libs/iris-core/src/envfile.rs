//! The `KEY=value` file the Python programs read secrets and settings from (`~/.hermes/.env`,
//! `~/.config/iris/env`), parsed so that a Rust program and a Python one read the same value.
//!
//! The Python programs each carry their own loader (the relay's `env_value`, the background
//! helper's `_load_settings`, the voice notes room script's `load_env`). [`EnvFile::parse`]
//! applies the rules they have in common, and where they differ it takes the more tolerant
//! reading for what is accepted and the relay's reading for duplicates. The rules:
//!
//! 1. The text is split into lines the way Python's `str.splitlines()` does ([`crate::text::lines`]):
//!    `\n`, `\r\n` and a lone `\r` end a line, and so do VT, FF, U+001C to U+001E, U+0085,
//!    U+2028 and U+2029.
//! 2. A line with no `=` is skipped. So is a line whose text before the first `=` is, once
//!    trimmed, empty or starting with `#` (a comment such as `# KEY=value` has an `=`).
//! 3. The key is the text before the first `=`, trimmed. One leading `export ` (the word and
//!    one space) is removed, and the key is trimmed again; `export\tKEY` is therefore a key
//!    named `export\tKEY`, as in the Python loaders. No key syntax is checked.
//! 4. The value is the text after the first `=` (so `A=b=c` is `b=c`), trimmed, and then every
//!    leading and trailing `"` and `'` is removed, however many there are and whether or not
//!    they pair up: `"'x'"` and `"x` both give `x`, `it's` stays, and `x'` gives `x`. That is
//!    what `strip("\"'")` does; there are no escapes, no variable expansion and no multi-line
//!    values, and a value that must begin or end with a quote cannot be written. A `#` after a
//!    value is part of it (`K=v # c` is `v # c`).
//! 5. When a key appears more than once, [`EnvFile::get`] gives the first. The relay and the
//!    background helper behave this way; `systemd` and the voice notes room script take the
//!    last, so a file that repeats a key reads differently there.
//! 6. [`EnvFile::read`] decodes the file as UTF-8 and replaces invalid bytes (the background
//!    helper's `errors="replace"`) rather than failing.
//!
//! Trimming is Python's ([`crate::text::trim`]). Values are secrets: they are held in a
//! [`Secret`], whose `Debug` never prints the value and which has no `Display`, and no error
//! of this module contains one.

use crate::text;
use std::fmt;
use std::io;
use std::path::{Path, PathBuf};

/// A value from an env file. It prints as `Secret(<redacted>)`; [`Secret::expose`] is the only
/// way to the text, so reading one is always a deliberate act.
#[derive(Clone)]
pub struct Secret(String);

impl Secret {
    /// The value itself.
    pub fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Secret(<redacted>)")
    }
}

/// The settings of one env file, in file order.
///
/// `Debug` lists the keys and never a value.
#[derive(Clone, Default)]
pub struct EnvFile {
    entries: Vec<(String, Secret)>,
}

impl fmt::Debug for EnvFile {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("EnvFile")
            .field("keys", &self.keys().collect::<Vec<_>>())
            .finish()
    }
}

/// An env file that could not be read. It names the file and what the file system said, never
/// anything the file held.
#[derive(Debug)]
pub struct ReadError {
    path: PathBuf,
    source: io::Error,
}

impl ReadError {
    /// The file that could not be read.
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// What the file system said.
    pub fn kind(&self) -> io::ErrorKind {
        self.source.kind()
    }
}

impl fmt::Display for ReadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "cannot read {}: {}", self.path.display(), self.source)
    }
}

impl std::error::Error for ReadError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.source)
    }
}

/// `(key, value)` of one line, or `None` when the line sets nothing (rules 2 to 4).
fn parse_line(line: &str) -> Option<(&str, &str)> {
    let (head, tail) = line.split_once('=')?;
    let key = text::trim(head);
    if key.is_empty() || key.starts_with('#') {
        return None;
    }
    let key = text::trim(key.strip_prefix("export ").unwrap_or(key));
    let value = text::trim(tail).trim_matches(['"', '\'']);
    (!key.is_empty()).then_some((key, value))
}

impl EnvFile {
    /// The settings in `text` (rules 1 to 4); nothing in it makes this fail.
    pub fn parse(text: &str) -> EnvFile {
        let entries = text::lines(text)
            .into_iter()
            .filter_map(parse_line)
            .map(|(key, value)| (key.to_owned(), Secret(value.to_owned())))
            .collect();
        EnvFile { entries }
    }

    /// The settings in the file `path` (rule 6).
    pub fn read(path: &Path) -> Result<EnvFile, ReadError> {
        let bytes = std::fs::read(path).map_err(|source| ReadError {
            path: path.to_owned(),
            source,
        })?;
        Ok(EnvFile::parse(&String::from_utf8_lossy(&bytes)))
    }

    /// The value of `key`; the first one when the file repeats it (rule 5).
    pub fn get(&self, key: &str) -> Option<&Secret> {
        self.entries.iter().find(|(k, _)| k == key).map(|(_, v)| v)
    }

    /// The keys, in file order, a repeated one each time.
    pub fn keys(&self) -> impl Iterator<Item = &str> {
        self.entries.iter().map(|(k, _)| k.as_str())
    }
}

/// The process environment as text (bytes that are not UTF-8 are replaced).
pub fn process_env() -> std::collections::HashMap<String, String> {
    std::env::vars_os()
        .map(|(k, v)| {
            (
                k.to_string_lossy().into_owned(),
                v.to_string_lossy().into_owned(),
            )
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::EnvFile;
    use crate::scratch::Scratch;

    /// The value of `K` in a one-line file, `None` when the line sets nothing.
    fn value(line: &str) -> Option<String> {
        EnvFile::parse(line).get("K").map(|s| s.expose().to_owned())
    }

    /// Each row is a line and the value Python's background-helper loader gives `K` for it
    /// (`partition`, `removeprefix("export ")`, `strip().strip("\"'")`), checked by running
    /// that code. The relay's loader gives the same for every row that starts with `K=`.
    #[test]
    fn a_line_reads_as_the_python_loaders_read_it() {
        let rows: &[(&str, Option<&str>)] = &[
            ("K=v", Some("v")),
            ("K=  v  ", Some("v")),
            ("K=\"v\"", Some("v")),
            ("K='v'", Some("v")),
            ("K=\"'v'\"", Some("v")),
            ("K=\"abc", Some("abc")),
            ("K=abc'", Some("abc")),
            ("K=a'b", Some("a'b")),
            ("K=\"\"", Some("")),
            ("K=", Some("")),
            ("K= ", Some("")),
            ("K=a=b=c", Some("a=b=c")),
            ("K=bar # not a comment", Some("bar # not a comment")),
            ("K=\"a b\"", Some("a b")),
            ("K=it's", Some("it's")),
            ("K='it's'", Some("it's")),
            ("K=\"a\"b\"", Some("a\"b")),
            ("K=a\u{a0}", Some("a")),
            ("K=\u{3000}v\u{3000}", Some("v")),
            ("K=\u{1f}v\u{1f}", Some("v")),
            ("K=v\r", Some("v")),
        ];
        for (line, want) in rows {
            assert_eq!(value(line).as_deref(), *want, "{line:?}");
        }
    }

    #[test]
    fn the_key_is_trimmed_and_may_carry_export() {
        let rows: &[(&str, Option<&str>)] = &[
            (" K=v", Some("v")),
            ("K =v", Some("v")),
            ("K = v", Some("v")),
            ("export K=v", Some("v")),
            ("export  K=v", Some("v")),
            ("  export K=v", Some("v")),
            // only the word and a space count: a tab, or no separator, makes another key
            ("export\tK=v", None),
            ("exportK=v", None),
        ];
        for (line, want) in rows {
            assert_eq!(value(line).as_deref(), *want, "{line:?}");
        }
        let odd = EnvFile::parse("export\tK=v");
        assert_eq!(odd.keys().collect::<Vec<_>>(), ["export\tK"]);
    }

    #[test]
    fn comments_blank_lines_and_malformed_lines_set_nothing() {
        for line in [
            "# K=v", "  # K=v", "#K=v", "", "   ", "K", "export K", "=v", " =v",
        ] {
            assert_eq!(value(line), None, "{line:?}");
            assert_eq!(EnvFile::parse(line).keys().count(), 0, "{line:?}");
        }
    }

    #[test]
    fn a_file_is_read_line_by_line_with_python_line_ends() {
        let text = "# settings\n\nA=1\r\nB=2\rC=3\u{b}D=4\u{2028}E=5\n  \nnot a setting\nF=6";
        let file = EnvFile::parse(text);
        assert_eq!(
            file.keys().collect::<Vec<_>>(),
            ["A", "B", "C", "D", "E", "F"]
        );
        assert_eq!(file.get("C").map(|s| s.expose()), Some("3"));
        // U+001C ends a line, so the part after it is a line of its own
        let split = EnvFile::parse("K=\u{1c}\u{1c}v");
        assert_eq!(split.get("K").map(|s| s.expose()), Some(""));
    }

    #[test]
    fn the_first_of_a_repeated_key_wins() {
        let file = EnvFile::parse("K=1\nK=2\n");
        assert_eq!(file.get("K").map(|s| s.expose()), Some("1"));
        assert_eq!(file.keys().collect::<Vec<_>>(), ["K", "K"]);
        assert!(file.get("missing").is_none());
    }

    #[test]
    fn no_input_makes_the_parser_panic() {
        for text in [
            "\u{0}=\u{0}",
            "=",
            "==",
            "\"\"\"",
            "export ",
            "K=\u{ffff}\u{1f600}",
            "\r\r\r",
            "K=\"'\"'\"'",
        ] {
            let _ = EnvFile::parse(text);
        }
        assert_eq!(value("K=\"'\"'\"'"), Some(String::new()));
    }

    #[test]
    fn a_value_never_appears_in_debug_output_or_an_error() {
        let file = EnvFile::parse("API_SERVER_KEY=hunter2-secret\nOTHER=\"also-secret\"\n");
        let shown = format!("{file:?} {:?}", file.get("API_SERVER_KEY"));
        assert!(
            shown.contains("API_SERVER_KEY") && shown.contains("<redacted>"),
            "{shown}"
        );
        assert!(
            !shown.contains("hunter2") && !shown.contains("also-secret"),
            "{shown}"
        );
    }

    #[test]
    fn a_file_with_invalid_utf8_is_read_with_replacement_characters() {
        let dir = Scratch::new("envfile-lossy").unwrap();
        let path = dir.join("env");
        std::fs::write(&path, b"A=ok\nB=a\xffb\nC=\xff\n").unwrap();
        let file = EnvFile::read(&path).unwrap();
        assert_eq!(file.get("A").map(|s| s.expose()), Some("ok"));
        assert_eq!(file.get("B").map(|s| s.expose()), Some("a\u{fffd}b"));
        assert_eq!(file.get("C").map(|s| s.expose()), Some("\u{fffd}"));
    }

    #[test]
    fn a_missing_file_is_an_error_that_names_the_file_and_nothing_else() {
        let dir = Scratch::new("envfile-missing").unwrap();
        let path = dir.join("absent.env");
        let error = EnvFile::read(&path).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::NotFound);
        assert_eq!(error.path(), path);
        assert!(
            error
                .to_string()
                .starts_with(&format!("cannot read {}", path.display())),
            "{error}"
        );
        // a directory is not a file either, and its error is still only the file system's
        let error = EnvFile::read(dir.path()).unwrap_err();
        assert!(error.to_string().starts_with("cannot read "), "{error}");
    }
}
