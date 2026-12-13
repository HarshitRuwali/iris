//! The excerpt of a failing command that goes into a Matrix post.
//!
//! The installer prints no secret, but the post is public to the room, so the excerpt is the
//! last few lines, capped, with anything that looks like a credential replaced.

const REDACTED: &str = "[redacted]";

/// Known token prefixes; a word that starts with one and is long enough is a token.
const PREFIXES: [&str; 8] = [
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "github_pat_",
    "sk-",
    "xox",
    "AKIA",
];

/// Names that make a `name=value` word a secret assignment.
const SECRET_NAMES: [&str; 6] = ["token", "secret", "password", "passwd", "key", "auth"];

/// Whether `word` (no surrounding quotes) looks like a long random token: 32 or more
/// characters of a token alphabet, with both a digit and a letter. A path never matches, it
/// holds `/` or `.`.
fn looks_random(word: &str) -> bool {
    word.len() >= 32
        && word
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '+' | '='))
        && word.chars().any(|c| c.is_ascii_digit())
        && word.chars().any(|c| c.is_ascii_alphabetic())
}

/// `word` with a secret replaced, or as it is.
fn redact_word(word: &str) -> String {
    let bare = word.trim_matches(|c| matches!(c, '"' | '\'' | ',' | ';' | '(' | ')'));
    if let Some((name, value)) = bare.split_once('=') {
        let lower = name.to_ascii_lowercase();
        if !value.is_empty() && SECRET_NAMES.iter().any(|n| lower.contains(n)) {
            return format!("{name}={REDACTED}");
        }
    }
    let prefixed = PREFIXES.iter().any(|p| bare.starts_with(p)) && bare.len() >= 12;
    if prefixed || bare.starts_with("eyJ") && bare.len() >= 20 || looks_random(bare) {
        return REDACTED.to_owned();
    }
    word.to_owned()
}

/// `line` with every secret-looking word replaced; the word after `Bearer` goes too.
fn redact_line(line: &str) -> String {
    let mut after_bearer = false;
    let mut words = Vec::new();
    for word in line.split(' ') {
        if after_bearer && !word.is_empty() {
            words.push(REDACTED.to_owned());
            after_bearer = false;
            continue;
        }
        after_bearer = word.eq_ignore_ascii_case("bearer");
        words.push(redact_word(word));
    }
    words.join(" ")
}

/// The last `max_lines` non-empty lines of `output`, redacted, cut to `max_chars` characters
/// (from the end, so the last line is kept).
pub fn excerpt(output: &str, max_lines: usize, max_chars: usize) -> String {
    let lines: Vec<&str> = output.lines().filter(|l| !l.trim().is_empty()).collect();
    let start = lines.len().saturating_sub(max_lines);
    let joined = lines
        .get(start..)
        .unwrap_or_default()
        .iter()
        .map(|l| redact_line(l.trim_end()))
        .collect::<Vec<_>>()
        .join("\n");
    let count = joined.chars().count();
    if count <= max_chars {
        return joined;
    }
    let tail: String = joined.chars().skip(count - max_chars).collect();
    format!("...{tail}")
}

#[cfg(test)]
mod tests {
    use super::excerpt;

    #[test]
    fn only_the_last_lines_are_kept_and_blank_lines_are_dropped() {
        let out = "one\n\ntwo\nthree\nfour\n";
        assert_eq!(excerpt(out, 2, 1000), "three\nfour");
    }

    #[test]
    fn the_excerpt_is_capped_from_the_end() {
        let out = "x".repeat(10) + "\nlast line";
        let got = excerpt(&out, 5, 12);
        assert!(got.starts_with("..."));
        assert!(got.ends_with("last line"));
        assert_eq!(got.chars().count(), 12 + 3);
    }

    #[test]
    fn known_token_shapes_are_replaced() {
        let got = excerpt(
            "using ghp_abcdefghijklmnopqrstuvwxyz0123456789 and sk-proj1234567890abcd now",
            5,
            500,
        );
        assert_eq!(got, "using [redacted] and [redacted] now");
    }

    #[test]
    fn a_secret_assignment_keeps_its_name_and_drops_its_value() {
        assert_eq!(
            excerpt("API_TOKEN=hunter2 retry=3 PASSWORD=x", 5, 500),
            "API_TOKEN=[redacted] retry=3 PASSWORD=[redacted]"
        );
    }

    #[test]
    fn a_bearer_credential_and_a_long_random_word_are_replaced() {
        let got = excerpt(
            "Authorization: Bearer abc123 and 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            5,
            500,
        );
        assert_eq!(got, "Authorization: Bearer [redacted] and [redacted]");
    }

    #[test]
    fn paths_and_ordinary_messages_are_left_alone() {
        let line =
            "error: /home/u/.local/share/iris/deployed.json is not valid JSON (retry in 60s)";
        assert_eq!(excerpt(line, 5, 500), line);
    }
}
