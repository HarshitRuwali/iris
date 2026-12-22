//! What may be spoken or posted to the personal room, and what may not (`scope.py`).

use crate::guard::py_alnum;
use crate::{warn, Error, Result};
use iris_core::paths::{self, Env};
use iris_core::text::{lines, trim};
use std::cell::Cell;
use std::io;
use std::path::PathBuf;

pub const PERSONAL: &str = "personal";
pub const WORK: &str = "work";
pub const SCOPES: [&str; 2] = [PERSONAL, WORK];
const DEFAULT_TERMS_FILE: &str = "~/.local/share/iris/context/work-terms.json";
const MIN_TERM: usize = 5;
const HEADER_FRILLS: [char; 7] = [' ', '\t', '\r', '\n', '\'', '"', '`'];

/// The scope as the constant of its name.
pub fn check(scope: &str) -> Result<&'static str> {
    SCOPES.into_iter().find(|s| *s == scope).ok_or(Error::Scope)
}

pub use iris_core::text::norm_words as normalise;

/// True when a line of `text` is a route header whose first word is `work`.
pub fn header_is_work(text: &str) -> bool {
    lines(text).into_iter().any(|line| {
        line.trim_start_matches(HEADER_FRILLS)
            .strip_prefix("=>")
            .is_some_and(|rest| {
                let word: String = rest
                    .trim_start_matches(HEADER_FRILLS)
                    .chars()
                    .take_while(|&c| py_alnum(c))
                    .collect();
                word.to_lowercase() == WORK
            })
    })
}

/// The work terms of the owner's site file and of the generated file, read when asked.
pub struct WorkSignals {
    env: Env,
    warned: Cell<bool>,
}

impl WorkSignals {
    pub fn new(env: Env) -> WorkSignals {
        WorkSignals {
            env,
            warned: Cell::new(false),
        }
    }

    fn path(&self, name: &str, default: &str) -> Option<PathBuf> {
        let raw = self
            .env
            .get(name)
            .map_or_else(|| default.into(), |v| v.to_os_string());
        paths::expand_home(&raw, &self.env).ok()
    }

    fn listed(&self) -> Vec<String> {
        let data = self
            .path("IRIS_WORK_TERMS_FILE", DEFAULT_TERMS_FILE)
            .and_then(|p| std::fs::read_to_string(p).ok())
            .and_then(|t| iris_pyjson::py::loads(&t));
        let Some(iris_pyjson::py::Py::List(terms)) = data.as_ref().and_then(|d| d.get("terms"))
        else {
            return Vec::new();
        };
        terms
            .iter()
            .filter_map(|t| t.as_str().map(normalise))
            .filter(|t| t.chars().count() >= MIN_TERM)
            .collect()
    }

    fn site(&self) -> Vec<String> {
        let path = if self.env.get("IRIS_SITE_WORK_TERMS").is_some() {
            self.path("IRIS_SITE_WORK_TERMS", "")
        } else {
            let config = self
                .env
                .get("XDG_CONFIG_HOME")
                .map_or_else(|| "~/.config".into(), |v| v.to_os_string());
            paths::expand_home(&config, &self.env)
                .ok()
                .map(|c| c.join("iris/work-terms"))
        };
        let text = match path.map(std::fs::read_to_string) {
            Some(Ok(text)) => text,
            Some(Err(e)) if e.kind() != io::ErrorKind::NotFound => {
                if !self.warned.replace(true) {
                    warn("site work terms file unreadable: treated as missing");
                }
                return Vec::new();
            }
            _ => return Vec::new(),
        };
        lines(&text)
            .into_iter()
            .map(trim)
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
            .map(normalise)
            .filter(|t| !t.is_empty())
            .collect()
    }

    /// True when any text has a work header or holds a work term.
    pub fn is_work(&self, texts: &[&str]) -> bool {
        let mut terms = self.site();
        terms.extend(self.listed());
        texts.iter().any(|text| {
            header_is_work(text) || {
                let flat = normalise(text);
                terms.iter().any(|t| flat.contains(t.as_str()))
            }
        })
    }

    /// `work` when asked for or when a signal matches, else the requested scope.
    pub fn resolve(&self, requested: &str, texts: &[&str]) -> Result<&'static str> {
        let requested = check(requested)?;
        Ok(if self.is_work(texts) { WORK } else { requested })
    }
}

#[cfg(test)]
mod tests {
    use super::{header_is_work, WorkSignals};
    use iris_core::paths::Env;
    use iris_core::scratch::Scratch;

    #[test]
    fn a_work_header_in_any_quoting_and_only_the_word_work() {
        assert!(header_is_work("hi\n `=> Work.` done"));
        assert!(header_is_work("=> workी"));
        assert!(!header_is_work("=> worker"));
        assert!(!header_is_work("work"));
    }

    #[test]
    fn terms_of_both_files_match_as_substrings() {
        let dir = Scratch::new("memory-scope").unwrap();
        std::fs::write(dir.join("site"), "Acme\n#x\n").unwrap();
        std::fs::write(dir.join("t.json"), r#"{"terms": ["big_gadget", "ab"]}"#).unwrap();
        let signals = WorkSignals::new(Env::from_pairs(
            [
                ("IRIS_SITE_WORK_TERMS", dir.join("site")),
                ("IRIS_WORK_TERMS_FILE", dir.join("t.json")),
            ],
            None,
        ));
        assert!(signals.is_work(&["the acmeco build"]));
        assert!(signals.is_work(&["a Big-Gadget"]));
        assert!(!signals.is_work(&["ab"]));
    }
}
