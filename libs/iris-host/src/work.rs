//! The work terms matched as whole words, by the rules of the relay's `iris_work.py`: the
//! owner's site file (one term per line) and the generated `work-terms.json`.

use iris_core::paths::{self, Env};
use iris_core::text::trim;
use std::io;
use std::path::{Path, PathBuf};

const MIN_TERM_CHARS: usize = 5;

pub use iris_core::text::norm_words;

/// `$IRIS_SITE_WORK_TERMS`, else `${XDG_CONFIG_HOME:-~/.config}/iris/work-terms`.
pub fn site_terms_path(env: &Env) -> Option<PathBuf> {
    if let Some(given) = env.get("IRIS_SITE_WORK_TERMS") {
        return paths::expand_home(given, env).ok();
    }
    let config = env
        .get("XDG_CONFIG_HOME")
        .map_or_else(|| "~/.config".into(), |c| c.to_os_string());
    Some(
        paths::expand_home(&config, env)
            .ok()?
            .join("iris/work-terms"),
    )
}

/// The compiled terms.
pub struct Terms(Vec<String>);

/// The terms of the site file and of `listed` (`{"terms": [...]}`); a problem is told to `log`.
pub fn load(listed: &Path, env: &Env, log: &mut dyn FnMut(&str)) -> Terms {
    let (generated, state) = read_listed(listed);
    if state != "ok" {
        log(&format!(
            "work terms file {state}: only the site terms apply"
        ));
    }
    let site = match site_terms_path(env).map(std::fs::read_to_string) {
        Some(Ok(text)) => text,
        Some(Err(e)) if e.kind() != io::ErrorKind::NotFound => {
            log("site work terms file unreadable: treated as missing");
            String::new()
        }
        _ => String::new(),
    };
    let site = iris_core::text::lines(&site)
        .into_iter()
        .map(trim)
        .filter(|l| !l.is_empty() && !l.starts_with('#'));
    let mut terms: Vec<String> = site
        .chain(generated.iter().map(String::as_str))
        .map(norm_words)
        .filter(|t| t.chars().count() >= MIN_TERM_CHARS)
        .collect();
    terms.sort();
    terms.dedup();
    Terms(terms)
}

fn read_listed(path: &Path) -> (Vec<String>, &'static str) {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return (Vec::new(), "missing"),
        Err(_) => return (Vec::new(), "bad"),
    };
    let data: Option<serde_json::Value> = serde_json::from_str(&text).ok();
    match data.as_ref().and_then(|d| d.get("terms")?.as_array()) {
        Some(terms) => (
            terms
                .iter()
                .filter_map(|t| t.as_str().map(str::to_owned))
                .collect(),
            "ok",
        ),
        None => (Vec::new(), "bad"),
    }
}

impl Terms {
    /// True when `text` holds a term with no ASCII letter or digit on either side of it.
    pub fn matches(&self, text: &str) -> bool {
        let flat = norm_words(text);
        let inside =
            |c: Option<char>| c.is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit());
        self.0.iter().any(|term| {
            flat.char_indices().any(|(at, _)| {
                flat[at..].starts_with(term.as_str())
                    && !inside(flat[..at].chars().next_back())
                    && !inside(flat[at + term.len()..].chars().next())
            })
        })
    }
}

#[cfg(test)]
mod tests {
    use super::{load, norm_words};
    use iris_core::paths::Env;
    use iris_core::scratch::Scratch;

    #[test]
    fn whole_words_from_both_files_and_short_terms_are_ignored() {
        let dir = Scratch::new("work-terms").unwrap();
        std::fs::write(dir.join("site"), "# note\nAcme-Corp\nabc\n").unwrap();
        std::fs::write(dir.join("listed.json"), r#"{"terms":["gadget_line", 3]}"#).unwrap();
        let env = Env::from_pairs([("IRIS_SITE_WORK_TERMS", dir.join("site"))], None);
        let mut said = Vec::new();
        let terms = load(&dir.join("listed.json"), &env, &mut |m| {
            said.push(m.to_owned())
        });
        assert!(terms.matches("the ACME corp build"));
        assert!(terms.matches("Gadget Line: done"));
        assert!(!terms.matches("acme corporation"));
        assert!(!terms.matches("theacme corp"));
        assert!(!terms.matches("abc"));
        assert!(said.is_empty());
        assert_eq!(norm_words(" A_b--c \u{1c}d"), "a b c d");
    }

    #[test]
    fn a_missing_file_is_said_once_and_nothing_matches() {
        let env = Env::from_pairs([("HOME", "/nonexistent")], None);
        let mut said = Vec::new();
        let terms = load("/nonexistent/x".as_ref(), &env, &mut |m| {
            said.push(m.to_owned())
        });
        assert!(!terms.matches("anything"));
        assert_eq!(said, ["work terms file missing: only the site terms apply"]);
    }
}
